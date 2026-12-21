import json
from collections import defaultdict
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from .agent import ProductMatchingAgent
from .answer_validation import demo_polarity
from .product_assessment import product_identity

FIXTURES = Path(__file__).resolve().parents[1] / "data/demo"


@lru_cache(maxsize=1)
def scenarios():
    rows = json.loads((FIXTURES / "scenarios.json").read_text(encoding="utf-8"))
    return {row["hospital_query"]: row for row in rows}


class DemoSearch:
    """Replay only the recorded ranks. Do not initialize the online search service."""
    def __init__(self):
        raw = json.loads((FIXTURES / "products.json").read_text(encoding="utf-8"))
        self.products = {int(pid): record for pid, record in raw.items()}

    def build_index(self):
        # Recorded rankings replace online indexing in both demo workspaces.
        pass

    def get_products_by_ids(self, product_ids):
        return {pid: deepcopy(self.products[pid]) for pid in product_ids}

    def search_products(self, hospital_query, top_k=10):
        return [{**hit, "product": deepcopy(self.products[hit["product_id"]])}
                for hit in scenarios()[hospital_query]["ranked"][:top_k]]


def demo_products():
    return [{**product_identity(pid, record), "source_document": record["source_document"],
             "source_pages": record["source_pages"]} for pid, record in DemoSearch().products.items()]


class DemoAssessment:
    """Replay recorded checks and simulate only the supported unanswered questions."""
    def invoke(self, messages, **kwargs):
        payload = json.loads(messages[-1][1])
        recorded = scenarios()[payload["hospital_query"]]["assessment"]
        requirements = {r["requirement_id"]: r["characteristic"] for r in recorded["mandatory_requirements"]}
        candidates = {p["product_id"]: p for p in recorded["products"]}
        rows = []
        for item in payload["products"]:
            row = deepcopy(candidates[item["product_id"]])
            answers = item["product"].get("supplier_answers", [])
            changed = False
            for check in row["assessments"]:
                question = check.get("clarification_question")
                if check["status"] != "UNKNOWN" or not question:
                    continue
                attribute = requirements[check["requirement_id"]]
                for answer in answers:
                    if answer["attribute"] != attribute or answer["question"] != question:
                        continue
                    decision = demo_polarity(question, answer["answer"])
                    if decision is None:
                        continue
                    check.update(status="CONFIRMED" if decision else "CONTRADICTED",
                                 available_characteristic=answer["answer"],
                                 evidence=f"Simulated review: {question} {answer['answer']}",
                                 clarification_question=None)
                    changed = True
                    break
            if changed:
                checks = row["assessments"]
                if any(c["status"] == "CONTRADICTED" for c in checks):
                    for check in checks:
                        check["clarification_question"] = None
                row["summary"] = "Simulated review. " + ", ".join(
                    f"{sum(c['status'] == status for c in checks)} {status.lower()}"
                    for status in ("CONFIRMED", "CONTRADICTED", "UNKNOWN"))
            rows.append(row)
        # Shared assessment validation derives categories from all requirement checks.
        return AIMessage(content=json.dumps({**recorded, "products": rows}))


class DemoChat(BaseChatModel):
    @property
    def _llm_type(self):
        return "offline-demo"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, **kwargs):
        outputs = {m.name: json.loads(m.content) for m in messages if isinstance(m, ToolMessage)}
        calls = []

        def call(name, **args):
            calls.append({"name": name, "args": args, "id": str(uuid4())})

        if "search_products" not in outputs:
            call("search_products")
        elif "assess_products" not in outputs:
            call("assess_products", product_ids=[p["product_id"] for p in outputs["search_products"]])
        elif "create_supplier_request" not in outputs:
            groups = defaultdict(list)
            for p in outputs["assess_products"]["products"]["NEED_CLARIFICATION"]:
                attributes = {c["requirement_id"]: c["required_characteristic"] for c in p["assessments"]}
                for proposal in p["clarification_questions"]:
                    groups[p["supplier"]].append({
                        **{k: p[k] for k in ("product_id", "article_number", "product_name")},
                        "attribute": attributes[proposal["requirement_id"]],
                        "question": proposal["question"]})
            for supplier, questions in groups.items():
                call("create_supplier_request", supplier=supplier, questions=questions)
        reply = AIMessage(content="" if calls else "Offline simulation complete.", tool_calls=calls)
        return ChatResult(generations=[ChatGeneration(message=reply)])


def demo_agent(store):
    return ProductMatchingAgent(store=store, search_service=DemoSearch(),
                                llm=DemoChat(), assessment_llm=DemoAssessment())
