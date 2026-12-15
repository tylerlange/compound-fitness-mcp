"""Liftosaur API adapter. No network: the client is injected or urlopen is
patched. Fixture data is fictional."""
import io
import json
import urllib.error

import pytest

from strength_coach.adapters import liftosaur_api as api


def rec(i, body="  Bench Press, Barbell / 3x5 100lb @8"):
    return {"id": i, "text": '2030-01-05T18:00:00Z / program: "Demo" / dayName: "Day A" / '
            f"duration: 600s / exercises: {{\n{body}\n}}"}


def page(records, more=False, cursor=None):
    return {"data": {"records": records, "hasMore": more, "nextCursor": cursor}}


class Resp:
    def __init__(self, body):
        self._b = json.dumps(body).encode()

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def http_error(url, code, retry_after=None):
    hdrs = {"Retry-After": retry_after} if retry_after else {}
    return urllib.error.HTTPError(url, code, "x", hdrs, io.BytesIO(b""))


def test_pagination_follows_cursor():
    urls = []
    pages = iter([page([rec(1)], True, 55), page([rec(2)], False, None)])

    def client(url):
        urls.append(url)
        return next(pages)

    parsed = api.fetch("2030-01-01", "2030-01-31", client)
    assert parsed.source == "liftosaur"
    assert [s.source_session_key for s in parsed.sessions] == ["1", "2"]
    assert "startDate=2030-01-01" in urls[0] and "endDate=2030-01-31" in urls[0]
    assert "limit=200" in urls[0] and "cursor" not in urls[0]
    assert "cursor=55" in urls[1]


def test_backfill_has_no_start_date():
    urls = []
    api.fetch(None, "2030-01-31", lambda u: (urls.append(u), page([]))[1])
    assert "startDate" not in urls[0] and "endDate=2030-01-31" in urls[0]


def test_runaway_pagination_guard():
    with pytest.raises(api.ApiError, match="pagination"):
        api.fetch(None, None, lambda u: page([], True, 1))


def test_bad_record_isolated_in_fetch_all_and_strict_in_fetch():
    client = lambda u: page([rec(1, "  Bench / garbage"), rec(2), rec(3, "")])  # noqa: E731
    res = api.fetch_all(None, None, client)
    assert res.seen == 3
    assert [s.source_session_key for s in res.parsed.sessions] == ["2"]
    assert len(res.bad) == 1 and res.bad[0]["id"] == 1 and res.bad[0]["error"]
    with pytest.raises(api.FetchError, match="1:"):
        api.fetch(None, None, client)


def test_only_get_issued_with_bearer_and_timeout(monkeypatch):
    seen = []

    def fake_urlopen(req, timeout=None):
        seen.append((req.get_method(), req.data, timeout,
                     req.get_header("Authorization")))
        return Resp(page([rec(1)], True, 1) if len(seen) == 1 else page([]))

    monkeypatch.setattr(api.urllib.request, "urlopen", fake_urlopen)
    api.fetch(None, None, api.make_client("demo-key"))
    assert len(seen) == 2
    assert all(m == "GET" and d is None and t == 15 and a == "Bearer demo-key"
               for m, d, t, a in seen)


def test_source_has_no_write_verbs():
    src = open(api.__file__).read()
    for bad in ('method="POST"', 'method="PUT"', 'method="PATCH"',
                'method="DELETE"', "requests.", "data="):
        assert bad not in src, bad


@pytest.mark.parametrize("code", [401, 403])
def test_auth_error_never_contains_key(monkeypatch, code):
    def fake_urlopen(req, timeout=None):
        raise http_error(req.full_url, code)

    monkeypatch.setattr(api.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(api.AuthError) as ei:
        api.make_client("demo-secret-key")("https://example.invalid/history")
    assert "demo-secret-key" not in str(ei.value) and str(code) in str(ei.value)


def test_retry_after_honored(monkeypatch):
    calls, sleeps = [], []

    def fake_urlopen(req, timeout=None):
        calls.append(1)
        if len(calls) == 1:
            raise http_error(req.full_url, 429, "7")
        return Resp(page([]))

    monkeypatch.setattr(api.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(api.time, "sleep", sleeps.append)
    assert api.make_client("k")("https://example.invalid/h") == page([])
    assert sleeps == [7.0] and len(calls) == 2


def test_backoff_without_retry_after_and_retry_cap(monkeypatch):
    sleeps = []

    def fake_urlopen(req, timeout=None):
        raise http_error(req.full_url, 503)

    monkeypatch.setattr(api.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(api.time, "sleep", sleeps.append)
    with pytest.raises(api.ApiError, match="503"):
        api.make_client("k", budget=50, max_retries=3)("https://example.invalid/h")
    assert len(sleeps) == 3
    assert 2 <= sleeps[0] < 3 and 4 <= sleeps[1] < 5 and 8 <= sleeps[2] < 9


def test_budget_exhaustion_stops(monkeypatch):
    calls = []

    def fake_urlopen(req, timeout=None):
        calls.append(1)
        raise http_error(req.full_url, 429, "0")

    monkeypatch.setattr(api.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(api.time, "sleep", lambda s: None)
    with pytest.raises(api.BudgetExceeded):
        api.make_client("k", budget=3, max_retries=10)("https://example.invalid/h")
    assert len(calls) == 3


def test_budget_is_shared_across_calls(monkeypatch):
    monkeypatch.setattr(api.urllib.request, "urlopen",
                        lambda req, timeout=None: Resp(page([])))
    client = api.make_client("k", budget=2)
    client("https://example.invalid/a")
    client("https://example.invalid/b")
    with pytest.raises(api.BudgetExceeded):
        client("https://example.invalid/c")


def test_read_api_key_by_path(tmp_path):
    p = tmp_path / "k.env"
    p.write_text("# c\nOTHER=1\nLIFTOSAUR_API_KEY='abc123'\n")
    assert api.read_api_key(str(p)) == "abc123"
    p.write_text("OTHER=1\n")
    with pytest.raises(api.ApiError):
        api.read_api_key(str(p))
