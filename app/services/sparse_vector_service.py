import threading

from loguru import logger
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

from app.models import RetrievedChunk


class SparseVectorIndex:
    def __init__(self) -> None:
        self.vectorizer = TfidfVectorizer(stop_words="english")
        self.documents: list[dict] = []
        self.matrix = None
        self._lock = threading.RLock()


    def fit(self, documents: list[dict]) -> None:
        with self._lock:
            if not documents:
                self.documents = documents
                self.matrix = None
                return

            texts = [doc.get("text", "") for doc in documents]
            try:
                matrix = self.vectorizer.fit_transform(texts)
            except ValueError as exc:
                # Only an empty vocabulary (e.g. every token is a stop word) is
                # an expected, non-fatal case. Any other ValueError is a real bug.
                if "empty vocabulary" not in str(exc):
                    raise
                logger.warning("Sparse index has an empty vocabulary; sparse search disabled")
                self.documents = documents
                self.matrix = None
                return

            if matrix.shape[1] == 0:
                matrix = None
            # Publish documents and matrix together so they can never disagree.
            self.documents = documents
            self.matrix = matrix


    def search(self, query: str, top_k: int = 20) -> list[RetrievedChunk]:
        """Return top-k chunks by TF-IDF cosine similarity."""
        with self._lock:
            if self.matrix is None or len(self.documents) == 0:
                return []

            query_vec = self.vectorizer.transform([query])
            similarities = cosine_similarity(query_vec, self.matrix).flatten()
            top_indices = similarities.argsort()[::-1][:top_k]

            results: list[RetrievedChunk] = []
            for idx in top_indices:
                score = float(similarities[idx])
                if score <= 0:
                    continue
                doc = self.documents[idx]
                results.append(
                    RetrievedChunk(
                        text=doc.get("text", ""),
                        source=doc.get("source", ""),
                        score=score,
                    )
                )
            return results

def fuse_rrf(
    result_lists: list[list[RetrievedChunk]],
    rrf_k: int = 60,
) -> list[RetrievedChunk]:
    """Fuse multiple ranked result lists using Reciprocal Rank Fusion."""
    scores: dict[str, float] = {}
    meta: dict[str, dict] = {}

    for result_list in result_lists:
        for rank, chunk in enumerate(result_list):
            key = chunk.text
            scores[key] = scores.get(key, 0.0) + 1.0 / (rrf_k + rank + 1)
            if key not in meta:
                meta[key] = {"text": chunk.text, "source": chunk.source}

    return [
        RetrievedChunk(text=text, source=meta[text]["source"], score=score)
        for text, score in sorted(scores.items(), key=lambda x: x[1], reverse=True)
    ]
