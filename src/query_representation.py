import json
import re

from .product_representation import is_measurement


def validate_attributes(value, qid):
    if isinstance(value, list):
        for item in value:
            validate_attributes(item, qid)
    elif isinstance(value, dict):
        if "unit" in value and "value" in value and not is_measurement(value):
            raise ValueError(f"{qid}: invalid measurement")
        for key, item in value.items():
            if not re.fullmatch(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*", key):
                raise ValueError(f"{qid}: invalid attribute name {key!r}")
            validate_attributes(item, qid)


def validate_records(records, expected):
    if not isinstance(records, list) or not records:
        raise ValueError("Expected a nonempty normalized query array")
    indexed = {}
    for record in records:
        if not isinstance(record, dict):
            raise ValueError("Expected normalized query objects")
        qid = record.get("query_id")
        if not isinstance(qid, str) or qid not in expected or qid in indexed:
            raise ValueError(f"Unknown or duplicate query ID: {qid!r}")
        if record.get("original_query") != expected[qid]:
            raise ValueError(f"{qid}: original description mismatch")
        for key in ("product_name", "product_category"):
            if key not in record or (record[key] is not None and not isinstance(record[key], str)):
                raise ValueError(f"{qid}: missing or invalid {key}")
        brand = record.get("original_brand_or_line")
        if brand is not None and (not isinstance(brand, str) or brand not in expected[qid]):
            raise ValueError(f"{qid}: brand or line absent from original description")
        attrs = record.get("normalized_attributes")
        features = record.get("most_important_features")
        if not isinstance(attrs, dict):
            raise ValueError(f"{qid}: invalid normalized_attributes")
        validate_attributes(attrs, qid)
        if (not isinstance(features, list)
                or not all(isinstance(k, str) and k in attrs and attrs[k] is not None for k in features)
                or len(set(features)) != len(features)):
            raise ValueError(f"{qid}: invalid most_important_features")
        if not isinstance(record.get("metadata", {}), dict):
            raise ValueError(f"{qid}: invalid metadata")
        indexed[qid] = record
    missing = expected.keys() - indexed.keys()
    if missing:
        raise ValueError(f"Missing normalized query IDs: {sorted(missing)}")
    json.dumps(records, allow_nan=False)
    return indexed
