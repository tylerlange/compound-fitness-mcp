"""scripts/sync_liftosaur.py end to end with an injected client. No network."""
import hashlib
import importlib.util
import json
import os

import pytest

from strength_coach import db
from strength_coach.adapters import liftosaur_api

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture
def sync(tmp_path, monkeypatch):
    for v in ("DB_PATH", "LIFTOSAUR_ENV_PATH", "LIFTOSAUR_LOG_PATH"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("COACH_DATA_DIR", str(tmp_path))
    spec = importlib.util.spec_from_file_location(
        "sync_liftosaur", os.path.join(ROOT, "scripts", "sync_liftosaur.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def rec(i, body="  Bench Press, Barbell / 3x5 100lb @8"):
    return {"id": i, "text": '2030-01-05T18:00:00Z / program: "Demo" / dayName: "Day A" / '
            f"duration: 600s / exercises: {{\n{body}\n}}"}


def client_of(*records):
    urls = []

    def client(url):
        urls.append(url)
        return {"data": {"records": list(records), "hasMore": False, "nextCursor": None}}

    client.urls = urls
    return client


def last_log(tmp_path):
    return json.loads((tmp_path / "liftosaur-log.jsonl").read_text().splitlines()[-1])


def md5(p):
    return hashlib.md5(p.read_bytes()).hexdigest()


def test_requires_data_dir(sync, monkeypatch, capsys):
    monkeypatch.setenv("COACH_DATA_DIR", "")
    assert sync.main([], client=client_of()) == 2


def test_dry_run_writes_nothing_and_creates_no_store(sync, tmp_path, capsys):
    c = client_of(rec(1))
    assert sync.main(["--dry-run", "--all"], client=c) == 0
    out = capsys.readouterr().out
    assert "2030-01-05" in out and "1 session" in out
    assert "startDate" not in c.urls[0]
    assert not (tmp_path / "training.db").exists()
    assert not (tmp_path / "liftosaur-log.jsonl").exists()


def test_dry_run_leaves_existing_store_unchanged(sync, tmp_path):
    p = tmp_path / "training.db"
    conn = db.connect(str(p))
    db.init_schema(conn)
    conn.close()
    before = md5(p)
    assert sync.main(["--dry-run"], client=client_of(rec(1))) == 0
    assert md5(p) == before


def test_real_run_then_idempotent_rerun(sync, tmp_path):
    c = client_of(rec(1), rec(2))
    assert sync.main(["--since", "2030-01-01"], client=c) == 0
    assert "startDate=2030-01-01" in c.urls[0]
    e = last_log(tmp_path)
    assert (e["status"], e["new_count"], e["updated_count"], e["seen"]) == ("ok", 2, 0, 2)
    assert sync.main([], client=client_of(rec(1), rec(2))) == 0
    e = last_log(tmp_path)
    assert (e["status"], e["new_count"], e["updated_count"]) == ("ok", 0, 2)
    conn = db.connect(str(tmp_path / "training.db"))
    assert conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 2
    conn.close()


def test_default_window_is_14_days(sync, tmp_path):
    from datetime import datetime, timedelta, timezone
    c = client_of()
    sync.main(["--dry-run"], client=c)
    want = (datetime.now(timezone.utc) - timedelta(days=14)).strftime("%Y-%m-%d")
    assert f"startDate={want}" in c.urls[0]


def test_reconcile_by_id_updates_not_duplicates(sync, tmp_path):
    conn = db.connect(str(tmp_path / "training.db"))
    db.init_schema(conn)
    conn.execute(
        "INSERT INTO sessions (date, activity_type, source, workout, source_session_key, created_at)"
        " VALUES ('2030-01-06', 'strength', 'liftosaur', 'Demo', '1', '2030-01-06T00:00:00Z')")
    conn.commit()
    conn.close()
    assert sync.main([], client=client_of(rec(1))) == 0
    e = last_log(tmp_path)
    assert (e["new_count"], e["updated_count"]) == (0, 1)
    conn = db.connect(str(tmp_path / "training.db"))
    rows = [tuple(r) for r in conn.execute("SELECT date, workout FROM sessions")]
    conn.close()
    assert rows == [("2030-01-06", "Demo")]


def test_bad_record_isolated_logged_and_exit_nonzero(sync, tmp_path):
    assert sync.main([], client=client_of(rec(1, "  X / nope"), rec(2))) == 1
    e = last_log(tmp_path)
    assert e["status"] == "failed" and e["new_count"] == 1
    assert e["first_bad"]["id"] == 1 and "1:" in e["error"]


def test_api_failure_writes_nothing_and_logs_failed(sync, tmp_path):
    def boom(url):
        raise liftosaur_api.ApiError("Liftosaur API HTTP 500")

    assert sync.main([], client=boom) == 1
    e = last_log(tmp_path)
    assert e["status"] == "failed" and "500" in e["error"]
    assert not (tmp_path / "training.db").exists()


def test_key_read_by_path_and_never_logged(sync, tmp_path, monkeypatch):
    keyfile = tmp_path / "custom.env"
    keyfile.write_text("LIFTOSAUR_API_KEY=demo-secret-key\n")
    monkeypatch.setenv("LIFTOSAUR_ENV_PATH", str(keyfile))
    monkeypatch.delenv("LIFTOSAUR_API_KEY", raising=False)
    got = {}

    def fake_make_client(key, *a, **k):
        got["key"] = key
        return client_of(rec(1))

    monkeypatch.setattr(liftosaur_api, "make_client", fake_make_client)
    assert sync.main([]) == 0
    assert got["key"] == "demo-secret-key"
    assert "demo-secret-key" not in (tmp_path / "liftosaur-log.jsonl").read_text()


def test_missing_key_file_fails_cleanly(sync, tmp_path):
    assert sync.main([]) == 1
    assert last_log(tmp_path)["status"] == "failed"
    assert not (tmp_path / "training.db").exists()


def test_all_and_since_exclusive(sync):
    with pytest.raises(SystemExit):
        sync.main(["--all", "--since", "2030-01-01"], client=client_of())
