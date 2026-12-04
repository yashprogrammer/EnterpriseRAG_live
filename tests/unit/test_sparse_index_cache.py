import threading
import time
from types import SimpleNamespace

import pytest

from app.models import RetrievedChunk
from app.services import sparse_vector_service as svc
from app.services import vector_store

DOCS = [
    {"text": "kubernetes deployment rolling update strategy", "source": "a.pdf", "id": "1"},
    {"text": "pod crashloopbackoff debugging steps", "source": "b.pdf", "id": "2"},
    {"text": "node pressure eviction thresholds", "source": "c.pdf", "id": "3"},
]


@pytest.fixture(autouse=True)
def reset_cache(monkeypatch):
    monkeypatch.setattr(vector_store, "_snapshot", None)
    monkeypatch.setattr(vector_store, "_generation", 0)


@pytest.fixture
def fetch_counter(monkeypatch):
    state = {"calls": 0, "docs": list(DOCS)}

    def fake_fetch(*args, **kwargs):
        state["calls"] += 1
        return list(state["docs"])

    monkeypatch.setattr(vector_store, "_fetch_all_documents", fake_fetch)
    return state


def test_index_built_once_and_reused(fetch_counter):
    first = vector_store._build_sparse_index()
    second = vector_store._build_sparse_index()
    assert first is second
    assert fetch_counter["calls"] == 1


def test_repeated_searches_do_not_refit(fetch_counter, monkeypatch):
    fit_calls = {"n": 0}
    real_fit = svc.SparseVectorIndex.fit

    def counting_fit(self, documents):
        fit_calls["n"] += 1
        return real_fit(self, documents)

    monkeypatch.setattr(svc.SparseVectorIndex, "fit", counting_fit)
    for _ in range(5):
        vector_store.sparse_search("pod debugging", top_k=3)
    assert fit_calls["n"] == 1
    assert fetch_counter["calls"] == 1


def test_query_uses_transform_not_fit(fetch_counter):
    index = vector_store._build_sparse_index()

    class Guard:
        def __init__(self, inner):
            self.inner = inner
            self.transformed = 0

        def transform(self, x):
            self.transformed += 1
            return self.inner.transform(x)

        def fit(self, *a, **k):
            raise AssertionError("fit called during query")

        def fit_transform(self, *a, **k):
            raise AssertionError("fit_transform called during query")

    guard = Guard(index.vectorizer)
    index.vectorizer = guard
    results = index.search("rolling update", top_k=3)
    assert guard.transformed == 1
    assert results and results[0].source == "a.pdf"


def test_invalidation_triggers_rebuild(fetch_counter):
    first = vector_store._build_sparse_index()
    vector_store.invalidate_sparse_index()
    fetch_counter["docs"].append({"text": "new storage class doc", "source": "d.pdf", "id": "4"})
    second = vector_store._build_sparse_index()
    assert second is not first
    assert fetch_counter["calls"] == 2
    assert [r.source for r in second.search("storage class")] == ["d.pdf"]


def test_deletion_is_reflected_after_invalidation(fetch_counter):
    vector_store._build_sparse_index()
    fetch_counter["docs"].pop(0)
    vector_store.invalidate_sparse_index()
    assert vector_store.sparse_search("rolling update") == []


def test_empty_collection_returns_empty_and_is_cached(fetch_counter):
    fetch_counter["docs"] = []
    assert vector_store.sparse_search("anything") == []
    assert vector_store.sparse_search("anything") == []
    assert fetch_counter["calls"] == 1


def test_all_stop_word_collection_is_handled(fetch_counter):
    fetch_counter["docs"] = [{"text": "the and of", "source": "x", "id": "1"}]
    assert vector_store.sparse_search("the") == []


def test_upsert_invalidates_even_when_upsert_fails(monkeypatch, fetch_counter):
    vector_store._build_sparse_index()
    gen_before = vector_store._generation

    class FailingClient:
        def upsert(self, **kwargs):
            raise ConnectionError("boom")

    monkeypatch.setattr(vector_store, "ensure_collection", lambda: None)
    monkeypatch.setattr(vector_store, "get_client", lambda: FailingClient())
    with pytest.raises(ConnectionError):
        vector_store.upsert_chunks([RetrievedChunk(text="t", source="s", score=0.0)], [[0.0]])
    assert vector_store._generation == gen_before + 1
    vector_store._build_sparse_index()
    assert fetch_counter["calls"] == 2


