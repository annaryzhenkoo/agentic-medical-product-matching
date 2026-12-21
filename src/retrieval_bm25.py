import numpy as np
from rank_bm25 import BM25Okapi


class BM25:
    def __init__(self, products):
        self.ids = [p["product_id"] for p in products]
        corpus = [p["tokens"] for p in products]
        if not any(corpus):
            raise ValueError("BM25 vocabulary is empty. Check the dataset and token mode.")
        self.index = BM25Okapi(corpus)

    def search_tokens(self, tokens, top_k=10):
        scores = self.index.get_scores(tokens)
        top_indices = np.argsort(-scores)[:top_k]
        return [{"product_id": self.ids[i], "score": float(scores[i])} for i in top_indices]
