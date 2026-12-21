from hashlib import sha256
import re
import json
import time

from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

from src.normalization_common import (
    BATCH_SIZE, MODEL_NAME, get_client, normalize_measurements, request_records, save_json,
)


BASE_DIR = Path(__file__).resolve().parents[2]

PROMPT_PATH = BASE_DIR / "prompts/normalization_prompt.md"

MAX_WORKERS = 5
client = get_client()
PROMPT = PROMPT_PATH.read_text(encoding="utf-8")


def is_duplicate_pzn(product):
    """
    Detect candidates explicitly extracted as PZN
    belonging to another article number.

    Reject only when every valid observation supports
    this interpretation.
    """

    candidate = product["article_number"]

    observations = [
        item
        for item in product["extracted_data"]
        if item.get("status") == "VALID"
    ]

    if not observations:
        return False

    for observation in observations:

        attributes = observation.get("attributes", {})

        if not isinstance(attributes, dict):
            return False

        pzn_values = [
            str(value).strip()
            for key, value in attributes.items()
            if "pzn" in key.lower()
        ]

        actual_articles = [
            str(value).strip()
            for key, value in attributes.items()
            if re.sub(r"[^a-z]", "", key.lower())
            in {"artnr", "artikelnummer", "articlenumber"}
        ]

        if not (
            candidate in pzn_values
            and actual_articles
            and candidate not in actual_articles
        ):
            return False

    return True


def normalize_batch(batch):
    """
    Normalize a small batch using the LLM.
    """

    input_data = [
        {
            "product_id": product["product_id"],
            "article_number": product["article_number"],
            "extracted_data": [
                item
                for item in product["extracted_data"]
                if item.get("status") == "VALID"
            ]
        }
        for product in batch
    ]

    result = request_records(client, MODEL_NAME, PROMPT, input_data)

    expected_ids = {
        product["product_id"]
        for product in batch
    }

    returned_ids = [
        product["product_id"]
        for product in result
    ]

    if (
        set(returned_ids) != expected_ids
        or len(returned_ids) != len(expected_ids)
    ):
        raise ValueError("Missing or duplicate product IDs")

    result_by_id = {
        product["product_id"]: product
        for product in result
    }

    normalized_products = []

    for original in batch:

        product = result_by_id[original["product_id"]]

        attributes = normalize_measurements(
            product["normalized_attributes"]
        )

        if not isinstance(attributes, dict):
            raise ValueError("Invalid normalized_attributes")

        # Keep only references to existing attributes.
        allowed_features = (
            set(attributes)
            | {"product_category"}
        )

        important_features = list(dict.fromkeys(
            key
            for key in product["most_important_features"]
            if key in allowed_features
        ))

        normalized_products.append({
            # Preserve identity from the original Python data.
            "product_id": original["product_id"],
            "article_number": original["article_number"],
            "supplier": original["supplier"],
            "source_document": original["source_document"],
            "source_pages": original["source_pages"],

            # Normalized LLM output.
            "product_name": product["product_name"],
            "product_category": product["product_category"],
            "normalized_attributes": attributes,
            "most_important_features": important_features,
            "metadata": product.get("metadata", {}),
            "conflicts": product.get("conflicts", [])
        })

    return normalized_products


def normalize_products(input_path, output_path):

    start_time = time.perf_counter()

    raw_products = json.loads(
        input_path.read_text(encoding="utf-8")
    )

    products = [
        product
        for product in raw_products
        if product["status"] == "VALID"
        and not is_duplicate_pzn(product)
    ]

    # Stable, JSON-safe IDs independent of discovery order and changing product counts.
    seen = set()
    for product in products:
        key = [product[k] for k in ("supplier", "source_document", "article_number")]
        pid = int(sha256(json.dumps(key).encode()).hexdigest()[:13], 16)
        if pid in seen:
            raise ValueError("Duplicate or colliding product identity")
        seen.add(pid)
        product["product_id"] = pid
    if not products or {p["supplier"] for p in products} != {p["supplier"] for p in raw_products}:
        raise ValueError("Missing eligible products for a supplier")

    batches = [
        products[i:i + BATCH_SIZE]
        for i in range(0, len(products), BATCH_SIZE)
    ]

    print(f"Raw candidates: {len(raw_products)}")
    print(f"Products to normalize: {len(products)}")
    print(f"Filtered candidates: {len(raw_products) - len(products)}")
    print(f"Batches: {len(batches)}")

    normalized_products = []
    failed_batches = []

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:

        futures = [
            executor.submit(normalize_batch, batch)
            for batch in batches
        ]

        for index, future in enumerate(futures, start=1):

            try:

                result = future.result()
                normalized_products.extend(result)

                print(
                    f"Batch {index}/{len(batches)} completed"
                )

            except Exception as error:

                failed_batches.append(index)
                print(f"Batch {index} failed: {error}")

    if failed_batches:
        raise RuntimeError(f"Normalization incomplete. Failed batches: {failed_batches}")

    save_json(output_path, normalized_products)

    print("\n========== FINAL RESULTS ==========")
    print(f"Normalized products: {len(normalized_products)}")
    print(f"Execution time: {time.perf_counter() - start_time:.2f}s")
    print(f"Saved to: {output_path}")
