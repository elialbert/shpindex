"""Diagnostics ingest (§25): allow-list, isolation, caps, gzip bomb, replay."""

import gzip
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from booksync.config import Settings
from booksync.main import create_app
from booksync.models import Diagnostic

URL = "/v1/diagnostics"


@pytest.fixture
def diag(db_engine, tmp_path: Path, monkeypatch, library_users):
    """Client where only reader-0 is allow-listed; reader-1 is not."""
    monkeypatch.setenv("BOOKSYNC_DIAGNOSTICS_USERS", " Reader-0 ,, other ")
    settings = Settings(
        database_url=db_engine.url.render_as_string(hide_password=False),
        data_dir=tmp_path,
        jobs_enabled=False,
    )
    with TestClient(create_app(settings)) as client:
        client.listed, client.unlisted = library_users
        yield client


def body(seq=1, kind="perf", lines=None, **extra):
    return {
        "device_id": "dev-A",
        "app_version": "1.2",
        "build": "42",
        "kind": kind,
        "batch_seq": seq,
        "lines": (
            [{"ts": "2026-12-12T10:00:00Z", "text": "open book 12ms"}]
            if lines is None
            else lines
        ),
        **extra,
    }


def post(client, who, payload, *, gz=False, raw=None):
    headers = dict(who.headers)
    data = raw if raw is not None else json.dumps(payload).encode()
    headers["Content-Type"] = "application/json"
    if gz:
        data = gzip.compress(data)
        headers["Content-Encoding"] = "gzip"
    return client.post(URL, content=data, headers=headers)


def rows(db_engine, user_id=None):
    with Session(db_engine) as s:
        query = select(Diagnostic)
        if user_id:
            query = query.where(Diagnostic.user_id == user_id)
        return list(s.scalars(query))


def test_me_reports_flag_per_user(diag):
    on = diag.get("/v1/me", headers=diag.listed.headers).json()
    off = diag.get("/v1/me", headers=diag.unlisted.headers).json()
    assert on["diagnostics_upload"] is True
    assert off["diagnostics_upload"] is False


def test_empty_allow_list_disables_for_everyone(
    db_engine, tmp_path, monkeypatch, library_users
):
    monkeypatch.setenv("BOOKSYNC_DIAGNOSTICS_USERS", "  , ")
    settings = Settings(
        database_url=db_engine.url.render_as_string(hide_password=False),
        data_dir=tmp_path,
        jobs_enabled=False,
    )
    with TestClient(create_app(settings)) as client:
        for user in library_users:
            assert post(client, user, body()).status_code == 403
            me = client.get("/v1/me", headers=user.headers).json()
            assert me["diagnostics_upload"] is False


def test_unlisted_user_gets_403_and_nothing_is_stored(diag, db_engine):
    assert post(diag, diag.unlisted, body()).status_code == 403
    assert post(diag, diag.unlisted, body(), gz=True).status_code == 403
    assert diag.get(URL, headers=diag.unlisted.headers).status_code == 403
    assert rows(db_engine) == []


def test_unauthenticated_is_401(diag):
    assert diag.post(URL, json=body()).status_code == 401
    assert diag.get(URL).status_code == 401


def test_upload_and_read_plain_and_gzip(diag, db_engine):
    r = post(diag, diag.listed, body(1))
    assert r.status_code == 200, r.text
    assert r.json() == {"accepted": 1, "duplicate": False}
    r = post(
        diag,
        diag.listed,
        body(
            2, kind="log", lines=[{"ts": "t1", "text": "a"}, {"ts": "t2", "text": "b"}]
        ),
        gz=True,
    )
    assert r.json() == {"accepted": 2, "duplicate": False}
    got = diag.get(URL, headers=diag.listed.headers).json()["items"]
    assert [i["text"] for i in got] == ["open book 12ms", "a", "b"]
    assert got[0]["build"] == "42" and got[0]["device_id"] == "dev-A"
    only_logs = diag.get(URL + "?kind=log", headers=diag.listed.headers).json()
    assert [i["text"] for i in only_logs["items"]] == ["a", "b"]
    assert len(rows(db_engine)) == 3


def test_read_isolation_between_users(diag, db_engine, monkeypatch):
    # Both users allow-listed; each sees only their own rows.
    diag.app.state.settings.diagnostics_users = "reader-0,reader-1"
    assert post(
        diag, diag.listed, body(1, lines=[{"ts": "t", "text": "mine"}])
    ).is_success
    assert post(
        diag, diag.unlisted, body(1, lines=[{"ts": "t", "text": "theirs"}])
    ).is_success
    mine = diag.get(URL, headers=diag.listed.headers).json()["items"]
    theirs = diag.get(URL, headers=diag.unlisted.headers).json()["items"]
    assert [i["text"] for i in mine] == ["mine"]
    assert [i["text"] for i in theirs] == ["theirs"]
    assert len(rows(db_engine, diag.listed.user_id)) == 1


