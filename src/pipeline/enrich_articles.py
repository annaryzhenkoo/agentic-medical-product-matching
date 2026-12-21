import os
import re
import json
from pathlib import Path
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

import pymupdf
from dotenv import load_dotenv
from openai import OpenAI
from .catalog_checkpoint import digest, read_checkpoint, response_text, run_extraction


BASE_DIR = Path(__file__).resolve().parents[2]

PROMPT_PATH = BASE_DIR / "prompts/article_enrichment_prompt.md"

MODEL_NAME = "Qwen/Qwen3-30B-A3B-Instruct-2507"
MAX_WORKERS = 5

SUPPLIERS = [
    {
        "name": "B.Braun",
        "pdf": BASE_DIR / "suppliers_data" / "product_catalog_01.pdf",
        "articles": BASE_DIR / "generated" / "article_numbers.json"
    },
    {
        "name": "BD",
        "pdf": BASE_DIR / "suppliers_data" / "product_catalog_02.pdf",
        "articles": BASE_DIR / "generated" / "article_numbers_supplier_02.json"
    }
]

load_dotenv(BASE_DIR / ".env")

client = OpenAI(
    api_key=os.environ["NEBIUS_API_KEY"],
    base_url="https://api.tokenfactory.nebius.com/v1/",
    timeout=300.0,
    max_retries=0
)

PROMPT = PROMPT_PATH.read_text(encoding="utf-8")


def invert_article_index(article_index):
    """
    Convert article -> pages into page -> articles.
    """

    page_index = defaultdict(list)

    for article, pages in article_index.items():
        for page in pages:
            if article not in page_index[page]:
                page_index[page].append(article)

    return dict(sorted(page_index.items()))


def extract_page_information(page_number, page_text, articles, feedback=""):
    """
    Send one page and its candidate articles to the LLM.
    """

    user_message = (
        f"PDF PAGE: {page_number}\n\n"
        f"TARGET ARTICLE NUMBERS:\n"
        f"{json.dumps(articles, ensure_ascii=False)}\n\n"
        f"PAGE CONTENT:\n{page_text}"
    )

    if feedback:
        user_message += f"\n\nCorrect these extraction errors for the listed targets: {feedback}"

    response = client.chat.completions.create(
        model=MODEL_NAME,
        messages=[
            {"role": "system", "content": PROMPT},
            {"role": "user", "content": user_message}
        ]
    )

    raw = response_text(response)

    raw = re.sub(
        r"^```(?:json)?\s*|\s*```$",
        "",
        raw
    )

    result = json.loads(raw)

    if not isinstance(result, dict):
        raise ValueError("Expected a JSON object")

    return result


def determine_status(extracted_data):
    """
    Determine the overall candidate status using
    information from all processed pages.
    """

    statuses = [
        item["status"]
        for item in extracted_data
    ]

    if "VALID" in statuses:
        return "VALID"

    if statuses and all(s == "INVALID" for s in statuses):
        return "INVALID"

    return "UNCERTAIN"


def article_error(result, article):
    if article not in result:
        return f"missing article {article}"
    record = result[article]
    if not isinstance(record, dict):
        return f"article {article} must be an object"
    if record.get("status") not in ("VALID", "INVALID", "UNCERTAIN"):
        return f"article {article} needs status VALID, INVALID or UNCERTAIN"
    if not isinstance(record.get("attributes"), dict):
        return f"article {article} needs an attributes object"
    try:
        json.dumps(record, allow_nan=False)
    except ValueError:
        return f"article {article} contains invalid JSON numbers"
    return None


def process_page(root, number, text, articles):
    directory = root / f"page-{number}" / digest([MODEL_NAME, PROMPT, text, articles])[:32]
    saved = read_checkpoint(directory / "result.json")
    records = {}
    if isinstance(saved, dict):
        records.update((a, saved[a]) for a in articles if not article_error(saved, a))

    def pending():
        return [a for a in articles if a not in records]

    def request(feedback):
        targets = pending()
        result = extract_page_information(number, text, targets, feedback)
        errors = []
        for article in targets:
            problem = article_error(result, article)
            if problem:
                errors.append(problem)
            else:
                records[article] = result[article]
        return records, "; ".join(errors)

    if not pending():
        (directory / "failure.json").unlink(missing_ok=True)
        print(f"Page {number}: restored from checkpoint", flush=True)
        return records
    return run_extraction(directory, f"Page {number}", [number], request, pending)


def process_supplier(supplier):

    article_index = json.loads(
        supplier["articles"].read_text(encoding="utf-8")
    )

    page_index = invert_article_index(article_index)

    # Initialize one object for each candidate article.
    products = {
        article: {
            "article_number": article,
            "supplier": supplier["name"],
            "source_document": supplier["pdf"].name,
            "source_pages": sorted(set(pages)),
            "extracted_data": []
        }
        for article, pages in article_index.items()
    }

    # Extract full page texts.
    with pymupdf.open(supplier["pdf"]) as document:

        page_texts = {
            page_number: document[page_number - 1].get_text(
                "text",
                sort=False
            )
            for page_number in page_index
        }

    print(f"\nSupplier: {supplier['name']}")
    print(f"Candidate articles: {len(products)}")
    print(f"Pages to process: {len(page_index)}")

    root = supplier["checkpoint_dir"] / "enrichment"
    failures = []
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:

        futures = {
            page_number: executor.submit(
                process_page, root,
                page_number,
                page_texts[page_number],
                articles
            )
            for page_number, articles in page_index.items()
        }

        for page_number, future in futures.items():

            try:
                result = future.result()
            except RuntimeError as exc:
                failures.append(str(exc))
                continue

            # Only process originally requested candidates.
            for article in page_index[page_number]:

                data = result[article]

                # Preserve the source of every extracted observation.
                data["pdf_page"] = page_number

                products[article]["extracted_data"].append(data)

            print(f"Page {page_number}: processed", flush=True)

    if failures:
        raise RuntimeError(supplier["name"] + " - " + "\n".join(failures))

    # Determine final status for every candidate.
    for product in products.values():
        product["status"] = determine_status(
            product["extracted_data"]
        )

    return list(products.values())


def extract(suppliers, output_path):
    all_products = []
    for supplier in suppliers:
        products = process_supplier(supplier)
        if not any(p["status"] == "VALID" for p in products):
            raise ValueError(f"No valid products for {supplier['name']}")
        all_products.extend(products)
    output_path.write_text(json.dumps(all_products, ensure_ascii=False, indent=2, allow_nan=False),
                           encoding="utf-8")