def test_upsert_success_invalidates(monkeypatch, fetch_counter):
    vector_store._build_sparse_index()
    uploaded = []
    fake = SimpleNamespace(upsert=lambda **kw: uploaded.append(kw))
    monkeypatch.setattr(vector_store, "ensure_collection", lambda: None)
    monkeypatch.setattr(vector_store, "get_client", lambda: fake)
    vector_store.upsert_chunks([RetrievedChunk(text="t", source="s", score=0.0)], [[0.0]])
    assert len(uploaded) == 1
    vector_store._build_sparse_index()
    assert fetch_counter["calls"] == 2


def test_build_failure_publishes_nothing_and_retries(monkeypatch):
    calls = {"n": 0}

    def flaky_fetch(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("qdrant down")
        return list(DOCS)

    monkeypatch.setattr(vector_store, "_fetch_all_documents", flaky_fetch)
    with pytest.raises(ConnectionError):
        vector_store._build_sparse_index()
    assert vector_store._snapshot is None
    assert vector_store.sparse_search("pod debugging")  # retry succeeds
    assert calls["n"] == 2


def test_concurrent_first_searches_build_once(monkeypatch):
    calls = {"n": 0}

    def slow_construct():
        calls["n"] += 1
        time.sleep(0.2)
        idx = svc.SparseVectorIndex()
        idx.fit(list(DOCS))
        return idx

    monkeypatch.setattr(vector_store, "_construct_sparse_index", slow_construct)
    barrier = threading.Barrier(8)
    out = []

    def worker():
        barrier.wait()
        out.append(vector_store._build_sparse_index())

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert calls["n"] == 1
    assert len({id(i) for i in out}) == 1


def test_invalidation_during_build_forces_rebuild(monkeypatch):
    calls = {"n": 0}

    def construct_with_race():
        calls["n"] += 1
        if calls["n"] == 1:
            vector_store.invalidate_sparse_index()  # an upload lands mid-build
        idx = svc.SparseVectorIndex()
        idx.fit(list(DOCS))
        return idx

    monkeypatch.setattr(vector_store, "_construct_sparse_index", construct_with_race)
    vector_store._build_sparse_index()
    vector_store._build_sparse_index()
    assert calls["n"] == 2  # first result was stale, so the second call rebuilt


def test_searches_during_invalidation_never_error(fetch_counter):
    stop = threading.Event()
    errors = []

    def searcher():
        while not stop.is_set():
            try:
                vector_store.sparse_search("pod debugging", top_k=3)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

    threads = [threading.Thread(target=searcher) for _ in range(4)]
    for t in threads:
        t.start()
    for _ in range(50):
        vector_store.invalidate_sparse_index()
        time.sleep(0.002)
    stop.set()
    for t in threads:
        t.join()
    assert errors == []


def test_hybrid_search_matches_manual_rrf(monkeypatch, fetch_counter):
    dense = [
        RetrievedChunk(text=DOCS[1]["text"], source="b.pdf", score=0.9),
        RetrievedChunk(text=DOCS[2]["text"], source="c.pdf", score=0.8),
    ]
    monkeypatch.setattr(vector_store, "search", lambda emb, top_k=5: dense)
    got = vector_store.hybrid_search([0.0], "pod debugging", top_k=3)
    sparse = vector_store._build_sparse_index().search("pod debugging", top_k=20)
    expected = svc.fuse_rrf([dense, sparse], rrf_k=60)[:3]
    assert [(c.text, c.source, c.score) for c in got] == [
        (c.text, c.source, c.score) for c in expected
    ]


def test_fit_failure_does_not_leave_partial_state():
    idx = svc.SparseVectorIndex()
    idx.fit(list(DOCS))
    old_matrix, old_docs = idx.matrix, idx.documents

    class Boom:
        def fit_transform(self, texts):
            raise ValueError("some unrelated bug")

    idx.vectorizer = Boom()
    with pytest.raises(ValueError):
        idx.fit([{"text": "x", "source": "y"}])
    assert idx.matrix is old_matrix and idx.documents is old_docs
