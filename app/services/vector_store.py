from __future__ import annotations

import threading
import uuid
from typing import TYPE_CHECKING

from qdrant_client import QdrantClient
from qdrant_client.models import Distance, PointStruct, VectorParams

from app.config import settings
from app.models import RetrievedChunk

if TYPE_CHECKING:
    from app.services.sparse_vector_service import SparseVectorIndex


VECTOR_SIZE = 1536

# Number of points requested per Qdrant scroll call when building the sparse index.
_SCROLL_PAGE_SIZE = 1000


def get_client() -> QdrantClient:
    return QdrantClient(url=settings.qdrant_url, timeout=30)

def ensure_collection() -> None:
    client = get_client()
    existing = {c.name for c in client.get_collections().collections}

    if settings.qdrant_collection not in existing:
        client.create_collection(
            collection_name=settings.qdrant_collection,
            vectors_config=VectorParams(size=VECTOR_SIZE, distance=Distance.COSINE),
        )

def upsert_chunks(chunks: list[RetrievedChunk], embeddings: list[list[float]]) -> None:
    ensure_collection()
    client  = get_client()
    points = [
        PointStruct(
            id=str(uuid.uuid4()),
            vector=embedding,
            payload={"text": chunk.text, "source": chunk.source},
        )
        for chunk, embedding in zip(chunks, embeddings, strict=True)
    ]
    try:
        client.upsert(collection_name=settings.qdrant_collection, points=points)
    finally:
        # Invalidate even if the upsert raised: a failed batch may be partially
        # written, so the cached sparse index can no longer be trusted.
        invalidate_sparse_index()

def search(query_embedding: list[float], top_k: int = 5) -> list[RetrievedChunk]:
    client = get_client()
    results = client.query_points(
        collection_name=settings.qdrant_collection,
        query=query_embedding,
        limit=top_k,
        with_payload=True,
    ).points

    return [
        RetrievedChunk(
            text=p.payload.get("text", ""),
            source=p.payload.get("source", ""),
            score=float(p.score),
        )
        for p in results
    ]


def _fetch_all_documents(
    client: QdrantClient | None = None,
    page_size: int = _SCROLL_PAGE_SIZE,
) -> list[dict]:
    """Return every point in the collection as {"text", "source", "id"} dicts.

    Follows Qdrant's cursor-based pagination: the offset returned by each
    scroll() call is passed to the next one, and iteration stops only when
    Qdrant returns no further offset. Errors from the client propagate; a
    partial result is never returned.
    """
    client = client or get_client()
    documents: list[dict] = []
    seen_ids: set[str] = set()
    offset = None

    while True:
        points, next_offset = client.scroll(
            collection_name=settings.qdrant_collection,
            limit=page_size,
            offset=offset,
            with_payload=True,
            with_vectors=False,
        )
        for point in points:
            point_id = str(point.id)
            if point_id in seen_ids:
                continue
            seen_ids.add(point_id)
            payload = point.payload or {}
            documents.append(
                {
                    "text": payload.get("text", ""),
                    "source": payload.get("source", ""),
                    "id": point_id,
                }
            )

        if next_offset is None:
            break
        if next_offset == offset:
            raise RuntimeError(
                f"Qdrant scroll cursor did not advance (offset={offset!r}); aborting"
            )
        offset = next_offset

    return documents


# --- Sparse index lifecycle -------------------------------------------------
#
# A fitted index is cached in-process together with the "generation" it was
# built for. invalidate_sparse_index() bumps the generation, which makes the
# cached index stale; the next search rebuilds it. Indexes are never modified
# after being published, so searches need no lock.
#
# Limitation: this cache is per process. With several worker processes, an
# upload handled by one worker does not invalidate the others.

_state_lock = threading.Lock()   # guards _snapshot and _generation (held briefly)
_build_lock = threading.Lock()   # serialises builds so only one thread fits at a time
_snapshot: tuple[int, SparseVectorIndex] | None = None
_generation = 0


def invalidate_sparse_index() -> None:
    """Mark the cached sparse index stale. Call after any write to the collection."""
    global _generation
    with _state_lock:
        _generation += 1


def _construct_sparse_index() -> SparseVectorIndex:
    from app.services.sparse_vector_service import SparseVectorIndex
    documents = _fetch_all_documents()
    sparse_index = SparseVectorIndex()
    sparse_index.fit(documents)
    return sparse_index


def _build_sparse_index() -> SparseVectorIndex:
    """Return the current sparse index, building it only if missing or stale."""
    global _snapshot

    with _state_lock:
        snapshot, generation = _snapshot, _generation
    if snapshot is not None and snapshot[0] == generation:
        return snapshot[1]

    with _build_lock:
        # Another thread may have finished building while we waited.
        with _state_lock:
            snapshot, generation = _snapshot, _generation
        if snapshot is not None and snapshot[0] == generation:
            return snapshot[1]

        # Slow work happens without holding the state lock. If it raises,
        # nothing is published and the next caller retries.
        index = _construct_sparse_index()

        # Tag with the generation read *before* building: if an upload
        # invalidated meanwhile, this entry is already stale and the next
        # search rebuilds.
        with _state_lock:
            _snapshot = (generation, index)
        return index

def sparse_search(query_text: str, top_k: int = 5) -> list[RetrievedChunk]:
    """Pure sparse search using TF-IDF (no dense embeddings, no fusion)."""
    sparse_index = _build_sparse_index()
    return sparse_index.search(query_text, top_k=top_k)


def hybrid_search(
    query_embedding: list[float],
    query_text: str,
    top_k: int = 5,
    rrf_k: int = 60,
    sparse_top_k: int = 20,
) -> list[RetrievedChunk]:

    from app.services.sparse_vector_service import fuse_rrf
    dense_results = search(query_embedding, top_k=sparse_top_k)
    sparse_index = _build_sparse_index()
    sparse_results = sparse_index.search(query_text, top_k=sparse_top_k)
    fused = fuse_rrf([dense_results, sparse_results], rrf_k=rrf_k)
    return fused[:top_k]
