import json


def load_products(path):
    records = json.loads(path.read_text(encoding="utf-8-sig"))
    if isinstance(records, dict):
        records = records.get("products")
    if not isinstance(records, list) or not records or not all(isinstance(p, dict) for p in records):
        raise ValueError("Expected a nonempty list of products")
    return records
