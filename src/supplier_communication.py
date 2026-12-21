import re
import unicodedata
from uuid import uuid4

from pydantic import StrictInt

from .product_assessment import Record, Text, product_identity
from .storage import timestamp


class Question(Record):
    product_id: StrictInt
    article_number: Text | StrictInt
    product_name: Text
    attribute: Text
    question: Text


def _attribute(text):
    # Normalize presentation differences without dropping quantities, units or comparisons.
    text = unicodedata.normalize("NFC", text).casefold().strip()
    return re.sub(r"[\s_]+|(?<=[^\W\d_])[-‐‑](?=[^\W\d_])", " ", text).rstrip(".?")


def latest_products(request):
    # Multiple assessment calls can cover disjoint subsets or revise an earlier decision.
    latest = {}
    for index, entry in enumerate(request["assessment_history"]):
        for group in entry["result"]["products"].values():
            for product in group:
                latest[product["product_id"]] = (index, product)
    return latest


def _resolve(item, supplier, catalog, latest):
    pid = item.product_id
    if pid not in catalog or pid not in latest:
        raise ValueError(f"Unknown or unassessed product: {pid}")
    index, product = latest[pid]
    identity = product_identity(pid, catalog[pid])
    supplied = {"supplier": supplier, "article_number": item.article_number,
                "product_name": item.product_name}
    if any(identity[k] != v or product[k] != v for k, v in supplied.items()):
        raise ValueError(f"Product {pid}: supplier, article or product name mismatch")
    if product["status"] != "NEED_CLARIFICATION":
        raise ValueError(f"Product {pid} does not require clarification")

    proposed = {q["requirement_id"]: q["question"] for q in product["clarification_questions"]}
    for check in product["assessments"]:
        rid = check["requirement_id"]
        attribute = check["required_characteristic"]
        if (check["status"] == "UNKNOWN" and _attribute(attribute) == _attribute(item.attribute)
                and proposed.get(rid) == item.question):
            return index, rid, attribute
    raise ValueError(f"Product {pid}: copy the unresolved characteristic and its assessed question exactly")


class SupplierCommunication:
    def __init__(self, store, service, request_id):
        self.store = store
        self.service = service
        self.request_id = request_id

    def create_supplier_request(self, supplier: str, questions: list[dict]) -> dict:
        if not supplier.strip() or not questions:
            raise ValueError("Provide a supplier and at least one question")
        items = [Question.model_validate(q) for q in questions]
        ids = list(dict.fromkeys(item.product_id for item in items))
        catalog = self.service.get_products_by_ids(ids)
        created, reused = [], []
        with self.store.transaction() as state:
            request = self.store.request(state, self.request_id)
            latest = latest_products(request)
            existing = {
                (q["product_id"], q["article_number"], _attribute(q["attribute"])): q
                for q in state["supplier_questions"]
                if q["supplier_id"] == supplier
            }
            statuses = set()
            for item in items:
                index, rid, attribute = _resolve(item, supplier, catalog, latest)
                key = (item.product_id, item.article_number, _attribute(attribute))
                if key not in existing:
                    record = {
                        "question_id": str(uuid4()), "request_ids": [], "supplier_id": supplier,
                        "product_id": item.product_id, "article_number": item.article_number,
                        "product_name": item.product_name, "attribute": attribute,
                        "question": item.question, "answer": None, "status": "PENDING",
                        "created_at": timestamp(), "answered_at": None,
                    }
                    state["supplier_questions"].append(record)
                    existing[key] = record
                    created.append(record["question_id"])
                question = existing[key]
                statuses.add(question["status"])
                qid = question["question_id"]
                if qid not in created and qid not in reused:
                    reused.append(qid)
                if self.request_id not in question["request_ids"]:
                    question["request_ids"].append(self.request_id)
                link = {"question_id": qid, "product_id": item.product_id,
                        "assessment_index": index, "requirement_id": rid}
                if link not in request["question_links"]:
                    request["question_links"].append(link)
        return {"persisted": True, "supplier_id": supplier, "created_question_ids": created,
                "reused_question_ids": reused,
                "status": next(iter(statuses)) if len(statuses) == 1 else "MIXED"}
