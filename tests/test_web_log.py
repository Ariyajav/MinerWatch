"""The dashboard's Log panel: /api/events (database) and /api/log (log file)."""

import json
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

import pytest

from minerwatch import cli
from minerwatch.models import Miner, Range, Schedule, SleepBackend, SleepConfig, Window
from minerwatch.store import init_db
from minerwatch.web import PAGE, events, make_server, tail_log

ALWAYS = Schedule(timezone=timezone.utc,
                  windows=[Window(days=frozenset(range(7)), ranges=[Range(start=0, end=1440)])])
MINERS = {m: Miner(id=m, host="10.0.0.1", port=4028, group="g", schedule=ALWAYS,
                   sleep=SleepConfig(enabled=False, backend=SleepBackend.CGMINER))
          for m in ("m1", "m2")}


def add(conn, mid, action, state="mining", minutes_ago=0, reason=None, ghs=None):
    ts = (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()
    conn.execute("INSERT INTO events (ts, miner, state, action, reason, ghs) VALUES (?, ?, ?, ?, ?, ?)",
                 (ts, mid, state, action, reason, ghs))
    conn.commit()


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "events.db")
    conn = init_db(path)
    add(conn, "m1", "none", ghs=140000.0, minutes_ago=50)
    add(conn, "m1", "waiting_to_restart", "stopped", 40, "failing for 0s")
    add(conn, "m1", "restart", "stopped", 10, "escalated to reboot")
    add(conn, "m1", "latched", "stopped", 5, "restart budget spent")
    add(conn, "m2", "none", ghs=139000.0, minutes_ago=3)
    add(conn, "m2", "restart", "stopped", 60 * 30, "too old for 24h")
    yield path, conn
    conn.close()


class TestEventsQuery:
    def test_decisions_only_newest_first(self, db):
        path, conn = db
        r = events(conn, "m1", 24)
        assert [e["action"] for e in r["rows"]] == ["latched", "restart", "waiting_to_restart"]
        assert r["rows"][0]["reason"] == "restart budget spent"
        assert not r["truncated"]

    def test_polls_included_on_request(self, db):
        path, conn = db
        r = events(conn, "m1", 24, include_polls=True)
        assert r["rows"][-1]["action"] == "none"
        assert r["rows"][-1]["ghs"] == 140000.0

    def test_all_miners_and_period(self, db):
        path, conn = db
        r = events(conn, None, 24, include_polls=True)
        assert {e["miner"] for e in r["rows"]} == {"m1", "m2"}
        assert "too old for 24h" not in [e["reason"] for e in r["rows"]]

    def test_text_filter_is_case_insensitive_and_literal(self, db):
        path, conn = db
        assert [e["action"] for e in events(conn, None, 24, text="REBOOT")["rows"]] == ["restart"]
        assert events(conn, None, 24, text="%")["rows"] == []

    def test_limit_marks_truncation(self, db):
        path, conn = db
        r = events(conn, "m1", 24, limit=2)
        assert len(r["rows"]) == 2 and r["truncated"]


class TestTailLog:
    def test_missing_file_says_where_it_looked(self, tmp_path):
        r = tail_log(str(tmp_path / "nope.log"), 100)
        assert not r["available"] and "nope.log" in r["reason"]

    def test_none_configured(self):
        assert not tail_log(None, 100)["available"]

    def test_last_lines_and_filter(self, tmp_path):
        f = tmp_path / "minerwatch.log"
        f.write_text("".join(f"line {i} {'sxp-01' if i % 2 else 'sxp-04'}\n" for i in range(100)),
                     encoding="utf-8")
        r = tail_log(str(f), 5)
        assert r["lines"] == [f"line {i} {'sxp-01' if i % 2 else 'sxp-04'}" for i in range(95, 100)]
        assert r["more"]
        r = tail_log(str(f), 1000, "SXP-01")
        assert len(r["lines"]) == 50 and all("sxp-01" in ln for ln in r["lines"])

    def test_reads_previous_rotation_when_short(self, tmp_path):
        f = tmp_path / "minerwatch.log"
        (tmp_path / "minerwatch.log.1").write_text("old a\nold b\n", encoding="utf-8")
        f.write_text("new c\n", encoding="utf-8")
        assert tail_log(str(f), 10)["lines"] == ["old a", "old b", "new c"]

    def test_bad_bytes_do_not_break_it(self, tmp_path):
        f = tmp_path / "minerwatch.log"
        f.write_bytes(b"ok\n\xff\xfe broken\n")
        assert tail_log(str(f), 10)["lines"][0] == "ok"

    def test_huge_file_reads_only_the_tail(self, tmp_path, monkeypatch):
        import minerwatch.web as web
        monkeypatch.setattr(web, "MAX_LOG_TAIL_BYTES", 100)
        f = tmp_path / "minerwatch.log"
        f.write_text("".join(f"row {i:04d}\n" for i in range(1000)), encoding="utf-8")
        r = tail_log(str(f), 1000)
        assert r["lines"][-1] == "row 0999" and len(r["lines"]) < 15 and r["more"]
        assert all(ln.startswith("row ") and len(ln) == 8 for ln in r["lines"])


