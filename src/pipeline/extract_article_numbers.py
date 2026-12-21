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

BATCH_SIZE = 3
MODEL_NAME = "Qwen/Qwen3-30B-A3B-Instruct-2507"
MAX_WORKERS = 5

load_dotenv(BASE_DIR / ".env")

client = OpenAI(
    api_key=os.environ["NEBIUS_API_KEY"],
    base_url="https://api.tokenfactory.nebius.com/v1/",
    timeout=180.0,
    max_retries=0
)

PROMPT = """
Extract all product article numbers from the provided
medical supplier catalog pages.

Article numbers may be labeled as Art.-Nr.,
Artikelnummer, Bestellnummer, REF or Catalog Number.

Do not confuse article numbers with PZN, GTIN, EAN,
HiMiV, standards, dimensions or packaging quantities.

Preserve article numbers exactly as written.
Do not invent or correct values.

Return only a JSON array containing article numbers
and their physical PDF page numbers.

Example:

[
    {"article_number": "4606728V", "pdf_page": 6},
    {"article_number": "4606736V", "pdf_page": 6}
]

If no article numbers are found, return [].

Do not return Markdown or explanations.
"""


def extract_articles(batch, feedback=""):

    batch_text = "\n\n".join(
        f"=== PDF PAGE {number} ===\n{text}"
        for number, text in batch.items()
    )

    if feedback:
        batch_text += f"\n\nCorrect these extraction errors: {feedback}"
    response = client.chat.completions.create(
        model=MODEL_NAME,
        messages=[
            {"role": "system", "content": PROMPT},
            {"role": "user", "content": batch_text}
        ]
    )

    raw = response_text(response)

    # Remove Markdown fences if necessary.
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw)

    return verify_articles(json.loads(raw), batch)


def verify_articles(products, batch):
    if not isinstance(products, list):
        raise ValueError("Expected an article list")
    verified = []

    for index, product in enumerate(products):
        if not isinstance(product, dict) or not isinstance(product.get("article_number"), str):
            raise ValueError(f"Record {index + 1} needs a string article_number")
        if type(product.get("pdf_page")) is not int:
            raise ValueError(f"Record {index + 1} ({product['article_number']}) needs an integer pdf_page")

        article = product["article_number"].strip()
        page = product["pdf_page"]

        pattern = r"(?<![\w-])" + re.escape(article) + r"(?![\w-])"

        if article and page in batch and re.search(pattern, batch[page]):
            verified.append((article, page))
        else:
            print(f"Unverified: {article} | Page {page}")

    print(f"Pages {list(batch)}: found {len(verified)} articles")

    return verified


def process_batch(root, batch):
    pages = list(batch)
    directory = root / f"pages-{pages[0]}-{pages[-1]}" / digest([MODEL_NAME, PROMPT, batch])[:32]
    saved = read_checkpoint(directory / "result.json")
    if isinstance(saved, list):
        try:
            verified = verify_articles(saved, batch)
        except ValueError:
            pass
        else:
            if len(verified) == len(saved):
                (directory / "failure.json").unlink(missing_ok=True)
                print(f"Pages {pages}: restored from checkpoint", flush=True)
                return verified

    def request(feedback):
        pairs = extract_articles(batch, feedback)
        return [{"article_number": a, "pdf_page": p} for a, p in pairs], None

    records = run_extraction(directory, f"Pages {pages}", pages, request, list)
    return [(r["article_number"], r["pdf_page"]) for r in records]


def discover(pdf_path, output_path, *, checkpoint_dir):

    with pymupdf.open(pdf_path) as document:
        pages = {
            i: page.get_text("text", sort=False)
            for i, page in enumerate(document, start=1)
        }

    page_numbers = list(pages)

    batches = [
        {number: pages[number] for number in page_numbers[i:i + BATCH_SIZE]}
        for i in range(0, len(page_numbers), BATCH_SIZE)
    ]

    articles = defaultdict(set)
    failed_batches = []

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:

        futures = [
            executor.submit(process_batch, checkpoint_dir / "discovery", batch)
            for batch in batches
        ]

        for batch, future in zip(batches, futures):

            try:
                for article, page in future.result():
                    articles[article].add(page)

            except Exception as error:
                failed_batches.append((list(batch), str(error)))
                print(f"Failed pages {list(batch)}: {error}")

    result = {
        article: sorted(source_pages)
        for article, source_pages in articles.items()
    }

    if failed_batches or not result:
        raise RuntimeError(f"Catalog preparation incomplete. Discovery for {pdf_path.name}, "
                           f"failed batches: {failed_batches}")

    output_path.parent.mkdir(parents=True, exist_ok=True)

    output_path.write_text(
        json.dumps(result, indent=2, ensure_ascii=False),
        encoding="utf-8"
    )

    print(f"\nUnique articles found: {len(result)}")
    print(f"Failed batches: {failed_batches}")
    print(f"Saved to: {output_path}")