def test_same_batch_key_for_two_users_does_not_collide(diag, db_engine):
    diag.app.state.settings.diagnostics_users = "reader-0,reader-1"
    assert post(diag, diag.listed, body(7)).json()["accepted"] == 1
    assert post(diag, diag.unlisted, body(7)).json() == {
        "accepted": 1,
        "duplicate": False,
    }


def test_replay_is_idempotent(diag, db_engine):
    payload = body(5, lines=[{"ts": "t", "text": "x"}, {"ts": "t", "text": "y"}])
    assert post(diag, diag.listed, payload).json()["accepted"] == 2
    again = post(diag, diag.listed, payload)
    assert again.status_code == 200
    assert again.json() == {"accepted": 0, "duplicate": True}
    assert len(rows(db_engine)) == 2
    # A different kind or device with the same seq is a different batch.
    assert post(diag, diag.listed, body(5, kind="log")).json()["accepted"] == 1
    other = body(5)
    other["device_id"] = "dev-B"
    assert post(diag, diag.listed, other).json()["accepted"] == 1


def test_line_count_cap(diag, db_engine):
    ok = [{"ts": "t", "text": "x"}] * 5000
    assert post(diag, diag.listed, body(1, lines=ok)).status_code == 200
    r = post(diag, diag.listed, body(2, lines=ok + [{"ts": "t", "text": "x"}]))
    assert r.status_code == 422
    assert len(rows(db_engine)) == 5000


def test_long_line_truncated_to_4kib(diag, db_engine):
    long = "é" * 4000  # 8000 bytes
    assert post(
        diag, diag.listed, body(1, lines=[{"ts": "t", "text": long}])
    ).is_success
    (row,) = rows(db_engine)
    assert len(row.text.encode()) <= 4096
    assert row.text and set(row.text) == {"é"}


def test_nul_and_surrogates_do_not_crash(diag, db_engine):
    raw = (
        b'{"device_id":"d","app_version":"1","build":"1","kind":"log",'
        b'"batch_seq":1,"lines":[{"ts":"t","text":"a\\u0000b\\ud800c"}]}'
    )
    r = post(diag, diag.listed, None, raw=raw)
    assert r.status_code == 200, r.text
    (row,) = rows(db_engine)
    assert "\x00" not in row.text and row.text.startswith("ab")


def test_decompressed_size_cap(diag, db_engine):
    big = [{"ts": "t", "text": "x" * 4000}] * 300  # ~1.2 MB decompressed
    payload = body(1, lines=big)
    assert len(json.dumps(payload)) > 1024 * 1024
    r = post(diag, diag.listed, payload, gz=True)
    assert r.status_code == 413
    # Same payload, plain: exceeds the 1 MiB cap as well (and is under 4 MiB).
    assert post(diag, diag.listed, payload).status_code == 413
    assert rows(db_engine) == []


def test_gzip_bomb_is_rejected_without_inflating(diag, db_engine, monkeypatch):
    import zlib

    bomb = gzip.compress(b"[" + b"0," * (16 * 1024 * 1024) + b"0]", 9)
    assert len(bomb) < 4 * 1024 * 1024
    peak = []
    real = zlib.decompressobj

    def spy(*a, **k):
        d = real(*a, **k)
        orig = d.decompress

        class Wrap:
            def __getattr__(self, name):
                return getattr(d, name)

            def decompress(self, data, max_length=0):
                out = orig(data, max_length)
                peak.append(len(out))
                return out

        return Wrap()

    monkeypatch.setattr("booksync.diagnostics.zlib.decompressobj", spy)
    r = diag.post(
        URL,
        content=bomb,
        headers={
            **diag.listed.headers,
            "Content-Type": "application/json",
            "Content-Encoding": "gzip",
        },
    )
    assert r.status_code == 413
    assert peak and max(peak) <= 1024 * 1024 + 1
    assert rows(db_engine) == []


