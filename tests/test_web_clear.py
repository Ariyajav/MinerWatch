"""The dashboard's Clear buttons: the one control that writes to the events table."""

import json
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from minerwatch.models import Miner, Range, Schedule, SleepBackend, SleepConfig, State, Window
from minerwatch.sleeper import SleepController
from minerwatch.store import init_db
from minerwatch.watchdog import Watchdog
from minerwatch.web import make_server

ALWAYS = Schedule(timezone=timezone.utc,
                  windows=[Window(days=frozenset(range(7)), ranges=[Range(start=0, end=1440)])])


def miner(mid):
    return Miner(id=mid, host="10.0.0.1", port=4028, group="hall-a", schedule=ALWAYS,
                 sleep=SleepConfig(enabled=True, backend=SleepBackend.CGMINER))


MINERS = {m: miner(m) for m in ("m1", "m2", "m3")}


def add(conn, mid, action, state="stopped", minutes_ago=0):
    ts = (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()
    conn.execute("INSERT INTO events (ts, miner, state, action, reason) VALUES (?, ?, ?, ?, ?)",
                 (ts, mid, state, action, None))
    conn.commit()


def actions(conn, mid):
    return [r[0] for r in conn.execute(
        "SELECT action FROM events WHERE miner = ? ORDER BY id", (mid,)).fetchall()]


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "events.db")
    conn = init_db(path)
    yield path, conn
    conn.close()


def serve(path, **kw):
    srv = make_server("127.0.0.1", 0, path, MINERS, 15, **kw)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


@pytest.fixture
def server(db):
    path, conn = db
    srv, base = serve(path)
    yield base, conn
    srv.shutdown()
    srv.server_close()


def post(base, body, headers=None, host=None):
    h = {"Content-Type": "application/json", "X-MinerWatch": "1"}
    if headers is not None:
        h = headers
    if host:
        h = {**h, "Host": host}
    req = urllib.request.Request(base + "/api/clear-attention", data=json.dumps(body).encode(),
                                 headers=h, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


class TestClearEndpoint:
    def test_clears_a_watchdog_latch(self, server):
        base, conn = server
        add(conn, "m1", "needs_attention", minutes_ago=5)
        code, body = post(base, {"miners": ["m1"]})
        assert code == 200 and body["cleared"] == {"m1": ["watchdog"]}
        assert actions(conn, "m1")[-1] == "attention_cleared"

    def test_clears_both_families_and_shows_cleared_in_status(self, server):
        base, conn = server
        add(conn, "m2", "needs_attention", minutes_ago=5)
        add(conn, "m2", "sleep_needs_attention", minutes_ago=4)
        code, body = post(base, {"miners": ["m2"]})
        assert body["cleared"] == {"m2": ["watchdog", "sleep"]}
        with urllib.request.urlopen(base + "/api/status", timeout=5) as r:
            status = json.loads(r.read())
        assert [m["latches"] for m in status["miners"] if m["id"] == "m2"] == [[]]

    def test_all_clears_only_latched_miners(self, server):
        base, conn = server
        add(conn, "m1", "needs_attention", minutes_ago=5)
        add(conn, "m3", "needs_attention", minutes_ago=5)
        add(conn, "m2", "none", state="mining")
        code, body = post(base, {"miners": "all"})
        assert code == 200 and set(body["cleared"]) == {"m1", "m3"}
        assert "attention_cleared" not in actions(conn, "m2"), \
            "a healthy miner must not get its restart budget handed back"

    def test_an_already_cleared_miner_writes_nothing(self, server):
        base, conn = server
        add(conn, "m1", "needs_attention", minutes_ago=5)
        add(conn, "m1", "attention_cleared", state="unknown", minutes_ago=1)
        before = len(actions(conn, "m1"))
        code, body = post(base, {"miners": ["m1"]})
        assert code == 200 and body["cleared"] == {}
        assert len(actions(conn, "m1")) == before

    def test_unknown_miner_and_bad_body(self, server):
        base, _ = server
        assert post(base, {"miners": ["nope"]})[0] == 404
        assert post(base, {"miners": "m1"})[0] == 400
        assert post(base, {})[0] == 400

    def test_needs_the_custom_header(self, server):
        base, conn = server
        add(conn, "m1", "needs_attention")
        code, body = post(base, {"miners": ["m1"]}, headers={"Content-Type": "application/json"})
        assert code == 403 and "X-MinerWatch" in body["error"]
        assert actions(conn, "m1")[-1] == "needs_attention"

    def test_refuses_a_non_loopback_host_header(self, server):
        """A DNS-rebinding page reaches 127.0.0.1 under a foreign name."""
        base, conn = server
        add(conn, "m1", "needs_attention")
        code, _ = post(base, {"miners": ["m1"]}, host="evil.example:8787")
        assert code == 403
        assert actions(conn, "m1")[-1] == "needs_attention"

    def test_status_says_whether_the_page_may_clear(self, server):
        base, _ = server
        with urllib.request.urlopen(base + "/api/status", timeout=5) as r:
            assert json.loads(r.read())["can_clear"] is True

    def test_the_page_has_the_buttons(self, server):
        base, _ = server
        with urllib.request.urlopen(base + "/", timeout=5) as r:
            page = r.read().decode()
        assert "data-clear" in page and "api/clear-attention" in page and "Clear all" in page


class TestReachesTheSupervisor:
    async def test_dashboard_clear_releases_the_running_controllers(self, db):
        """The path the operator takes: press Clear, nothing else."""
        path, conn = db
        m = MINERS["m1"]
        wd = Watchdog(conn, fail_after=0, dry_run=False, cooldown=0, max_restarts=3,
                      miners=MINERS)
        wd.send_restart = AsyncMock(return_value=(True, "restart sent"))
        now = datetime.now(timezone.utc)
        for minutes in (10, 9, 8, 7):          # three restarts, then the latch
            await wd.consider(m, State.STOPPED, True, now - timedelta(minutes=minutes), "")
        assert m.id in wd._needs_attention
        sleeper = SleepController(conn, MINERS)

        srv, base = serve(path)
        try:
            code, body = post(base, {"miners": ["m1"]})
        finally:
            srv.shutdown()
            srv.server_close()
        assert code == 200 and body["cleared"] == {"m1": ["watchdog"]}

        assert wd.pick_up_clears() == ["m1"]
        sleeper.pick_up_clears()
        assert m.id not in wd._needs_attention
        wd.send_restart.reset_mock()
        await wd.consider(m, State.STOPPED, True, now, "")
        wd.send_restart.assert_awaited_once()
