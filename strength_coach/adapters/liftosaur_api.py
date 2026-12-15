"""Liftosaur API adapter (read-only): history records -> canonical sessions.

Needs a Liftosaur Premium account and an API key (Settings, API keys). The
runner is ``scripts/sync_liftosaur.py``; this module has no config of its own
beyond the optional ``LIFTOSAUR_API_BASE`` (default
``https://www.liftosaur.com/api/v1``).

``fetch(since, until, client)`` calls ``GET {base}/history`` with
``startDate``/``endDate`` (``YYYY-MM-DD``; ``since=None`` omits startDate for a
full backfill) and ``limit=200``, follows ``data.nextCursor`` while
``data.hasMore`` (guarded by MAX_PAGES), and parses each ``{id, text}`` record
with ``liftosaur_text.parse_record``. ``client`` is any callable
``client(url) -> dict`` (decoded JSON), so tests never touch the network.

Bad records: ``fetch_all`` isolates them. It returns a ``FetchResult`` whose
``bad`` list holds ``{"id", "error"}`` per unparseable record, next to the
sessions that did parse. ``fetch`` is the strict form of the contract
signature: it returns a ``ParsedImport`` and raises ``FetchError`` if any
record was bad.

``make_client(key)`` is the default HTTP client: stdlib urllib, GET only,
``Authorization: Bearer`` header, 15 s timeout. 429 and 503 are retried
honoring ``Retry-After``, else exponential backoff with jitter, up to
MAX_RETRIES; every request (retries included) counts against a per-run budget.
401/403 raise ``AuthError``. The key never appears in an exception message.
"""

import json
import os
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

from ..models import ParsedImport
from . import liftosaur_text

SOURCE = "liftosaur"
API_BASE = os.environ.get(
    "LIFTOSAUR_API_BASE", "https://www.liftosaur.com/api/v1").rstrip("/")
REQUEST_TIMEOUT = 15
PAGE_LIMIT = 200
MAX_PAGES = 100  # runaway-pagination guard
MAX_RETRIES = 4
REQUEST_BUDGET = 60  # HTTP requests per run, retries included
BACKOFF_BASE_S = 2.0
BACKOFF_CAP_S = 60.0


class ApiError(RuntimeError):
    """Any API failure: HTTP error after retries, bad JSON, runaway paging."""


class AuthError(ApiError):
    """The key was rejected (401/403)."""


class BudgetExceeded(ApiError):
    """The per-run request budget ran out."""


class FetchError(ApiError):
    """Strict ``fetch`` found unparseable records."""


@dataclass
class FetchResult:
    parsed: ParsedImport
    seen: int = 0  # records returned by the API
    bad: list = field(default_factory=list)  # [{"id", "error"}]


def _url(base: str, since, until, cursor) -> str:
    q = {}
    if since:
        q["startDate"] = str(since)
    if until:
        q["endDate"] = str(until)
    q["limit"] = PAGE_LIMIT
    if cursor is not None:
        q["cursor"] = cursor
    return f"{base}/history?{urllib.parse.urlencode(q)}"


def fetch_all(since, until, client, base: str = None) -> FetchResult:
    base = (base or API_BASE).rstrip("/")
    records, cursor = [], None
    for _ in range(MAX_PAGES):
        body = client(_url(base, since, until, cursor)) or {}
        data = body.get("data") or {}
        records += data.get("records") or []
        cursor = data.get("nextCursor")
        if not (data.get("hasMore") and cursor is not None):
            break
    else:
        raise ApiError(f"pagination exceeded {MAX_PAGES} pages")
    sessions, bad = [], []
    for rec in records:
        try:
            s = liftosaur_text.parse_record(rec)
        except Exception as e:  # noqa: BLE001 - isolate one bad record
            bad.append({"id": rec.get("id") if isinstance(rec, dict) else None,
                        "error": str(e)[:300]})
            continue
        if s is not None:
            sessions.append(s)
    return FetchResult(
        ParsedImport(source=SOURCE, filename="liftosaur-api", sessions=sessions),
        seen=len(records), bad=bad)


def fetch(since, until, client, base: str = None) -> ParsedImport:
    res = fetch_all(since, until, client, base)
    if res.bad:
        raise FetchError(
            f"{len(res.bad)} unparseable record(s); first: "
            f"{res.bad[0]['id']}: {res.bad[0]['error']}")
    return res.parsed


def read_api_key(path: str) -> str:
    """Read LIFTOSAUR_API_KEY=... from the file at ``path``."""
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line.startswith("LIFTOSAUR_API_KEY="):
                key = line.split("=", 1)[1].strip().strip("'\"")
                if key:
                    return key
    raise ApiError(f"LIFTOSAUR_API_KEY missing from {path}")


def _retry_delay(err, attempt: int) -> float:
    raw = err.headers.get("Retry-After") if getattr(err, "headers", None) else None
    try:
        return min(max(float(raw), 0.0), BACKOFF_CAP_S)
    except (TypeError, ValueError):
        pass
    return min(BACKOFF_BASE_S * 2 ** attempt, BACKOFF_CAP_S) + random.uniform(0, 1)


def make_client(key: str, budget: int = REQUEST_BUDGET, max_retries: int = MAX_RETRIES):
    """Default client: ``client(url) -> dict``. GET only. ``budget`` is shared
    by every call made through the returned client."""
    used = [0]

    def client(url: str) -> dict:
        for attempt in range(max_retries + 1):
            if used[0] >= budget:
                raise BudgetExceeded(f"request budget of {budget} exhausted")
            used[0] += 1
            req = urllib.request.Request(
                url, method="GET", headers={"Authorization": f"Bearer {key}"})
            try:
                with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                if e.code in (401, 403):
                    raise AuthError(
                        f"Liftosaur API rejected the key (HTTP {e.code})") from None
                if e.code in (429, 503) and attempt < max_retries:
                    time.sleep(_retry_delay(e, attempt))
                    continue
                raise ApiError(f"Liftosaur API HTTP {e.code}") from None
            except urllib.error.URLError as e:
                raise ApiError(f"Liftosaur API unreachable: {e.reason}") from None
            except ValueError as e:
                raise ApiError(f"Liftosaur API returned non-JSON: {e}") from None
        raise ApiError("unreachable")  # pragma: no cover

    return client
