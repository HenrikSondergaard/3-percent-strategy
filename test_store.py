#!/usr/bin/env python3
"""Tests for the storage layer: what gets written where, and what happens when a backend
is down. Run standalone (no pytest needed):   python3 test_store.py
"""

import tempfile
from pathlib import Path

import store


class Memory:
    def __init__(self, name="memory"):
        self.name, self.docs, self.down = name, {}, False

    def put(self, doc_id, doc):
        if self.down:
            raise OSError("down")
        self.docs[doc_id] = doc

    def chain_ids(self):
        if self.down:
            raise OSError("down")
        return [d for d in self.docs if d.startswith("chain-")]

    def delete(self, doc_id):
        del self.docs[doc_id]


def test_document_names():
    m = Memory()
    s = store.Store([m])
    store.write_chain(s, {"expiration": "2026-12-18", "rows": []})
    store.write_expirations(s, ["2026-12-18"])
    store.write_vix(s, {"vix": 24.1})
    assert set(m.docs) == {"chain-2026-12-18", "expirations", "vix"}


def test_cleanup_removes_only_stale_chains():
    m = Memory()
    s = store.Store([m])
    for d in ("2026-12-11", "2026-12-18"):
        store.write_chain(s, {"expiration": d})
    store.write_vix(s, {"vix": 1})
    store.cleanup_stale(s, keep={"2026-12-18"})
    assert set(m.docs) == {"chain-2026-12-18", "vix"}


def test_one_backend_down_does_not_stop_the_other():
    a, b = Memory("a"), Memory("b")
    a.down = True
    s = store.Store([a, b])
    store.write_vix(s, {"vix": 1})
    store.cleanup_stale(s, keep=set())
    assert b.docs == {"vix": {"vix": 1}}
    a.down = False
    store.write_vix(s, {"vix": 2})
    assert a.docs == b.docs == {"vix": {"vix": 2}}


def test_all_backends_down_raises():
    m = Memory()
    m.down = True
    try:
        store.write_vix(store.Store([m]), {"vix": 1})
    except OSError:
        return
    raise AssertionError("expected the write error to surface")


class Response:
    def __init__(self, status):
        self.status_code, self.ok = status, status < 400

    def raise_for_status(self):
        if not self.ok:
            raise OSError(self.status_code)

    def json(self):
        return {"token": "new"}


def pocketbase(*statuses):
    """A PocketBase whose requests answer with `statuses` in turn, and a call log."""
    pb = store.PocketBase.__new__(store.PocketBase)
    pb.url, pb.email, pb.password = "http://pb", "w", "p"
    answers, calls = iter(statuses), []

    class Http:
        headers = {"Authorization": "old"}

        def request(self, method, url, **kw):
            calls.append((method, self.headers.get("Authorization")))
            return Response(next(answers))

        def post(self, url, **kw):
            assert "Authorization" not in self.headers     # stale tokens fail the login
            calls.append(("LOGIN", None))
            return Response(200)

    pb.http = Http()
    return pb, calls


def test_pocketbase_creates_missing_document():
    pb, calls = pocketbase(404, 200)
    pb.put("vix", {})
    assert [m for m, _ in calls] == ["PATCH", "POST"]


def test_pocketbase_signs_in_again_when_token_expired():
    pb, calls = pocketbase(401, 200)
    pb.put("vix", {})
    assert calls == [("PATCH", "old"), ("LOGIN", None), ("PATCH", "new")]


def test_read_env_file():
    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / "x.env"
        assert store.read_env_file(f) == {}
        f.write_text("# note=1\nA=b=c\n\nD= e \n")
        assert store.read_env_file(f) == {"A": "b=c", "D": "e"}


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for fn in fns:
        fn()
        print(f"  ok  {fn.__name__}")
    print(f"\nAll {len(fns)} store tests passed.")
