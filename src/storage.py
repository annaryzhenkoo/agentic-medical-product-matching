import json
import os
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from filelock import FileLock

STATE_PATH = Path(__file__).resolve().parents[1] / "generated/app_state.json"


def applicable_answer(q, record):
    """The caller looks up the catalog or assessed record by q['product_id']."""
    return (record is not None and q["status"] == "ANSWERED" and bool(q.get("answer"))
            and q["supplier_id"] == record["supplier"]
            and q["article_number"] == record["article_number"])


def pending_failures(request):
    """Keep failures until a later review actually evaluated that product."""
    pending = {}
    for entry in request["assessment_history"]:
        result = entry["result"]
        for rows in result["products"].values():
            for row in rows:
                pending.pop(row["product_id"], None)
        for failure in result.get("failures", []):
            for pid in failure["product_ids"]:
                pending[pid] = failure
    return pending


def timestamp():
    return datetime.now(timezone.utc).isoformat()


class PendingQuestionError(ValueError):
    """The selected supplier cannot answer this question."""


class StateStore:
    def __init__(self, path=None):
        self.path = Path(path or STATE_PATH).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Lock a stable sibling because replacing the JSON changes its file identity.
        self.lock = FileLock(str(self.path) + ".lock", timeout=30)
        with self.lock:
            if not self.path.exists():
                self._write({"hospital_requests": [], "supplier_questions": []})

    def _read(self):
        state = json.loads(self.path.read_text(encoding="utf-8-sig"))
        if not isinstance(state, dict) or any(
            not isinstance(state.get(key), list) for key in ("hospital_requests", "supplier_questions")
        ):
            raise ValueError(f"Invalid application state: {self.path}")
        return state

    def _write(self, state):
        temp = NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent, delete=False)
        try:
            with temp:
                json.dump(state, temp, indent=2, ensure_ascii=False, allow_nan=False)
                temp.write("\n")
                temp.flush()
                os.fsync(temp.fileno())
            os.replace(temp.name, self.path)
        finally:
            Path(temp.name).unlink(missing_ok=True)

    def read(self):
        with self.lock:
            return self._read()

    @contextmanager
    def transaction(self):
        with self.lock:
            state = self._read()
            yield state
            self._write(state)

    @staticmethod
    def request(state, request_id):
        for row in state["hospital_requests"]:
            if row["request_id"] == request_id:
                return row
        raise ValueError(f"Unknown hospital request: {request_id}")

    def create_hospital_request(self, hospital_query):
        request_id = str(uuid4())
        with self.transaction() as state:
            state["hospital_requests"].append({
                "request_id": request_id, "hospital_query": hospital_query, "created_at": timestamp(),
                "assessment_results": None, "assessment_history": [], "question_links": [],
            })
        return request_id

    @staticmethod
    def pending_question(state, supplier_id, question_id):
        for q in state["supplier_questions"]:
            if q["question_id"] == question_id and q["supplier_id"] == supplier_id:
                if q["status"] != "PENDING":
                    raise PendingQuestionError("This question has already been answered.")
                return q
        raise PendingQuestionError("Unknown question for this supplier.")

    def answer_question(self, supplier_id, question_id, answer):
        if not isinstance(answer, str) or not answer.strip():
            raise ValueError("Enter a nonempty answer.")
        with self.transaction() as state:
            q = self.pending_question(state, supplier_id, question_id)
            q.update(answer=answer.strip(), status="ANSWERED", answered_at=timestamp())
            return q

    def record_rejection(self, supplier_id, question_id, answer, validation, demo):
        with self.transaction() as state:
            question = self.pending_question(state, supplier_id, question_id)
            state.setdefault("rejected_supplier_answers", []).append({
                "question_id": question_id, "supplier_id": supplier_id,
                "product_id": question["product_id"], "proposed_answer": answer,
                "validation": validation, "simulated": demo, "created_at": timestamp(),
            })

    def product_answers(self, records):
        """Join immutable supplier responses to catalog copies by full product identity."""
        answers = {}
        for q in self.read()["supplier_questions"]:
            pid = q["product_id"]
            record = records.get(pid)
            if applicable_answer(q, record):
                answers.setdefault(pid, []).append({k: q[k] for k in (
                    "question_id", "attribute", "question", "answer", "answered_at")})
        return answers

    def save_assessment(self, request_id, result, answers=None, expected_version=None):
        with self.transaction() as state:
            request = self.request(state, request_id)
            history = request["assessment_history"]
            if expected_version is not None and len(history) != expected_version:
                raise ValueError("Assessment changed during review. Refresh and retry.")
            used = {a["question_id"] for rows in (answers or {}).values() for a in rows}
            for q in state["supplier_questions"]:
                if q["question_id"] in used and request_id not in q["request_ids"]:
                    q["request_ids"].append(request_id)
            if result.get("completeness") != "failed":
                request["assessment_results"] = result
            history.append({"created_at": timestamp(), "result": result,
                            "answer_ids": sorted(used)})

    def get_supplier_questions(self, supplier_id):
        return [q for q in self.read()["supplier_questions"] if q["supplier_id"] == supplier_id]

    def get_request_questions(self, request_id):
        return [q for q in self.read()["supplier_questions"] if request_id in q["request_ids"]]


def get_supplier_questions(supplier_id: str) -> list[dict]:
    return StateStore().get_supplier_questions(supplier_id)


def get_request_questions(request_id: str) -> list[dict]:
    return StateStore().get_request_questions(request_id)