@pytest.mark.parametrize(
    "raw,encoding",
    [
        (b"not json", None),
        (b"\x1f\x8b garbage", "gzip"),
        (gzip.compress(b'{"a": 1}')[:-6], "gzip"),  # truncated stream
        (gzip.compress(b"{}") + b"trailing", "gzip"),
        (b"{}", "br"),
        (b"[" * 100000 + b"]" * 100000, None),  # deep nesting
        (b"[]", None),
    ],
)
def test_malformed_bodies_are_4xx(diag, db_engine, raw, encoding):
    headers = {**diag.listed.headers, "Content-Type": "application/json"}
    if encoding:
        headers["Content-Encoding"] = encoding
    r = diag.post(URL, content=raw, headers=headers)
    assert 400 <= r.status_code < 500, r.text
    assert rows(db_engine) == []


@pytest.mark.parametrize(
    "mutate",
    [
        lambda b: b.update(kind="other"),
        lambda b: b.update(batch_seq="1"),
        lambda b: b.update(batch_seq=-1),
        lambda b: b.update(batch_seq=True),
        lambda b: b.update(device_id=""),
        lambda b: b.update(device_id="d" * 65),
        lambda b: b.update(lines=[{"ts": "t"}]),
        lambda b: b.update(lines="x"),
        lambda b: b.pop("device_id"),
    ],
)
def test_validation_errors_are_422(diag, mutate):
    payload = body()
    mutate(payload)
    assert post(diag, diag.listed, payload).status_code == 422


def test_rate_limit_60_per_hour_per_user(diag, db_engine):
    diag.app.state.settings.diagnostics_users = "reader-0,reader-1"
    for seq in range(60):
        assert post(diag, diag.listed, body(seq)).status_code == 200
    r = post(diag, diag.listed, body(1000))
    assert r.status_code == 429
    assert int(r.headers["Retry-After"]) > 0
    # Replays and invalid requests count too, and the other user is unaffected.
    assert post(diag, diag.listed, body(0)).status_code == 429
    assert post(diag, diag.unlisted, body(0)).status_code == 200
    assert len(rows(db_engine, diag.listed.user_id)) == 60


def test_rate_limit_resets_next_hour(diag, db_engine):
    for seq in range(60):
        post(diag, diag.listed, body(seq))
    assert post(diag, diag.listed, body(99)).status_code == 429
    with db_engine.begin() as c:
        c.execute(text('UPDATE request_budgets SET "window" = "window" - 61'))
    assert post(diag, diag.listed, body(99)).status_code == 200


def test_unlisted_requests_do_not_consume_listed_budget(diag):
    for seq in range(70):
        assert post(diag, diag.unlisted, body(seq)).status_code == 403
    assert post(diag, diag.listed, body(1)).status_code == 200


def test_retention_prunes_old_rows_on_insert(diag, db_engine):
    assert post(diag, diag.listed, body(1)).is_success
    old = datetime.now(UTC) - timedelta(days=31)
    with db_engine.begin() as c:
        c.execute(text("UPDATE diagnostics SET received_at = :t"), {"t": old})
    assert post(
        diag, diag.listed, body(2, lines=[{"ts": "t", "text": "new"}])
    ).is_success
    assert [r.text for r in rows(db_engine)] == ["new"]


def test_per_user_row_cap_drops_oldest(diag, db_engine, monkeypatch):
    monkeypatch.setattr("booksync.diagnostics.MAX_ROWS_PER_USER", 5)
    for seq in range(3):
        lines = [{"ts": "t", "text": f"{seq}-{i}"} for i in range(2)]
        assert post(diag, diag.listed, body(seq, lines=lines)).is_success
    texts = [r.text for r in sorted(rows(db_engine), key=lambda r: r.id)]
    assert texts == ["0-1", "1-0", "1-1", "2-0", "2-1"]


