import json
from pathlib import Path

from .hospital_query import hospital_query_to_text, load_hospital_rows
from .product_data import load_products
from .storage import applicable_answer
from .supplier_communication import _attribute, latest_products

ROOT = Path(__file__).resolve().parents[1]
EXCEL = ROOT / "hospital_data/sample-challenge-v01.xlsx"
SEARCH_CONFIG = ROOT / "configs/bm25_field_attributes.json"
STATUSES = ("MATCH", "NEED_CLARIFICATION", "NO_MATCH")


def hospital_options(demo=False):
    if demo:
        from .demo import scenarios
        return dict(enumerate(scenarios(), 1))
    return {row["internal_id"]: hospital_query_to_text(row) for row in load_hospital_rows(EXCEL)}


def _catalog_products(demo):
    if demo:
        from .demo import demo_products
        return demo_products()
    config = json.loads(SEARCH_CONFIG.read_text(encoding="utf-8-sig"))
    return load_products(ROOT / config["products_path"])


def catalog_sources(demo=False):
    return {(p["product_id"], p["supplier"], str(p["article_number"])):
            (p.get("source_document"), p.get("source_pages")) for p in _catalog_products(demo)}


def catalog_path(filename):
    directory = (ROOT / "suppliers_data").resolve()
    if not isinstance(filename, str) or Path(filename).suffix.lower() != ".pdf":
        raise ValueError("Invalid catalog filename")
    path = (directory / filename).resolve()
    if path.parent != directory or path.name != filename:
        raise ValueError("Invalid catalog path")
    return path


def render_catalog_page(path, number):
    import pymupdf

    with pymupdf.open(path) as document:
        if type(number) is not int or not 1 <= number <= len(document):
            raise ValueError("Invalid PDF page number")
        page = document[number - 1]
        scale = 1800 / max(page.rect.width, page.rect.height)
        return page.get_pixmap(matrix=pymupdf.Matrix(scale, scale)).tobytes("png")


def supplier_catalog(demo=False):
    catalog = {}
    for product in _catalog_products(demo):
        catalog.setdefault(product["supplier"], []).append({
            "Product name": product.get("product_name"),
            "Article number": str(product["article_number"]),
            "Product ID": product["product_id"],
        })
    return catalog


def products_with_new_answers(request, questions):
    """Map product IDs to answer IDs missing from their own most recent review."""
    latest = latest_products(request)
    pending = {}
    for q in questions:
        pid = q["product_id"]
        if pid not in latest:
            continue
        index, product = latest[pid]
        if applicable_answer(q, product):
            used = request["assessment_history"][index].get("answer_ids", [])
            if q["question_id"] not in used:
                pending.setdefault(pid, []).append(q["question_id"])
    return {pid: pending[pid] for pid in latest if pid in pending}


def request_groups(request, questions):
    """Use the last validated decision for each product across all assessment calls."""
    groups = {status: [] for status in STATUSES}
    history = request.get("assessment_history", [])
    if not history and request.get("assessment_results"):
        history = [{"result": request["assessment_results"]}]
    updates = products_with_new_answers(request, questions)
    records = {q["question_id"]: q for q in questions
               if request["request_id"] in q["request_ids"] or q["status"] == "ANSWERED"}
    by_attribute = {(q["product_id"], q["supplier_id"], q["article_number"],
                     _attribute(q["attribute"])): q for q in records.values()}
    links = {(link["assessment_index"], link["product_id"], link["requirement_id"]):
             records.get(link["question_id"]) for link in request.get("question_links", [])}
    for pid, (index, product) in latest_products({"assessment_history": history}).items():
        proposed = {q["requirement_id"]: q["question"] for q in product["clarification_questions"]}
        unresolved = []
        for check in product["assessments"]:
            if check["status"] == "UNKNOWN":
                rid = check["requirement_id"]
                key = (pid, product["supplier"], product["article_number"],
                       _attribute(check["required_characteristic"]))
                unresolved.append({
                    "attribute": check["required_characteristic"],
                    "proposal": proposed.get(rid),
                    "stored": links.get((index, pid, rid)) or by_attribute.get(key),
                })
        groups[product["status"]].append({
            **product, "unresolved": unresolved,
            "new_answers": [records[qid] for qid in updates.get(pid, [])],
            "answer_ids": history[index].get("answer_ids", []),
            "hospital_clarification": history[index]["result"].get("hospital_clarification_required", False),
        })
    return groups
