"""Build the online catalog under generated/ and publish a manifest last."""
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

from filelock import FileLock

ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT / "generated"
INPUTS = (
    "suppliers_data/product_catalog_01.pdf", "suppliers_data/product_catalog_02.pdf",
    "hospital_data/sample-challenge-v01.xlsx", "configs/bm25_field_attributes.json",
    "prompts/article_enrichment_prompt.md", "prompts/normalization_prompt.md", "prompts/query_normalization_prompt.md",
    "src/pipeline/extract_article_numbers.py", "src/pipeline/enrich_articles.py",
    "src/pipeline/catalog_checkpoint.py", "src/pipeline/normalize_products.py",
    "src/pipeline/normalize_hospital_products.py", "src/pipeline/prepare_catalog.py",
    "src/normalization_common.py", "src/hospital_query.py",
    "src/query_representation.py", "src/product_representation.py",
)
ARTIFACTS = ("article_numbers.json", "article_numbers_supplier_02.json", "raw_products.json",
             "normalized_products.json", "normalized_hospital_products.json")


def hashes(directory, names):
    return {name: hashlib.sha256((directory / name).read_bytes()).hexdigest() for name in names}


def compatible(inputs):
    try:
        manifest = json.loads((OUTPUT / "manifest.json").read_text(encoding="utf-8"))
        return manifest == {"inputs": inputs, "outputs": hashes(OUTPUT, ARTIFACTS)}
    except (FileNotFoundError, ValueError):
        return False


def generate(stage, checkpoints, inputs):
    from .extract_article_numbers import discover
    from .enrich_articles import SUPPLIERS, extract
    from .normalize_products import normalize_products
    from .normalize_hospital_products import INPUT, normalize, read_inputs
    from src.normalization_common import get_client
    from src.product_search import ProductSearchService

    suppliers = []
    for source in SUPPLIERS:
        pdf = source["pdf"]
        fingerprint = inputs[pdf.relative_to(ROOT).as_posix()]
        suppliers.append(dict(source, articles=stage / source["articles"].name,
                              checkpoint_dir=checkpoints / f"{pdf.stem}-{fingerprint[:24]}"))
    for supplier in suppliers:
        print(f"1/5 Discovering articles in {supplier['pdf'].name}", flush=True)
        discover(supplier["pdf"], supplier["articles"], checkpoint_dir=supplier["checkpoint_dir"])
    print("2/5 Extracting and combining catalog observations", flush=True)
    raw = stage / "raw_products.json"
    products = stage / "normalized_products.json"
    queries = stage / "normalized_hospital_products.json"
    extract(suppliers, raw)
    print("3/5 Normalizing products and assigning stable IDs", flush=True)
    normalize_products(raw, products)
    print("4/5 Normalizing hospital descriptions", flush=True)
    rows = normalize(read_inputs(INPUT), get_client())
    queries.write_text(json.dumps(rows, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    print("5/5 Checking catalog identities and BM25 index", flush=True)
    ProductSearchService(products_path=products, raw_products_path=raw,
                         normalized_queries_path=queries).build_index()


def prepare(*, regenerate=False):
    OUTPUT.mkdir(exist_ok=True)
    with FileLock(str(OUTPUT / "prepare.lock"), timeout=1):
        inputs = hashes(ROOT, INPUTS)
        checkpoints = OUTPUT / "checkpoints"
        pending = checkpoints / "regenerating"
        current = checkpoints / "current"
        if not regenerate and not pending.exists() and compatible(inputs):
            print("Reusing the prepared online catalog.", flush=True)
            return
        print("Preparing the online catalog. This sends source data to Nebius and incurs API charges.",
              flush=True)
        # A forced rebuild starts fresh, but a normal restart resumes that rebuild.
        if regenerate:
            checkpoints.mkdir(exist_ok=True)
            temporary = pending.with_suffix(".tmp")
            temporary.write_text(uuid4().hex, encoding="ascii")
            temporary.replace(pending)
        generation = pending if pending.exists() else current
        if generation.exists():
            checkpoints = checkpoints / UUID(hex=generation.read_text(encoding="ascii")).hex
        with TemporaryDirectory(dir=OUTPUT) as tmp:
            stage = Path(tmp)
            generate(stage, checkpoints, inputs)
            if inputs != hashes(ROOT, INPUTS):
                raise RuntimeError("Inputs changed during preparation. Retry with stable source files.")
            manifest = {"inputs": inputs, "outputs": hashes(stage, ARTIFACTS)}
            (stage / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
            # A failed publication cannot leave a valid marker for a mixed catalog.
            (OUTPUT / "manifest.json").unlink(missing_ok=True)
            for name in (*ARTIFACTS, "manifest.json"):
                (stage / name).replace(OUTPUT / name)
        if pending.exists():
            pending.replace(current)
        print("Online catalog prepared.", flush=True)