def test_get_filters_and_limit(diag, db_engine):
    assert post(
        diag,
        diag.listed,
        body(1, lines=[{"ts": "t", "text": f"{i}"} for i in range(10)]),
    ).is_success
    items = diag.get(URL + "?limit=3", headers=diag.listed.headers).json()["items"]
    assert [i["text"] for i in items] == ["7", "8", "9"]  # newest 3, oldest first
    future = (datetime.now(UTC) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert (
        diag.get(f"{URL}?since={future}", headers=diag.listed.headers).json()["items"]
        == []
    )
    past = (datetime.now(UTC) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert (
        len(
            diag.get(f"{URL}?since={past}", headers=diag.listed.headers).json()["items"]
        )
        == 10
    )
    for bad in ("limit=0", "limit=100000", "limit=x", "kind=bad", "since=yesterday"):
        assert diag.get(f"{URL}?{bad}", headers=diag.listed.headers).status_code in (
            400,
            422,
        )


def test_agent_credentials_cannot_use_diagnostics(diag, db_engine):
    from booksync.auth.tokens import mint_token

    with Session(db_engine) as s:
        secret, _ = mint_token(
            s,
            user_id=diag.listed.user_id,
            device_id=diag.listed.device_id,
            kind="agent",
            scopes=["read", "write"],
        )
        s.commit()
    headers = {"Authorization": f"Bearer {secret}", "Content-Type": "application/json"}
    assert diag.post(URL, content=b"{}", headers=headers).status_code == 403
    assert diag.get(URL, headers=headers).status_code == 403


def test_migration_up_down(db_engine, database_url):
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
    command.downgrade(config, "0015_reading_sessions")
    with db_engine.connect() as c:
        assert c.scalar(text("SELECT to_regclass('diagnostics')")) is None
    command.upgrade(config, "head")
    with Session(db_engine) as s:
        assert s.scalar(select(func.count()).select_from(Diagnostic)) == 0


def test_rejected_oversize_bodies_consume_budget(diag, db_engine):
    big = b"x" * (4 * 1024**2 + 1)
    for _ in range(3):
        assert post(diag, diag.listed, None, raw=big).status_code == 413
    # Declared-length rejection (no body sent) is charged as well.
    headers = {**diag.listed.headers, "Content-Type": "application/json"}
    lied = {**headers, "Content-Length": str(10 * 1024**2)}
    assert diag.post(URL, content=b"{}", headers=lied).status_code in {400, 413}
    with db_engine.connect() as c:
        count = c.scalar(
            text("SELECT count FROM request_budgets WHERE key LIKE 'diagnostics:%'")
        )
    assert count >= 3
    for _ in range(60):
        post(diag, diag.listed, None, raw=big)
    assert post(diag, diag.listed, body(1)).status_code == 429


def test_batch_key_is_idempotent_even_with_different_lines(diag, db_engine):
    one = body(7, lines=[{"ts": "t", "text": "a"}])
    two = body(7, lines=[{"ts": "t", "text": "a"}, {"ts": "t", "text": "b"}])
    assert post(diag, diag.listed, one).json()["accepted"] == 1
    again = post(diag, diag.listed, two)
    assert again.json() == {"accepted": 0, "duplicate": True}
    assert [r.text for r in rows(db_engine)] == ["a"]


def test_empty_batch_reserves_its_key(diag, db_engine):
    assert post(diag, diag.listed, body(8, lines=[])).json() == {
        "accepted": 0,
        "duplicate": False,
    }
    assert post(diag, diag.listed, body(8, lines=[])).json()["duplicate"] is True
    assert post(diag, diag.listed, body(8)).json() == {
        "accepted": 0,
        "duplicate": True,
    }
    assert rows(db_engine) == []


def test_pruned_batch_cannot_be_reinserted_by_retry(diag, db_engine):
    assert post(diag, diag.listed, body(9)).json()["accepted"] == 1
    with db_engine.begin() as c:
        c.execute(text("DELETE FROM diagnostics"))
    assert post(diag, diag.listed, body(9)).json() == {
        "accepted": 0,
        "duplicate": True,
    }
    assert rows(db_engine) == []


def test_old_receipts_are_pruned(diag, db_engine):
    assert post(diag, diag.listed, body(10)).is_success
    old = datetime.now(UTC) - timedelta(days=91)
    with db_engine.begin() as c:
        c.execute(text("UPDATE diagnostic_batches SET received_at = :t"), {"t": old})
    assert post(diag, diag.listed, body(11)).is_success
    with db_engine.connect() as c:
        seqs = c.scalars(text("SELECT batch_seq FROM diagnostic_batches")).all()
    assert seqs == [11]


def test_store_serializes_per_user(diag, db_engine):
    """A batch waits for the user's advisory lock, so insert+prune never interleave."""
    import threading

    from booksync.diagnostics import Batch, store_batch, user_lock_key

    user_id = diag.listed.user_id
    batch = Batch.model_validate(body(12))
    done = threading.Event()

    def run():
        with Session(db_engine) as s:
            store_batch(s, user_id, batch)
        done.set()

    with db_engine.connect() as holder:
        holder.execute(
            text("SELECT pg_advisory_lock(:k)"), {"k": user_lock_key(user_id)}
        )
        thread = threading.Thread(target=run)
        thread.start()
        assert not done.wait(0.7)
        holder.execute(
            text("SELECT pg_advisory_unlock(:k)"), {"k": user_lock_key(user_id)}
        )
    assert done.wait(10)
    thread.join()
    assert len(rows(db_engine)) == 1


def test_concurrent_batches_respect_row_cap(diag, db_engine, monkeypatch):
    import threading

    from booksync.diagnostics import Batch, store_batch

    monkeypatch.setattr("booksync.diagnostics.MAX_ROWS_PER_USER", 10)
    user_id = diag.listed.user_id
    for seq in range(2):
        lines = [{"ts": "t", "text": f"{seq}-{i}"} for i in range(5)]
        with Session(db_engine) as s:
            store_batch(s, user_id, Batch.model_validate(body(seq, lines=lines)))
    errors = []

    def run(seq):
        try:
            lines = [{"ts": "t", "text": f"c{seq}-{i}"} for i in range(5)]
            with Session(db_engine) as s:
                store_batch(s, user_id, Batch.model_validate(body(seq, lines=lines)))
        except Exception as error:  # noqa: BLE001
            errors.append(error)

    threads = [threading.Thread(target=run, args=(seq,)) for seq in (10, 11)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert len(rows(db_engine, user_id)) == 10


def test_me_flag_false_for_agent_and_read_only_tokens(diag, db_engine):
    from booksync.auth.tokens import mint_token

    def me(kind, scopes):
        with Session(db_engine) as s:
            secret, _ = mint_token(
                s,
                user_id=diag.listed.user_id,
                device_id=diag.listed.device_id,
                kind=kind,
                scopes=scopes,
            )
            s.commit()
        headers = {"Authorization": f"Bearer {secret}"}
        return diag.get("/v1/me", headers=headers).json()["diagnostics_upload"]

    assert me("agent", ["read", "write"]) is False
    assert me("api", ["read"]) is False
    assert me("api", ["read", "write"]) is True


@pytest.mark.parametrize("kind", ["crash", "metrics", "report"])
def test_new_kinds_are_accepted_and_readable(diag, db_engine, kind):
    assert post(diag, diag.listed, body(1, kind=kind)).json() == {
        "accepted": 1,
        "duplicate": False,
    }
    assert [r.kind for r in rows(db_engine)] == [kind]
    got = diag.get(f"{URL}?kind={kind}", headers=diag.listed.headers).json()["items"]
    assert [i["kind"] for i in got] == [kind]


def test_unknown_kind_is_still_rejected(diag, db_engine):
    assert post(diag, diag.listed, body(1, kind="other")).status_code == 422
    r = diag.get(URL + "?kind=other", headers=diag.listed.headers)
    assert r.status_code == 422
    assert rows(db_engine) == []


def test_report_rows_survive_30_day_prune_but_not_one_year(diag, db_engine):
    for seq, kind in enumerate(["perf", "report", "crash", "report"]):
        lines = [{"ts": "t", "text": f"{kind}-{seq}"}]
        assert post(diag, diag.listed, body(seq, kind=kind, lines=lines)).is_success
    ages = {"perf-0": 31, "report-1": 31, "crash-2": 31, "report-3": 366}
    with db_engine.begin() as c:
        for name, days in ages.items():
            c.execute(
                text("UPDATE diagnostics SET received_at = :t WHERE text = :n"),
                {"t": datetime.now(UTC) - timedelta(days=days), "n": name},
            )
    assert post(
        diag, diag.listed, body(9, lines=[{"ts": "t", "text": "new"}])
    ).is_success
    assert sorted(r.text for r in rows(db_engine)) == ["new", "report-1"]


def test_report_rows_count_toward_row_cap(diag, db_engine, monkeypatch):
    monkeypatch.setattr("booksync.diagnostics.MAX_ROWS_PER_USER", 3)
    for seq, kind in enumerate(["report", "perf", "perf"]):
        lines = [{"ts": "t", "text": f"{seq}-{i}"} for i in range(2)]
        assert post(diag, diag.listed, body(seq, kind=kind, lines=lines)).is_success
    texts = [r.text for r in sorted(rows(db_engine), key=lambda r: r.id)]
    assert texts == ["1-1", "2-0", "2-1"]


def test_kind_migration_up_down(db_engine, database_url, library_users):
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
    command.downgrade(config, "0016_diagnostics")
    insert_report = text(
        "INSERT INTO diagnostics (user_id, device_id, kind, app_version, build,"
        " batch_seq, line_no, ts, text) SELECT id, 'd', 'report', '1', '1', 1, 0,"
        " 't', 'x' FROM users LIMIT 1"
    )
    with db_engine.begin() as c:
        c.execute(text("DELETE FROM diagnostics"))
        with pytest.raises(Exception, match="ck_diagnostics_kind"):
            c.execute(insert_report)
    command.upgrade(config, "head")