def get(base, path, headers=None):
    req = urllib.request.Request(base + path, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


@pytest.fixture
def server(db, tmp_path):
    path, _ = db
    log = tmp_path / "logs" / "minerwatch.log"
    log.parent.mkdir()
    log.write_text("12:06:18 WARNING sxp-01: latched\n12:06:20 INFO poll ok\n", encoding="utf-8")
    srv = make_server("127.0.0.1", 0, path, MINERS, 15, log_path=str(log))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


class TestEndpoints:
    def test_page_has_the_log_panel(self):
        # The path a user takes: the header button, both tabs and the per-miner link.
        for needle in ('id="logBtn"', 'id="ltabEvents"', 'id="ltabFile"', 'id="dlog"',
                       "api/events?", "api/log?"):
            assert needle in PAGE

    def test_events_json(self, server):
        code, _, body = get(server, "/api/events?miner=m1&hours=24")
        assert code == 200
        assert [e["action"] for e in json.loads(body)["rows"]][0] == "latched"

    def test_events_unknown_miner(self, server):
        assert get(server, "/api/events?miner=zz")[0] == 404

    def test_events_bad_hours(self, server):
        assert get(server, "/api/events?hours=abc")[0] == 400

    def test_events_csv(self, server):
        code, headers, body = get(server, "/api/events?miner=all&polls=1&format=csv")
        assert code == 200
        assert headers["Content-Type"].startswith("text/csv")
        assert "attachment" in headers["Content-Disposition"]
        text = body.decode()
        assert text.splitlines()[0] == "ts_utc,miner,state,action,ghs,reason"
        assert "restart budget spent" in text and "140000.0" in text

    def test_log_file_local(self, server):
        code, _, body = get(server, "/api/log?lines=50", {"X-MinerWatch": "1"})
        d = json.loads(body)
        assert code == 200 and d["available"]
        assert d["lines"] == ["12:06:18 WARNING sxp-01: latched", "12:06:20 INFO poll ok"]

    def test_log_file_filter(self, server):
        d = json.loads(get(server, "/api/log?q=warning", {"X-MinerWatch": "1"})[2])
        assert d["lines"] == ["12:06:18 WARNING sxp-01: latched"]

    def test_log_file_needs_header(self, server):
        assert get(server, "/api/log")[0] == 403

    def test_log_file_refused_for_foreign_host(self, server):
        code, _, _ = get(server, "/api/log", {"X-MinerWatch": "1", "Host": "evil.example"})
        assert code == 403

    def test_log_bad_lines(self, server):
        assert get(server, "/api/log?lines=x", {"X-MinerWatch": "1"})[0] == 400


def test_cli_default_log_path_is_beside_the_config(tmp_path, monkeypatch):
    seen = {}

    def fake_serve(*args, **kw):
        seen.update(kw)
        return 0

    monkeypatch.setattr("minerwatch.web.serve", fake_serve)
    cfg = tmp_path / "miners.yaml"
    args = cli.build_parser().parse_args(["-c", str(cfg), "web"])
    cli.cmd_web(args, (15, str(tmp_path / "e.db"), None, MINERS), None)
    assert seen["log_path"] == str((tmp_path / "logs" / "minerwatch.log").resolve())
