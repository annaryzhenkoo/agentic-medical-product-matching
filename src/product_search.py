import json
from copy import deepcopy
from pathlib import Path
from threading import Lock

from .attribute_tokenization import attribute_tokens
from .normalization_common import MODEL_NAME, get_client
from .product_data import load_products
from .product_representation import clean, selected_attributes
from .retrieval_bm25 import BM25

ROOT = Path(__file__).resolve().parents[1]


def _identity(record):
    source = record.get("source_document")
    article = record.get("article_number")
    if not isinstance(source, str) or not source.strip() or type(article) not in (str, int) or not str(article).strip():
        raise ValueError("Each supplier record needs source_document and article_number")
    return source.strip(), str(article).strip()


def _saved_queries(path):
    records = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(records, list):
        raise ValueError("Expected a list of normalized hospital records")
    cache = {}
    for record in records:
        text = record.get("original_query")
        attrs = record.get("normalized_attributes")
        if not isinstance(text, str) or not text.strip() or not isinstance(attrs, dict):
            raise ValueError("Invalid saved hospital description or attributes")
        if text in cache and cache[text] != attrs:
            raise ValueError("Conflicting saved normalizations for the same description")
        cache[text] = attrs
    return cache


class ProductSearchService:
    """Call build_index at startup. Publish subsequent catalog changes with rebuild_index."""

    def __init__(self, *, config_path=ROOT / "configs/bm25_field_attributes.json",
                 products_path=None, raw_products_path="generated/raw_products.json",
                 normalized_queries_path=None, model=MODEL_NAME, client=None):
        config = json.loads(Path(config_path).read_text(encoding="utf-8-sig"))
        self._selection = config["product_representation"]
        if (config.get("bm25_token_mode") != "attributes"
                or config.get("retrieval_methods") != ["bm25"]
                or config.get("query_representation") != "normalized"
                or self._selection not in ("important", "full")):
            raise ValueError("Expected attributes-only BM25 with normalized queries and important/full products")
        self._products = ROOT / (products_path or config["products_path"])
        self._raw = ROOT / raw_products_path
        self._queries = _saved_queries(ROOT / (normalized_queries_path or config["normalized_queries_path"]))
        self._model = model
        self._client = client
        self._snapshot = None
        self._build_lock = Lock()
        self._query_lock = Lock()

    def build_index(self):
        """Initialize once, even if several startup callers request a build."""
        with self._build_lock:
            if self._snapshot is None:
                self._snapshot = self._build_snapshot()

    def rebuild_index(self):
        """Readers continue using the old snapshot until the replacement is ready."""
        with self._build_lock:
            self._snapshot = self._build_snapshot()

    def _build_snapshot(self):
        raw = {}
        for record in load_products(self._raw):
            key = _identity(record)
            if key in raw:
                raise ValueError(f"Duplicate raw supplier identity: {key}")
            raw[key] = record

        documents = []
        originals = {}
        for product in load_products(self._products):
            pid = product.get("product_id")
            if type(pid) not in (int, str) or not str(pid).strip() or pid in originals:
                raise ValueError(f"Invalid or duplicate product_id: {pid!r}")
            key = _identity(product)
            original = raw.pop(key, None)
            if original is None:
                raise ValueError(f"Missing raw record or duplicate normalized identity: {key}")
            if not isinstance(original.get("extracted_data"), list) or not original.get("supplier"):
                raise ValueError(f"Invalid raw supplier record: {key}")
            attrs = product.get("normalized_attributes")
            if not isinstance(attrs, dict):
                raise ValueError(f"Invalid normalized attributes: {key}")
            if self._selection == "important":
                features = product.get("most_important_features")
                if not isinstance(features, (list, dict)) or not all(isinstance(k, str) for k in features):
                    raise ValueError(f"Invalid important features: {key}")
                attrs = selected_attributes(product)
            documents.append({"product_id": pid, "tokens": attribute_tokens(clean(attrs))})
            originals[pid] = original
        return BM25(documents), originals

    def get_products_by_ids(self, product_ids):
        """Resolve normalized IDs against one catalog snapshot, without ranking."""
        snapshot = self._snapshot
        if snapshot is None:
            raise RuntimeError("Call build_index() before resolving products")
        originals = snapshot[1]
        missing = [pid for pid in product_ids if pid not in originals]
        if missing:
            raise ValueError(f"Unknown product IDs: {missing}")
        return {pid: deepcopy(originals[pid]) for pid in product_ids}

    def _query_attributes(self, text):
        if text in self._queries:
            return self._queries[text]
        # Serialize cache misses so simultaneous identical queries only incur one charge.
        with self._query_lock:
            if text not in self._queries:
                from .pipeline.normalize_hospital_products import normalize

                client = self._client if self._client is not None else get_client()
                rows = {"request": {"Artikelbezeichnung": text}}
                record, = normalize(rows, client, self._model)
                self._queries[text] = record["normalized_attributes"]
            return self._queries[text]

    def search_products(self, hospital_query: str, top_k: int = 15) -> list[dict]:
        """Return ranked raw records. Cache successful new normalizations for this instance."""
        if not isinstance(hospital_query, str) or not hospital_query.strip():
            raise ValueError("hospital_query must be a nonempty description")
        if type(top_k) is not int or top_k < 1:
            raise ValueError("top_k must be a positive integer")
        snapshot = self._snapshot
        if snapshot is None:
            raise RuntimeError("Call build_index() before searching")
        index, originals = snapshot
        tokens = attribute_tokens(clean(self._query_attributes(hospital_query)))
        results = []
        for rank, hit in enumerate(index.search_tokens(tokens, top_k), 1):
            original = originals[hit["product_id"]]
            results.append({
                "product_id": hit["product_id"],
                "rank": rank,
                "score": hit["score"],
                "article_number": original["article_number"],
                "supplier": original["supplier"],
                "product": deepcopy(original),
            })
        return results
