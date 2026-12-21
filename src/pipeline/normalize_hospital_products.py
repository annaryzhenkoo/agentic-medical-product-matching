"""Online hospital description preparation. Running this script sends paid Nebius requests."""
from pathlib import Path

from src.hospital_query import load_hospital_rows
from src.normalization_common import (
    BATCH_SIZE, MODEL_NAME, get_client, normalize_measurements, request_records,
)
from src.query_representation import validate_records

ROOT = Path(__file__).resolve().parents[2]
INPUT = ROOT / "hospital_data/sample-challenge-v01.xlsx"
PROMPT = ROOT / "prompts/query_normalization_prompt.md"


def read_inputs(path):
    records = {}
    for row in load_hospital_rows(path):
        number = row.get("internal_id")
        text = row.get("Artikelbezeichnung")
        if type(number) is not int or number < 1:
            raise ValueError(f"Invalid hospital internal_id: {number!r}")
        qid = f"Q{number:02d}"
        if qid in records or not isinstance(text, str) or not text.strip():
            raise ValueError(f"{qid}: duplicate ID or missing Artikelbezeichnung")
        records[qid] = row
    if not records:
        raise ValueError("No hospital records found")
    return records


def normalize(rows, client, model=MODEL_NAME):
    prompt = PROMPT.read_text(encoding="utf-8")
    inputs = [{"query_id": key, "original_query": row["Artikelbezeichnung"]}
              for key, row in rows.items()]
    output = []
    for start in range(0, len(inputs), BATCH_SIZE):
        batch = inputs[start:start + BATCH_SIZE]
        expected = {item["query_id"]: item["original_query"] for item in batch}
        try:
            result = request_records(client, model, prompt, batch)
            indexed = validate_records(result, expected)
            if any("original_brand_or_line" not in row for row in result):
                raise ValueError("Missing original_brand_or_line field")
        except Exception as exc:
            raise RuntimeError(f"Normalization failed for {list(expected)}: {exc}") from exc
        for key, text in expected.items():
            record = indexed[key]
            output.append({
                "query_id": key,
                "original_query": text,
                "product_name": record["product_name"],
                "product_category": record["product_category"],
                "original_brand_or_line": record["original_brand_or_line"],
                "normalized_attributes": normalize_measurements(record["normalized_attributes"]),
                "most_important_features": record["most_important_features"],
                "metadata": {"original_record": rows[key], "model": model},
            })
    validate_records(output, {k: row["Artikelbezeichnung"] for k, row in rows.items()})
    return output
