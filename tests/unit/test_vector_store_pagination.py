from types import SimpleNamespace

import pytest

from app.services import vector_store


class FakeScrollClient:
    """Minimal stand-in for QdrantClient.scroll using an integer cursor."""

    def __init__(self, points, fail_on_call=None, stuck_cursor=False):
        self.points = points
        self.calls = []
        self.fail_on_call = fail_on_call
        self.stuck_cursor = stuck_cursor

    def scroll(self, collection_name, limit, offset=None, with_payload=True, with_vectors=False):
        self.calls.append(offset)
        if self.fail_on_call is not None and len(self.calls) == self.fail_on_call:
            raise ConnectionError("qdrant unavailable")
        start = offset or 0
        end = start + limit
        page = self.points[start:end]
        if self.stuck_cursor:
            return page, 1  # always returns the same cursor
        return page, (end if end < len(self.points) else None)


def make_points(n):
    return [
        SimpleNamespace(id=f"id-{i}", payload={"text": f"doc {i}", "source": f"s{i}.pdf"})
        for i in range(n)
    ]


def test_empty_collection_returns_empty_list():
    client = FakeScrollClient([])
    assert vector_store._fetch_all_documents(client, page_size=10) == []
    assert len(client.calls) == 1


def test_single_page():
    client = FakeScrollClient(make_points(5))
    docs = vector_store._fetch_all_documents(client, page_size=10)
    assert [d["id"] for d in docs] == [f"id-{i}" for i in range(5)]
    assert len(client.calls) == 1


def test_multiple_pages_follow_cursor():
    client = FakeScrollClient(make_points(25))
    docs = vector_store._fetch_all_documents(client, page_size=10)
    assert len(docs) == 25
    assert client.calls == [None, 10, 20]


@pytest.mark.parametrize("n", [500, 10_000, 10_500, 20_000])
def test_large_collections_are_fully_fetched(n):
    client = FakeScrollClient(make_points(n))
    docs = vector_store._fetch_all_documents(client)  # default page size
    assert len(docs) == n
    assert len({d["id"] for d in docs}) == n


def test_old_limit_would_have_lost_points():
    # Documents the bug: a single call with limit=10000 sees only 10,000 of 10,500.
    client = FakeScrollClient(make_points(10_500))
    first_page, _ = client.scroll("c", limit=10_000)
    assert len(first_page) == 10_000


def test_repeated_ids_are_not_duplicated():
    points = make_points(3) + make_points(3)  # same ids again
    client = FakeScrollClient(points)
    docs = vector_store._fetch_all_documents(client, page_size=4)
    assert [d["id"] for d in docs] == ["id-0", "id-1", "id-2"]


def test_stuck_cursor_raises_instead_of_looping():
    client = FakeScrollClient(make_points(50), stuck_cursor=True)
    with pytest.raises(RuntimeError, match="did not advance"):
        vector_store._fetch_all_documents(client, page_size=10)


def test_client_error_mid_scan_propagates_without_partial_result():
    client = FakeScrollClient(make_points(30), fail_on_call=2)
    with pytest.raises(ConnectionError):
        vector_store._fetch_all_documents(client, page_size=10)


def test_missing_payload_keeps_empty_defaults():
    points = [
        SimpleNamespace(id="a", payload=None),
        SimpleNamespace(id="b", payload={"text": "hello"}),
    ]
    docs = vector_store._fetch_all_documents(FakeScrollClient(points), page_size=10)
    assert docs == [
        {"text": "", "source": "", "id": "a"},
        {"text": "hello", "source": "", "id": "b"},
    ]
