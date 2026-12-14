"""Web dashboard: the `status` and `history` views in a browser, plus alerts.

Nothing here can send a command to a miner. Every read opens its own SQLite
connection in read-only mode (``mode=ro``), so a bug in a view can at worst
show the wrong thing. There is one write to the events table: the **Clear**
buttons on a latched miner. They record the same ``attention_cleared`` /
``sleep_attention_cleared`` rows that ``clear-attention`` does, through a
short-lived read-write connection, and the running supervisor picks those up
on its next poll (``Watchdog.pick_up_clears``). Only miners that are latched
right now are cleared, so the button cannot hand a healthy miner a fresh
restart budget.

The page can write three files: the email alert settings (see
:mod:`minerwatch.alerts`), ``miners.yaml`` itself (see
:mod:`minerwatch.config_editor`) and the hand-started power maintenance
windows (see :mod:`minerwatch.maintenance`). The last is the one control that
does reach the running supervisor, because it re-reads that file whenever it
changes rather than once at startup. All are accepted only from this PC unless
``--allow-remote-settings`` is given, and only with a custom header that a
cross-site form cannot send, so another web page open in the same browser
cannot quietly redirect the alerts or rewrite the fleet. The config is also
*read* only under those rules, because it holds the miners' web passwords.

The standard library is enough for a page that one operator refreshes every
few seconds, and it keeps the Windows install to the one ``pip install`` that
already works there.
"""

from __future__ import annotations

import functools
import json
import logging
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from minerwatch import alerts as alerts_mod
from minerwatch import config_editor
from minerwatch import maintenance as maint
from minerwatch.config import ConfigError
from minerwatch.compat import ALLOW_REUSE_ADDRESS
from minerwatch.models import Miner, State
from minerwatch.schedule import is_working_time
from minerwatch.sleeper import CLEARED_ACTION as SLEEP_CLEARED_ACTION
from minerwatch.sleeper import SLEEP_ACTIONS, UNCERTAIN_ACTIONS, WAKE_ACTIONS

logger = logging.getLogger("minerwatch")

#: Poller actions: the only rows that record an *observation* of the miner.
#: Mirrors ``cli.POLL_ACTIONS``; duplicated rather than imported so the CLI
#: can import this module lazily without a cycle.
POLL_ACTIONS = ("none", "alert", "expected_off", "maintenance")

#: Most hashrate points sent for one chart. A day of 15s polls is ~5800 rows;
#: a sparkline a few hundred pixels wide cannot show more than this anyway.
MAX_CHART_POINTS = 360


def open_readonly(db_path: str) -> sqlite3.Connection:
    """Open the events database so that writing is impossible, not just avoided.

    ``Path.as_uri()`` produces ``file:///D:/...`` on Windows, which SQLite's
    URI parser accepts; a hand-built ``file:D:\\...`` string does not survive
    the backslashes.
    """
    if db_path.startswith(":"):
        raise ValueError("the dashboard needs a database file, not an in-memory one")
    uri = Path(db_path).expanduser().resolve().as_uri() + "?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=30.0, check_same_thread=False)


class FleetState:
    """What the dashboard needs from the events table, kept up to date incrementally.

    The events table has no index on ``action``, so every "latest row with
    action X" question is a scan of that miner's whole history. ``status``
    asks a few dozen of them and takes ~10s on six weeks of a 12-miner fleet;
    the first version of this page asked them on every refresh, from every
    open tab and the alert monitor at once, and on the real host never
    answered at all.

    Instead: one pass over the rare non-poll rows at startup, then on each
    refresh only the rows added since (``id`` is the table's integer primary
    key, so ``id > ?`` is a range read however large the table grows). The
    supervisor's database is never written - adding the missing index would be
    the obvious fix, but this process opens the file read-only on purpose.
    """

    def __init__(self, miners: dict[str, Miner], maintenance_path: str | None = None):
        self.miners = miners
        self.maintenance_path = maintenance_path
        self.manual_maintenance = maint.ManualWindows(maintenance_path)
        self._lock = threading.RLock()
        self.last_id: int | None = None
        self.poll: dict[str, tuple] = {}        # newest poll row
        self.latest: dict[str, tuple] = {}      # newest row of any kind
        self.decision: dict[str, tuple] = {}    # newest non-poll row
        self.power: dict[str, str] = {}         # asleep / unsure / awake
        self.watchdog_latch: dict[str, str | None] = {}  # ts latched, or None
        self.sleep_latch: dict[str, str | None] = {}

    # Row layout everywhere below: (id, ts, miner, state, action, reason, ghs)
    _COLUMNS = "id, ts, miner, state, action, reason, ghs"

    def replace_miners(self, miners: dict[str, Miner]) -> None:
        """Switch to a new miner list (after the config editor saved one).

        The dict is shared with the request handlers and the alert monitor,
        so it is changed in place, and the next refresh re-reads the history
        so a newly added miner shows its past polls.
        """
        with self._lock:
            self.miners.clear()
            self.miners.update(miners)
            self.last_id = None

    def refresh(self, conn) -> None:
        with self._lock:
            top = conn.execute("SELECT MAX(id) FROM events").fetchone()[0] or 0
            if self.last_id is None or top < self.last_id:
                self._load(conn, top)  # first call, or the file was replaced
            elif top > self.last_id:
                rows = conn.execute(
                    f"SELECT {self._COLUMNS} FROM events WHERE id > ? AND id <= ? ORDER BY id",
                    (self.last_id, top),
                ).fetchall()
                for row in rows:
                    self._apply(row)
            self.last_id = top

    def _load(self, conn, top: int) -> None:
        for name in ("poll", "latest", "decision", "power", "watchdog_latch", "sleep_latch"):
            getattr(self, name).clear()
        placeholders = ",".join("?" for _ in POLL_ACTIONS)
        # The one full scan: every decision ever made, oldest first. These are a
        # tiny fraction of the table (polls are the other 99%).
        for row in conn.execute(
            f"SELECT {self._COLUMNS} FROM events WHERE id <= ? AND "
            f"(action IS NULL OR action NOT IN ({placeholders})) ORDER BY id",
            (top, *POLL_ACTIONS),
        ):
            self._apply(row)
        # The newest poll is near the end of each miner's history, so these
        # walk the (miner, ts) index backwards and stop almost at once.
        for miner_id in self.miners:
            row = conn.execute(
                f"SELECT {self._COLUMNS} FROM events WHERE miner = ? AND id <= ? "
                f"AND action IN ({placeholders}) ORDER BY ts DESC, id DESC LIMIT 1",
                (miner_id, top, *POLL_ACTIONS),
            ).fetchone()
            if row is not None:
                self._apply(row)

    def _apply(self, row: tuple) -> None:
        _, ts, miner, state, action, _, _ = row
        if miner not in self.latest or ts >= self.latest[miner][1]:
            self.latest[miner] = row
        if action in POLL_ACTIONS:
            if miner not in self.poll or ts >= self.poll[miner][1]:
                self.poll[miner] = row
            return
        if action is None:
            return
        self.decision[miner] = row
        # Same rules the controllers hydrate by: the most recent of each family wins.
        if action in SLEEP_ACTIONS:
            self.power[miner] = "asleep"
        elif action in UNCERTAIN_ACTIONS:
            self.power[miner] = "unsure"
        elif action in WAKE_ACTIONS:
            self.power[miner] = "awake"
        if action == "needs_attention":
            self.watchdog_latch[miner] = ts
        elif action == "attention_cleared":
            self.watchdog_latch[miner] = None
        if action == "sleep_needs_attention":
            self.sleep_latch[miner] = ts
        elif action in ("sleep_attention_cleared",):
            self.sleep_latch[miner] = None


def snapshot(conn, miners: dict[str, Miner], poll_interval: int,
             now: datetime | None = None, fleet: FleetState | None = None) -> dict:
    """Everything the dashboard's main table shows, as plain JSON-able data.

    Follows ``cmd_status``: the state and hashrate come from the newest *poll*
    row, and the latches and power mode from the same "most recent of each
    family" rules the controllers hydrate from.
    """
    from minerwatch.cli import ACTION_MEANING, _diagnose

    now = now or datetime.now(timezone.utc)
    if fleet is None:
        fleet = FleetState(miners)
    with fleet._lock:  # the alert monitor refreshes the same state from its own thread
        fleet.refresh(conn)
        return _build_snapshot(fleet, miners, poll_interval, now)


def _build_snapshot(fleet: FleetState, miners: dict[str, Miner], poll_interval: int,
                    now: datetime) -> dict:
    from minerwatch.cli import ACTION_MEANING, _diagnose

    rows = []
    newest_poll: datetime | None = None
    manual = fleet.manual_maintenance.get()
    for miner in miners.values():
        in_maintenance = maint.active_for(miner, now, manual)
        poll = fleet.poll.get(miner.id)
        last = poll or fleet.latest.get(miner.id)
        decision = fleet.decision.get(miner.id)
        power = "manual" if not miner.sleep.enabled else fleet.power.get(miner.id, "awake")
        latches, since = [], []
        if fleet.watchdog_latch.get(miner.id):
            latches.append("watchdog")
            since.append(fleet.watchdog_latch[miner.id])
        if fleet.sleep_latch.get(miner.id):
            latches.append("sleep")
            since.append(fleet.sleep_latch[miner.id])

        seen = _parse(last[1]) if last else None
        if poll is not None:
            polled = _parse(poll[1])
            if polled and (newest_poll is None or polled > newest_poll):
                newest_poll = polled

        reason = poll[5] if poll is not None and poll[3] != State.MINING.value else None
        rows.append({
            "id": miner.id,
            "group": miner.group,
            "host": miner.host,
            "state": last[3] if last else "unknown",
            "ghs": poll[6] if poll is not None else None,
            "window": "open" if is_working_time(miner, now) else "closed",
            "power": power,
            "latches": latches,
            "latched_since": max(since) if since else None,
            "last_seen": seen.isoformat() if seen else None,
            "reason": reason,
            "diagnosis": _diagnose(reason) if reason else None,
            "maintenance": in_maintenance and {
                "name": in_maintenance.name, "id": in_maintenance.id,
                "source": in_maintenance.source,
                "end": in_maintenance.end.isoformat() if in_maintenance.end else None,
            },
            "last_decision": decision and {
                "ts": decision[1], "action": decision[4],
                "meaning": decision[5] or ACTION_MEANING.get(decision[4], ""),
            },
        })

    # A latch is silent by design, and so is a supervisor that has stopped
    # polling: `status` happily prints the last rows it has. Both have cost
    # this fleet days of unnoticed downtime, so the page says so at the top
    # rather than leaving it to someone reading timestamps.
    stale_after = max(3 * poll_interval, 60)
    poll_age = (now - newest_poll).total_seconds() if newest_poll else None
    return {
        "now": now.isoformat(),
        "poll_interval": poll_interval,
        "newest_poll": newest_poll.isoformat() if newest_poll else None,
        "stale": poll_age is None or poll_age > stale_after,
        "poll_age_seconds": poll_age,
        "miners": rows,
        "maintenance": [w.to_public(now) for w in maint.all_windows(miners, manual)
                        if w.recurring or w.end is None or now - w.end < maint.KEEP_ENDED],
        "maintenance_error": fleet.manual_maintenance.error,
        "maintenance_editable": fleet.maintenance_path is not None,
        "fleet_maintenance": bool(rows) and all(r["maintenance"] for r in rows),
        "groups": sorted({m.group for m in miners.values() if m.group}),
    }


def history(conn, miner_id: str, hours: float, now: datetime | None = None) -> dict:
    """Hashrate series and the controllers' decisions for one miner."""
    from minerwatch.cli import ACTION_MEANING

    now = now or datetime.now(timezone.utc)
    since = (now - timedelta(hours=hours)).isoformat()
    placeholders = ",".join("?" for _ in POLL_ACTIONS)
    polls = conn.execute(
        f"SELECT ts, state, ghs FROM events WHERE miner = ? AND ts >= ? "
        f"AND action IN ({placeholders}) ORDER BY ts, id",
        (miner_id, since, *POLL_ACTIONS),
    ).fetchall()
    step = max(1, -(-len(polls) // MAX_CHART_POINTS))
    # Keep the minimum of each bucket, not every n-th row: a short drop to
    # zero is the thing the chart exists to show, and sampling would skip it.
    points = []
    for i in range(0, len(polls), step):
        bucket = polls[i:i + step]
        low = min(bucket, key=lambda r: r[2] if r[2] is not None else -1)
        points.append({"ts": bucket[0][0], "state": low[1], "ghs": low[2]})

    decisions = conn.execute(
        f"SELECT ts, state, action, reason FROM events WHERE miner = ? AND ts >= ? "
        f"AND action IS NOT NULL AND action NOT IN ({placeholders}) "
        f"ORDER BY ts DESC, id DESC LIMIT 200",
        (miner_id, since, *POLL_ACTIONS),
    ).fetchall()
    return {
        "miner": miner_id,
        "hours": hours,
        "points": points,
        "decisions": [
            {"ts": ts, "state": state, "action": action,
             "why": reason or ACTION_MEANING.get(action, "")}
            for ts, state, action, reason in decisions
        ],
    }


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        parsed = datetime.fromisoformat(ts)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Detailed log
# ---------------------------------------------------------------------------

#: Most rows the event log view returns in one go. A day of 15s polls for the
#: whole fleet is ~70 000 rows, far more than a page can usefully show; the
#: filter and the period narrow it down, and CSV gets the larger cap.
MAX_EVENT_ROWS = 2000
MAX_EVENT_ROWS_CSV = 50000

#: How much of the end of the supervisor's log file is read at most. The file
#: rotates at 5 MB, so this is close to all of it, and it bounds the work a
#: request can cause however the file grows.
MAX_LOG_TAIL_BYTES = 4 * 1024 * 1024
MAX_LOG_LINES = 5000


def events(conn, miner_id: str | None, hours: float, include_polls: bool = False,
           text: str = "", limit: int = MAX_EVENT_ROWS,
           now: datetime | None = None) -> dict:
    """Every recorded row for one miner (or all), newest first.

    The detailed counterpart of :func:`history`: it keeps the routine poll
    readings when *include_polls* is set, shows the hashrate of every row and
    can filter on a piece of text in the miner, state, action or reason.
    """
    from minerwatch.cli import ACTION_MEANING

    now = now or datetime.now(timezone.utc)
    since = (now - timedelta(hours=hours)).isoformat()
    sql = "SELECT id, ts, miner, state, action, reason, ghs FROM events WHERE ts >= ?"
    args: list = [since]
    if miner_id:
        sql += " AND miner = ?"
        args.append(miner_id)
    if not include_polls:
        placeholders = ",".join("?" for _ in POLL_ACTIONS)
        sql += f" AND action IS NOT NULL AND action NOT IN ({placeholders})"
        args.extend(POLL_ACTIONS)
    if text:
        # instr() rather than LIKE: no wildcard characters to escape.
        needle = text.lower()
        sql += (" AND (instr(lower(miner), ?) OR instr(lower(state), ?)"
                " OR instr(lower(coalesce(action, '')), ?)"
                " OR instr(lower(coalesce(reason, '')), ?))")
        args.extend([needle] * 4)
    sql += " ORDER BY ts DESC, id DESC LIMIT ?"
    args.append(limit + 1)
    rows = conn.execute(sql, args).fetchall()
    truncated = len(rows) > limit
    return {
        "miner": miner_id or "all",
        "hours": hours,
        "polls": include_polls,
        "truncated": truncated,
        "limit": limit,
        "rows": [
            {"id": rid, "ts": ts, "miner": miner, "state": state, "action": action,
             "ghs": ghs, "reason": reason or "",
             "meaning": ACTION_MEANING.get(action, "") if action else ""}
            for rid, ts, miner, state, action, reason, ghs in rows[:limit]
        ],
    }


def events_csv(result: dict) -> str:
    import csv
    import io

    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["ts_utc", "miner", "state", "action", "ghs", "reason"])
    for r in result["rows"]:
        writer.writerow([r["ts"], r["miner"], r["state"], r["action"] or "",
                         "" if r["ghs"] is None else r["ghs"], r["reason"] or r["meaning"]])
    return out.getvalue()


def tail_log(path: str | None, lines: int, text: str = "") -> dict:
    """The last *lines* lines of the supervisor's log file, optionally filtered.

    Reads at most :data:`MAX_LOG_TAIL_BYTES` from the end, so a huge file
    cannot stall the dashboard. When the current file holds fewer matching
    lines than asked for, the previous rotation (``.1``) is read too, so a
    filter right after a rotation still finds the lines before it.
    """
    if not path:
        return {"available": False, "reason": "no log file is configured for the dashboard"}
    files = [Path(path), Path(f"{path}.1")]
    if not files[0].is_file():
        return {"available": False, "path": str(files[0]),
                "reason": f"{files[0]} does not exist. The scheduled task writes it; "
                          "start the dashboard with --supervisor-log PATH if it is elsewhere."}
    needle = text.lower()
    found: list[str] = []
    budget = MAX_LOG_TAIL_BYTES
    read_from: list[str] = []
    truncated = False
    for f in files:
        if len(found) >= lines or budget <= 0 or not f.is_file():
            break
        size = f.stat().st_size
        with f.open("rb") as fh:
            start = max(0, size - budget)
            fh.seek(start)
            data = fh.read(budget)
        budget -= len(data)
        chunk = data.decode("utf-8", errors="replace").splitlines()
        if start > 0:
            chunk = chunk[1:]  # the first line was cut by the seek
            truncated = True
        if needle:
            chunk = [ln for ln in chunk if needle in ln.lower()]
        found = chunk + found
        read_from.append(str(f))
    return {
        "available": True,
        "path": str(files[0]),
        "files": read_from,
        "lines": found[-lines:],
        "more": len(found) > lines or truncated,
        "note": "Times in this file are the host's local time.",
    }


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

#: Largest settings body accepted. The form is a few hundred bytes.
MAX_BODY_BYTES = 64 * 1024

LOOPBACK = ("127.0.0.1", "::1", "::ffff:127.0.0.1")
#: Host headers a page served from this PC sends. Anything else, from a
#: loopback client, is a DNS-rebinding page and is refused the settings.
LOOPBACK_NAMES = ("localhost", "127.0.0.1", "[::1]")


def clear_latches(db_path: str, fleet: "FleetState", miner_ids: "list[str]",
                  who: str) -> dict[str, list[str]]:
    """Release the latches of *miner_ids*, as ``clear-attention`` does.

    Only a latch that is set right now is cleared, and only that family: a
    watchdog clear also trims the restart budget, which a miner that is not
    latched has no business getting back. Returns ``{miner: [families]}`` for
    what was cleared.
    """
    from minerwatch.store import record_event
    from minerwatch.models import Event

    with _closing(open_readonly(db_path)) as ro, fleet._lock:
        fleet.refresh(ro)
        todo = {
            m: [f for f, latch in (("watchdog", fleet.watchdog_latch),
                                   ("sleep", fleet.sleep_latch)) if latch.get(m)]
            for m in miner_ids
        }
    todo = {m: fams for m, fams in todo.items() if fams}
    if not todo:
        return {}
    conn = sqlite3.connect(db_path, timeout=30.0)
    try:
        now = datetime.now(timezone.utc).isoformat()
        for miner_id, families in todo.items():
            if "watchdog" in families:
                record_event(conn, Event(ts=now, miner=miner_id, state="unknown",
                                         action="attention_cleared",
                                         reason=f"cleared from the {who}"))
            if "sleep" in families:
                record_event(conn, Event(ts=now, miner=miner_id, state="unknown",
                                         action=SLEEP_CLEARED_ACTION,
                                         reason=f"manual clear from the {who}"))
        conn.commit()
    finally:
        conn.close()
    return todo


def make_server(host: str, port: int, db_path: str, miners: dict[str, Miner],
                poll_interval: int, alerts_path: str | None = None,
                monitor: "alerts_mod.AlertMonitor | None" = None,
                allow_remote_settings: bool = False,
                fleet: FleetState | None = None,
                config_path: str | None = None,
                log_path: str | None = None) -> ThreadingHTTPServer:
    fleet = fleet or FleetState(miners)

    class Handler(BaseHTTPRequestHandler):
        server_version = "MinerWatch"

        def do_GET(self):  # noqa: N802 - http.server's naming
            url = urlparse(self.path)
            query = parse_qs(url.query)
            try:
                if url.path == "/":
                    return self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
                if url.path == "/favicon.ico":
                    return self._send(204, b"", "image/x-icon")
                if url.path == "/api/status":
                    with _closing(open_readonly(db_path)) as conn:
                        snap = snapshot(conn, miners, poll_interval, fleet=fleet)
                    snap["can_clear"] = self._refuse_remote() is None
                    return self._json(200, snap)
                if url.path == "/api/history":
                    miner_id = (query.get("miner") or [""])[0]
                    if miner_id not in miners:
                        return self._json(404, {"error": f"unknown miner {miner_id!r}"})
                    try:
                        hours = min(max(float((query.get("hours") or ["24"])[0]), 0.25), 24 * 14)
                    except ValueError:
                        return self._json(400, {"error": "hours must be a number"})
                    with _closing(open_readonly(db_path)) as conn:
                        return self._json(200, history(conn, miner_id, hours))
                if url.path == "/api/events":
                    return self._events_get(query)
                if url.path == "/api/log":
                    return self._log_get(query)
                if url.path == "/api/alerts":
                    if alerts_path is None:
                        return self._json(200, {"available": False})
                    try:
                        settings = alerts_mod.load_settings(alerts_path)
                    except (ValueError, TypeError) as exc:
                        return self._json(500, {"error": f"{alerts_path} is not valid: {exc}"})
                    return self._json(200, {
                        "available": True,
                        "path": alerts_path,
                        "settings": settings.public(),
                        "status": monitor.status if monitor else None,
                        "can_edit": allow_remote_settings or self._is_local(),
                    })
                if url.path.startswith("/api/config"):
                    return self._config_get(url.path, query)
                return self._json(404, {"error": "not found"})
            except sqlite3.OperationalError as exc:
                # Usually "unable to open database file": the supervisor has not
                # created it yet, or the dashboard was pointed at the wrong config.
                return self._json(503, {"error": f"cannot read {db_path}: {exc}"})
            except (BrokenPipeError, ConnectionResetError):
                return None  # the browser went away mid-reply; nothing to tell it
            except Exception as exc:
                # Without this the server drops the connection and the page can
                # only say "Failed to fetch". Send the actual error to the page
                # and the full traceback to the console.
                logger.exception("web: %s failed", url.path)
                return self._json(500, {"error": f"{type(exc).__name__}: {exc} "
                                                 f"(full details in the console window)"})

        def do_POST(self):  # noqa: N802
            url = urlparse(self.path)
            if url.path in ("/api/maintenance/start", "/api/maintenance/stop"):
                try:
                    return self._maintenance_post(url.path)
                except (BrokenPipeError, ConnectionResetError):
                    return None
                except Exception as exc:
                    logger.exception("web: %s failed", url.path)
                    return self._json(500, {"error": f"{type(exc).__name__}: {exc} "
                                                     f"(full details in the console window)"})
            if url.path == "/api/clear-attention":
                try:
                    return self._clear_post()
                except (BrokenPipeError, ConnectionResetError):
                    return None
                except Exception as exc:
                    logger.exception("web: %s failed", url.path)
                    return self._json(500, {"error": f"{type(exc).__name__}: {exc} "
                                                     f"(full details in the console window)"})
            if url.path in ("/api/config/check", "/api/config/save"):
                try:
                    return self._config_post(url.path)
                except (BrokenPipeError, ConnectionResetError):
                    return None
                except Exception as exc:
                    logger.exception("web: %s failed", url.path)
                    return self._json(500, {"error": f"{type(exc).__name__}: {exc} "
                                                     f"(full details in the console window)"})
            if alerts_path is None or url.path not in ("/api/alerts", "/api/alerts/test"):
                return self._json(405, {"error": "the dashboard is read-only"})
            refusal = self._refuse_write()
            if refusal:
                return self._json(403, {"error": refusal})
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if length > MAX_BODY_BYTES:
                    return self._json(413, {"error": "request too large"})
                update = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(update, dict):
                    raise ValueError("expected a JSON object")
                current = alerts_mod.load_settings(alerts_path)
                candidate = alerts_mod.merge_update(current, update)
            except (ValueError, TypeError, KeyError) as exc:
                return self._json(400, {"error": f"bad settings: {exc}"})

            if url.path == "/api/alerts/test":
                # Test exactly what is in the form, saved or not, so a typo is
                # found before it is relied on.
                problems = [p for p in alerts_mod.AlertSettings(
                    **{**candidate.__dict__, "enabled": True}).validate()]
                if problems:
                    return self._json(400, {"error": "; ".join(problems)})
                try:
                    alerts_mod.send_email(
                        candidate, "Test email",
                        "This is a test from the MinerWatch dashboard. If you can read "
                        "it, alert emails will reach you.\n")
                except Exception as exc:
                    return self._json(502, {"error": f"sending failed: {exc}"})
                return self._json(200, {"ok": True, "sent_to": candidate.to_addrs})

            problems = candidate.validate()
            if problems:
                return self._json(400, {"error": "; ".join(problems)})
            alerts_mod.save_settings(alerts_path, candidate)
            logger.info("alerts: settings saved to %s by %s", alerts_path, self.client_address[0])
            return self._json(200, {"ok": True, "settings": candidate.public()})

        def do_PUT(self):  # noqa: N802
            self._json(405, {"error": "the dashboard is read-only"})

        do_DELETE = do_PATCH = do_PUT

        def _is_local(self) -> bool:
            return self.client_address[0] in LOOPBACK

        def _refuse_write(self) -> str | None:
            refusal = self._refuse_remote()
            if refusal:
                return refusal
            # A cross-site <form> cannot set a custom header or a JSON content
            # type without a CORS preflight, which this server never approves.
            if self.headers.get("X-MinerWatch") != "1":
                return "missing X-MinerWatch header"
            if not (self.headers.get("Content-Type") or "").startswith("application/json"):
                return "expected application/json"
            return None

        def _refuse_remote(self) -> str | None:
            if allow_remote_settings:
                return None
            if not self._is_local():
                return ("settings can only be changed from the MinerWatch PC itself "
                        "(start the dashboard with --allow-remote-settings to change that)")
            host = (self.headers.get("Host") or "").lower()
            name = host.rsplit(":", 1)[0] if not host.endswith("]") else host
            if name not in LOOPBACK_NAMES:
                return f"open the dashboard as http://localhost to change settings (not {host})"
            return None

        def _read_body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length > config_editor.MAX_CONFIG_BYTES + MAX_BODY_BYTES:
                raise ValueError("request too large")
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise ValueError("expected a JSON object")
            return body

        # --- detailed log ---------------------------------------------------

        def _events_get(self, query: dict):
            miner_id = (query.get("miner") or ["all"])[0]
            if miner_id == "all":
                miner_id = None
            elif miner_id not in miners:
                return self._json(404, {"error": f"unknown miner {miner_id!r}"})
            try:
                hours = min(max(float((query.get("hours") or ["24"])[0]), 0.25), 24 * 31)
            except ValueError:
                return self._json(400, {"error": "hours must be a number"})
            polls = (query.get("polls") or ["0"])[0] in ("1", "true", "yes")
            text = (query.get("q") or [""])[0][:200]
            as_csv = (query.get("format") or [""])[0] == "csv"
            limit = MAX_EVENT_ROWS_CSV if as_csv else MAX_EVENT_ROWS
            with _closing(open_readonly(db_path)) as conn:
                result = events(conn, miner_id, hours, polls, text, limit)
            if not as_csv:
                return self._json(200, result)
            body = events_csv(result).encode("utf-8")
            name = f"minerwatch-{result['miner']}-{int(hours)}h.csv"
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", f'attachment; filename="{name}"')
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return None

        def _log_get(self, query: dict):
            # The log file can name addresses, users and error text from the
            # miners' web pages, so it follows the same rule as the config:
            # this PC only, unless --allow-remote-settings.
            refusal = self._refuse_remote()
            if refusal:
                return self._json(403, {"available": False, "error": refusal})
            if self.headers.get("X-MinerWatch") != "1":
                return self._json(403, {"error": "missing X-MinerWatch header"})
            try:
                lines = min(max(int((query.get("lines") or ["500"])[0]), 10), MAX_LOG_LINES)
            except ValueError:
                return self._json(400, {"error": "lines must be a whole number"})
            text = (query.get("q") or [""])[0][:200]
            return self._json(200, tail_log(log_path, lines, text))

        # --- latch clearing -------------------------------------------------

        def _clear_post(self):
            refusal = self._refuse_write()
            if refusal:
                return self._json(403, {"error": refusal})
            try:
                body = self._read_body()
            except (ValueError, TypeError) as exc:
                return self._json(400, {"error": f"bad request: {exc}"})
            wanted = body.get("miners")
            if wanted == "all":
                ids = list(miners)
            elif isinstance(wanted, list) and wanted and all(isinstance(m, str) for m in wanted):
                unknown = [m for m in wanted if m not in miners]
                if unknown:
                    return self._json(404, {"error": f"unknown miner(s): {', '.join(unknown)}"})
                ids = wanted
            else:
                return self._json(400, {"error": 'miners must be "all" or a list of miner ids'})
            who = f"dashboard ({self.client_address[0]})"
            cleared = clear_latches(db_path, fleet, ids, who)
            for miner_id, families in cleared.items():
                logger.warning("%s: %s latch cleared from the %s", miner_id,
                               " + ".join(families), who)
            return self._json(200, {"ok": True, "cleared": cleared})

        # --- power maintenance ---------------------------------------------

        def _maintenance_post(self, path: str):
            mpath = fleet.maintenance_path
            if mpath is None:
                return self._json(404, {"error": "maintenance control is not available"})
            refusal = self._refuse_write()
            if refusal:
                return self._json(403, {"error": refusal})
            try:
                body = self._read_body()
            except (ValueError, TypeError) as exc:
                return self._json(400, {"error": f"bad request: {exc}"})
            who = f"dashboard ({self.client_address[0]})"
            try:
                if path == "/api/maintenance/start":
                    minutes = body.get("minutes")
                    duration = None
                    if minutes not in (None, "", 0, "0"):
                        duration = timedelta(minutes=float(minutes))
                    window = maint.start_manual(
                        mpath, miners=miners,
                        groups=[str(g) for g in body.get("groups") or []],
                        miner_ids=[str(m) for m in body.get("miners") or []],
                        duration=duration, name=str(body.get("name") or ""),
                        reason=str(body.get("reason") or ""), started_by=who,
                    )
                    logger.info("maintenance: [%s] %s started by %s (%s, %s)", window.id,
                                window.name, who, window.scope_text(), window.when_text())
                    return self._json(200, {"ok": True,
                                            "window": window.to_public(datetime.now(timezone.utc))})
                window_id = body.get("id")
                stopped = maint.stop_manual(mpath, str(window_id) if window_id else None)
                for w in stopped:
                    logger.info("maintenance: [%s] %s ended by %s", w.id, w.name, who)
                return self._json(200, {"ok": True, "stopped": [w.id for w in stopped]})
            except (ValueError, TypeError) as exc:
                return self._json(400, {"error": str(exc)})

        # --- miners.yaml editor ---------------------------------------------

        def _config_get(self, path: str, query: dict):
            if config_path is None:
                return self._json(200, {"available": False})
            refusal = self._refuse_remote()
            if refusal:
                return self._json(403, {"available": True, "can_edit": False, "error": refusal})
            # Reads hand out passwords, so they need the header too: a page on
            # another site cannot add it without a preflight this server refuses.
            if self.headers.get("X-MinerWatch") != "1":
                return self._json(403, {"error": "missing X-MinerWatch header"})
            if path == "/api/config":
                cur = config_editor.current(config_path)
                result = config_editor.check(cur["text"], config_path)
                return self._json(200, {"available": True, "can_edit": True, **cur,
                                        "check": result})
            if path == "/api/config/backups":
                return self._json(200, {"backups": config_editor.list_backups(config_path)})
            if path == "/api/config/backup":
                name = (query.get("name") or [""])[0]
                try:
                    return self._json(200, {"name": name,
                                            "text": config_editor.read_backup(config_path, name)})
                except FileNotFoundError:
                    return self._json(404, {"error": f"no backup named {name!r}"})
            return self._json(404, {"error": "not found"})

        def _config_post(self, path: str):
            if config_path is None:
                return self._json(404, {"error": "the config editor is not available"})
            refusal = self._refuse_write()
            if refusal:
                return self._json(403, {"error": refusal})
            try:
                body = self._read_body()
                text = body["text"]
                if not isinstance(text, str):
                    raise ValueError("text must be a string")
            except (ValueError, KeyError, TypeError) as exc:
                return self._json(400, {"error": f"bad request: {exc}"})
            if path == "/api/config/check":
                return self._json(200, config_editor.check(text, config_path))
            try:
                saved = config_editor.save(text, config_path, str(body.get("base_sha") or ""))
            except ConfigError as exc:
                return self._json(400, {"error": f"not saved, the config is not valid: {exc}"})
            except config_editor.EditConflict as exc:
                return self._json(409, {"error": str(exc)})
            new_interval, new_db, _, new_miners = saved["config"]
            fleet.replace_miners(new_miners)
            logger.info("config: %s saved by %s (backup %s)", config_path,
                        self.client_address[0], saved["backup"])
            notes = []
            if new_db != db_path:
                notes.append("The database path changed. Restart the dashboard too, "
                             "so it reads the same file as the supervisor.")
            if new_interval != poll_interval:
                notes.append("The poll interval changed. Restart the dashboard too, "
                             "so it judges the supervisor stale on the new interval.")
            return self._json(200, {"ok": True, "sha": saved["sha"], "backup": saved["backup"],
                                    "warnings": saved["warnings"], "notes": notes})

        def _json(self, code: int, body: dict):
            self._send(code, json.dumps(body).encode("utf-8"), "application/json")

        def _send(self, code: int, body: bytes, content_type: str):
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt, *args):
            logger.debug("web: " + fmt, *args)

    class Server(ThreadingHTTPServer):
        # HTTPServer turns SO_REUSEADDR on, which on Windows lets a second
        # process take over a port that is already serving. See AGENTS.md.
        allow_reuse_address = ALLOW_REUSE_ADDRESS
        daemon_threads = True

    return Server((host, port), Handler)


class _closing:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self.conn

    def __exit__(self, *exc):
        self.conn.close()


def serve(host: str, port: int, db_path: str, miners: dict[str, Miner],
          poll_interval: int, alerts_path: str | None = None,
          allow_remote_settings: bool = False, config_path: str | None = None,
          maintenance_path: str | None = None, log_path: str | None = None) -> int:
    fleet = FleetState(miners, maintenance_path)
    # Read the history once before listening, so the first page load is not
    # the one that waits for it - and so a slow or unreadable database shows
    # up here, in the console, rather than as a page stuck on "loading".
    print(f"Reading {db_path} ...", flush=True)
    started = time.monotonic()
    try:
        with _closing(open_readonly(db_path)) as conn:
            fleet.refresh(conn)
    except sqlite3.OperationalError as exc:
        print(f"Cannot read {db_path}: {exc}")
        print("Is this the config the supervisor uses, and has it run at least once?")
        return 2
    print(f"  done in {time.monotonic() - started:.1f}s "
          f"({len(fleet.poll)} of {len(miners)} miners have been polled)")

    monitor = None
    if alerts_path is not None:
        monitor = alerts_mod.AlertMonitor(alerts_path, db_path, miners, poll_interval,
                                          functools.partial(snapshot, fleet=fleet),
                                          open_readonly)
    server = make_server(host, port, db_path, miners, poll_interval, alerts_path,
                         monitor, allow_remote_settings, fleet, config_path, log_path)
    shown = "localhost" if host in ("127.0.0.1", "::1") else host
    print(f"MinerWatch dashboard on http://{shown}:{server.server_address[1]}/")
    if host not in ("127.0.0.1", "::1", "localhost"):
        print("Listening beyond this PC: anyone on the network can see the fleet's state.")
    if monitor is not None:
        print(f"Email alerts: settings in {alerts_path} (edit them on the page).")
        monitor.start()
    if config_path is not None:
        print(f"Configuration: {config_path} can be edited on the page "
              f"(backups in {config_editor.backup_dir(config_path)}).")
    if log_path is not None:
        found = "" if Path(log_path).is_file() else " (not there yet)"
        print(f"Detailed log: supervisor log file {log_path}{found}.")
    print("Ctrl+C to stop. The supervisor is not affected either way.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if monitor is not None:
            monitor.stop()
        server.server_close()
    return 0


PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>MinerWatch</title>
<style>
:root {
  --bg: #f6f7f9; --panel: #fff; --text: #1b1f24; --muted: #5f6b7a; --line: #e2e6eb;
  --ok: #1f8a4c; --warn: #b26b00; --bad: #c62828; --info: #3559c7; --idle: #7a8594;
  --okbg: #e7f5ec; --warnbg: #fdf3e1; --badbg: #fdeaea; --infobg: #e9eefb;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #12151a; --panel: #1b2027; --text: #e6e9ed; --muted: #97a3b2; --line: #2c333d;
    --ok: #4cc27f; --warn: #e6a23c; --bad: #ef6b6b; --info: #7d9bf0; --idle: #8792a2;
    --okbg: #17301f; --warnbg: #352915; --badbg: #3a1d1d; --infobg: #1d2640;
  }
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--text);
  font: 14px/1.45 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }
header { display: flex; align-items: baseline; gap: 16px; padding: 16px 20px 8px; flex-wrap: wrap; }
h1 { font-size: 20px; margin: 0; }
.muted { color: var(--muted); }
main { padding: 0 20px 24px; max-width: 1200px; }
.banner { border-radius: 8px; padding: 10px 14px; margin: 8px 0; }
.banner.bad { background: var(--badbg); color: var(--bad); }
.banner.warn { background: var(--warnbg); color: var(--warn); }
.banner.info { background: var(--infobg); color: var(--info); }
.banner .btn { margin-left: 8px; padding: 2px 10px; }
.maint { background: var(--infobg); color: var(--info); }
#maint { margin: 12px 0; background: var(--panel); border: 1px solid var(--line); border-radius: 8px; padding: 14px; }
#maint h2 { font-size: 16px; margin: 0 0 4px; }
#maint h3 { font-size: 13px; margin: 16px 0 6px; text-transform: uppercase; letter-spacing: .04em; color: var(--muted); }
#maint table { min-width: 0; }
#maint td { white-space: normal; vertical-align: top; }
#maint tbody tr { cursor: default; }
#maint tbody tr:hover { background: none; }
#mminers label { display: inline-block; margin: 2px 12px 2px 0; color: var(--text); }
#mmsg.ok { color: var(--ok); } #mmsg.bad { color: var(--bad); }
.tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: 10px; margin: 12px 0; }
.tile { background: var(--panel); border: 1px solid var(--line); border-radius: 8px; padding: 10px 12px; }
.tile .n { font-size: 22px; font-weight: 600; font-variant-numeric: tabular-nums; }
.wrap { overflow-x: auto; background: var(--panel); border: 1px solid var(--line); border-radius: 8px; }
table { border-collapse: collapse; width: 100%; min-width: 760px; }
th, td { text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--line); white-space: nowrap; }
th { font-size: 12px; text-transform: uppercase; letter-spacing: .04em; color: var(--muted); font-weight: 600; }
td.num { text-align: right; font-variant-numeric: tabular-nums; }
tbody tr { cursor: pointer; }
tbody tr:hover, tbody tr.sel { background: var(--infobg); }
.pill { display: inline-block; padding: 1px 8px; border-radius: 999px; font-size: 12px; font-weight: 600; }
.mining { background: var(--okbg); color: var(--ok); }
.stopped, .unreachable, .latched { background: var(--badbg); color: var(--bad); }
.asleep, .unsure { background: var(--infobg); color: var(--info); }
.other { background: var(--warnbg); color: var(--warn); }
.why { white-space: normal; color: var(--muted); font-size: 12px; max-width: 360px; }
#detail { margin-top: 16px; background: var(--panel); border: 1px solid var(--line); border-radius: 8px; padding: 14px; }
#detail h2 { font-size: 16px; margin: 0 0 8px; }
#detail .controls { float: right; }
select { background: var(--panel); color: var(--text); border: 1px solid var(--line); border-radius: 6px; padding: 3px 6px; }
svg { width: 100%; height: 140px; display: block; }
.dec td { font-size: 13px; }
.dec td.why { max-width: none; }
header button, .btn { background: var(--panel); color: var(--text); border: 1px solid var(--line);
  border-radius: 6px; padding: 5px 12px; font: inherit; cursor: pointer; }
.btn.primary { background: #3559c7; border-color: #3559c7; color: #fff; }
.btn:disabled { opacity: .5; cursor: default; }
header .spacer { flex: 1; }
#alerts { margin: 12px 0; background: var(--panel); border: 1px solid var(--line); border-radius: 8px; padding: 14px; }
#alerts h2 { font-size: 16px; margin: 0 0 4px; }
#alerts h3 { font-size: 13px; margin: 16px 0 6px; text-transform: uppercase; letter-spacing: .04em; color: var(--muted); }
.grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 10px 16px; }
.grid label, .checks label { display: block; font-size: 13px; color: var(--muted); }
.grid input, .grid select { display: block; width: 100%; margin-top: 3px; padding: 6px 8px; font: inherit;
  background: var(--bg); color: var(--text); border: 1px solid var(--line); border-radius: 6px; }
.checks label { color: var(--text); margin: 6px 0; }
.checks input[type=number] { width: 70px; padding: 3px 6px; background: var(--bg); color: var(--text);
  border: 1px solid var(--line); border-radius: 6px; font: inherit; }
.actions { display: flex; gap: 8px; align-items: center; margin-top: 14px; flex-wrap: wrap; }
#amsg.ok, #cmsg.ok { color: var(--ok); } #amsg.bad, #cmsg.bad { color: var(--bad); }
#config { margin: 12px 0; background: var(--panel); border: 1px solid var(--line); border-radius: 8px; padding: 14px; }
#config h2 { font-size: 16px; margin: 0 0 4px; }
#config h3 { font-size: 13px; margin: 16px 0 6px; text-transform: uppercase; letter-spacing: .04em; color: var(--muted); }
#ctext { width: 100%; min-height: 420px; resize: vertical; margin-top: 10px; padding: 10px; tab-size: 2;
  font: 13px/1.5 ui-monospace, "Cascadia Mono", Consolas, monospace; white-space: pre; overflow: auto;
  background: var(--bg); color: var(--text); border: 1px solid var(--line); border-radius: 6px; }
#ctext.dirty { border-color: var(--warn); }
#config table { min-width: 0; }
#config td { white-space: normal; vertical-align: top; }
#config tbody tr { cursor: default; }
#config tbody tr:hover { background: none; }
#config tr.risky td { background: var(--warnbg); }
#config tr.risky td.why { color: var(--warn); font-weight: 600; }
#config pre { background: var(--bg); border: 1px solid var(--line); border-radius: 6px; padding: 8px;
  overflow: auto; max-height: 360px; font: 12px/1.45 ui-monospace, Consolas, monospace; margin: 6px 0; }
#config pre .add { color: var(--ok); } #config pre .del { color: var(--bad); }
#config details { margin-top: 10px; } #config summary { cursor: pointer; color: var(--muted); }
#crestart { white-space: normal; }
#log { margin: 12px 0; background: var(--panel); border: 1px solid var(--line); border-radius: 8px; padding: 14px; }
#log .tabs { display: flex; gap: 6px; margin: 8px 0; }
#log .tabs .btn.on { border-color: var(--info); color: var(--info); font-weight: 600; }
#log .bar { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin: 8px 0; }
#log input[type=search] { background: var(--panel); color: var(--text); border: 1px solid var(--line);
  border-radius: 6px; padding: 3px 8px; min-width: 220px; }
#log .wrap { max-height: 560px; overflow: auto; }
#log td.ts { white-space: nowrap; font-variant-numeric: tabular-nums; }
#log td.why { max-width: none; }
#log pre { background: var(--bg); border: 1px solid var(--line); border-radius: 6px; padding: 8px; margin: 0;
  overflow: auto; max-height: 560px; font: 12px/1.45 ui-monospace, Consolas, monospace; white-space: pre-wrap; }
#log pre .lw { color: var(--warn); } #log pre .le { color: var(--bad); font-weight: 600; }
#crestart code { background: var(--bg); padding: 1px 5px; border-radius: 4px; }
</style>
</head>
<body>
<header>
  <h1>MinerWatch</h1>
  <span class="muted" id="updated">loading…</span>
  <span class="muted">refreshes every 15s</span>
  <span class="spacer"></span>
  <button id="logBtn">Log</button>
  <button id="maintBtn" hidden>Maintenance</button>
  <button id="configBtn" hidden>Configuration</button>
  <button id="alertsBtn" hidden>Email alerts</button>
</header>
<main>
  <section id="log" hidden>
    <h2>Detailed log</h2>
    <div class="tabs">
      <button class="btn on" type="button" id="ltabEvents">Event log</button>
      <button class="btn" type="button" id="ltabFile">Supervisor log file</button>
    </div>
    <div id="lEvents">
      <div class="muted">Everything MinerWatch recorded in its database: every decision with its reason, and
        with <b>Every poll</b> ticked, each reading too. Times are shown in this browser's time zone.</div>
      <div class="bar">
        <label>Miner <select id="lminer"><option value="all">All miners</option></select></label>
        <label>Period <select id="lhours">
          <option value="1">1 hour</option><option value="6">6 hours</option>
          <option value="24" selected>24 hours</option><option value="72">3 days</option>
          <option value="168">7 days</option><option value="720">30 days</option></select></label>
        <label><input type="checkbox" id="lpolls"> Every poll</label>
        <input type="search" id="lq" placeholder="Filter: restart, latched, 192.168…">
        <button class="btn" type="button" id="lreload">Refresh</button>
        <a class="btn" id="lcsv" href="#" download>Download CSV</a>
        <span class="muted" id="lcount"></span>
      </div>
      <div class="wrap"><table class="dec"><thead><tr><th>When</th><th>Miner</th><th>State</th>
        <th class="num">Hashrate</th><th>Action</th><th>Why</th></tr></thead>
        <tbody id="lrows"></tbody></table></div>
    </div>
    <div id="lFile" hidden>
      <div class="muted" id="lfpath"></div>
      <div class="bar">
        <label>Last <select id="lflines">
          <option value="200">200 lines</option><option value="500" selected>500 lines</option>
          <option value="2000">2000 lines</option><option value="5000">5000 lines</option></select></label>
        <input type="search" id="lfq" placeholder="Filter: sxp-01, ERROR, reboot…">
        <button class="btn" type="button" id="lfreload">Refresh</button>
        <label><input type="checkbox" id="lffollow"> Follow (refresh every 15s)</label>
      </div>
      <pre id="lftext"></pre>
    </div>
  </section>
  <section id="maint" hidden>
    <h2>Power maintenance</h2>
    <div class="muted">While a window is active MinerWatch keeps reading the miners it covers, but sends
      them no restart, sleep or wake, sets no latch and emails nothing about them. The supervisor picks up
      a window started or ended here on its next poll; no restart is needed. Planned windows can also be
      written into miners.yaml under <code>maintenance:</code>.</div>
    <div id="mlist"></div>
    <form id="mform" autocomplete="off">
      <h3>Start a window now</h3>
      <div class="grid">
        <label>Covers<select name="scope" id="mscope"></select></label>
        <label>For<select name="minutes">
          <option value="30">30 minutes</option><option value="60">1 hour</option>
          <option value="120" selected>2 hours</option><option value="240">4 hours</option>
          <option value="480">8 hours</option><option value="1440">24 hours</option>
          <option value="0">Until I end it</option></select></label>
        <label>Name<input name="name" placeholder="PSU replacement"></label>
        <label>Note<input name="reason" placeholder="optional"></label>
      </div>
      <div id="mminers" hidden style="margin-top:8px"></div>
      <div class="actions">
        <button class="btn primary" type="submit" id="mstart">Start maintenance</button>
        <span id="mmsg"></span>
      </div>
    </form>
  </section>
  <section id="config" hidden>
    <h2>Configuration</h2>
    <div class="muted" id="cpath"></div>
    <div id="cview"></div>
    <div id="ceditor" hidden>
      <div class="muted">This is the file itself, comments and all. Changes are checked with the same
        rules the supervisor uses before they can be saved, the old file is kept as a backup, and they
        take effect when the MinerWatch task is restarted.</div>
      <textarea id="ctext" spellcheck="false" autocomplete="off" aria-label="miners.yaml"></textarea>
      <div class="actions">
        <button class="btn" type="button" id="ccheck">Check</button>
        <button class="btn primary" type="button" id="csave" disabled>Save</button>
        <button class="btn" type="button" id="crevert">Discard edits</button>
        <span class="spacer" style="flex:1"></span>
        <select id="cbackups" aria-label="backups"><option value="">Backups…</option></select>
        <button class="btn" type="button" id="cload" disabled>Load into editor</button>
      </div>
      <div id="cmsg" style="margin-top:8px"></div>
      <div id="crestart" class="banner warn" hidden></div>
      <div id="cresult"></div>
    </div>
  </section>
  <section id="alerts" hidden>
    <h2>Email alerts</h2>
    <div class="muted" id="astatus"></div>
    <form id="aform" autocomplete="off">
      <h3>SMTP server</h3>
      <div class="grid">
        <label>Host<input name="smtp_host" placeholder="smtp.gmail.com"></label>
        <label>Port<input name="smtp_port" type="number" min="1" max="65535"></label>
        <label>Security<select name="security">
          <option value="starttls">STARTTLS (usually port 587)</option>
          <option value="ssl">SSL/TLS (usually port 465)</option>
          <option value="none">None (local relay only)</option></select></label>
        <label>Username<input name="username" autocomplete="off"></label>
        <label>Password<input name="password" type="password" autocomplete="new-password"></label>
        <label>From address<input name="from_addr" placeholder="minerwatch@example.com"></label>
        <label>Send to (comma-separated)<input name="to_addrs" placeholder="you@example.com"></label>
        <label>Subject prefix<input name="subject_prefix"></label>
      </div>
      <h3>When to email</h3>
      <div class="checks">
        <label><input type="checkbox" name="enabled"> <b>Alerts on</b></label>
        <label><input type="checkbox" name="on_latched"> A miner is latched and MinerWatch has stopped acting on it</label>
        <label><input type="checkbox" name="on_supervisor_stale"> The supervisor stops polling</label>
        <label><input type="checkbox" name="on_sleep_unsure"> A sleep failed or was not confirmed, so the miner may be asleep unnoticed</label>
        <label>A miner is not mining inside its window for <input type="number" name="not_mining_minutes" min="0"> minutes (0 = off)</label>
        <label>Repeat an active alert every <input type="number" name="repeat_hours" min="0" step="0.5"> hours (0 = once)</label>
        <label><input type="checkbox" name="send_resolved"> Email again when it clears</label>
      </div>
      <div class="actions">
        <button class="btn primary" type="submit" id="asave">Save</button>
        <button class="btn" type="button" id="atest">Send test email</button>
        <span id="amsg"></span>
      </div>
    </form>
  </section>
  <div id="banners"></div>
  <div class="tiles" id="tiles"></div>
  <div class="wrap">
    <table>
      <thead><tr>
        <th>Miner</th><th>Group</th><th>State</th><th class="num">Hashrate</th>
        <th>Window</th><th>Power</th><th>Attention</th><th>Last seen</th><th>Last decision</th>
      </tr></thead>
      <tbody id="rows"></tbody>
    </table>
  </div>
  <section id="detail" hidden>
    <div class="controls">
      <button class="btn" type="button" id="dlog">Full log</button>
      <select id="hours">
        <option value="6">6 hours</option><option value="24" selected>24 hours</option>
        <option value="72">3 days</option><option value="168">7 days</option>
      </select>
    </div>
    <h2 id="dtitle"></h2>
    <div id="chart"></div>
    <div class="muted" id="dwhy"></div>
    <table class="dec"><thead><tr><th>When</th><th>State</th><th>Decision</th><th>Why</th></tr></thead>
      <tbody id="decisions"></tbody></table>
  </section>
</main>
<script>
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
let selected = null;

function rate(ghs) {
  if (ghs == null) return "–";
  if (ghs === 0) return "0";
  return ghs >= 1000 ? (ghs / 1000).toFixed(1) + " TH/s" : Math.round(ghs) + " GH/s";
}
function when(ts) {
  if (!ts) return "never";
  const d = new Date(ts);
  return d.toLocaleString([], {month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit"});
}
function ago(ts) {
  if (!ts) return "";
  const s = Math.max(0, (Date.now() - new Date(ts)) / 1000);
  if (s < 90) return Math.round(s) + "s ago";
  if (s < 5400) return Math.round(s / 60) + " min ago";
  if (s < 172800) return (s / 3600).toFixed(1) + " h ago";
  return Math.round(s / 86400) + " days ago";
}
function pill(text, cls) { return `<span class="pill ${cls}">${esc(text)}</span>`; }
function stateCls(s) { return ["mining","stopped","unreachable"].includes(s) ? s : "other"; }

let refreshing = false;
async function refresh() {
  if (refreshing) return;
  refreshing = true;
  try { await doRefresh(); } finally { refreshing = false; }
}

async function doRefresh() {
  let data;
  // Never sit on "loading" silently: say so if the server is slow, and give up
  // with a reason rather than waiting forever.
  const slow = setTimeout(() => {
    $("banners").innerHTML = `<div class="banner warn">Still waiting for the dashboard data. Check the window running "minerwatch web" for errors.</div>`;
  }, 8000);
  const abort = new AbortController();
  const giveUp = setTimeout(() => abort.abort(), 60000);
  try {
    const r = await fetch("api/status", {cache: "no-store", signal: abort.signal});
    data = await r.json();
    if (!r.ok) throw new Error(data.error || r.status);
  } catch (e) {
    const why = e.name === "AbortError" ? "no answer from the server after 60s" : e.message;
    $("banners").innerHTML = `<div class="banner bad">Cannot read the dashboard data: ${esc(why)}</div>`;
    return;
  } finally {
    clearTimeout(slow); clearTimeout(giveUp);
  }
  $("updated").textContent = "updated " + new Date().toLocaleTimeString();
  lastData = data;
  fillMinerSelect(data.miners.map(m => m.id));
  const banners = [];
  for (const w of data.maintenance.filter(w => w.active)) {
    const until = w.recurring ? w.when : (w.end ? "until " + when(w.end) : "until it is ended");
    const end = w.source === "manual" && data.maintenance_editable
      ? `<button class="btn" data-end="${esc(w.id)}">End now</button>` : "";
    banners.push({cls: "info", html: `<b>Power maintenance: ${esc(w.name)}</b> (${esc(w.scope)}), ${esc(until)}. ` +
      `Nothing is sent to these miners and no alert is emailed about them.${end}`});
  }
  if (data.maintenance_error) banners.push({cls: "warn", html: esc(data.maintenance_error)});
  if (data.stale && data.fleet_maintenance) {
    banners.push({cls: "info", html: "No recent poll, which is expected while the whole fleet is in maintenance."});
  } else if (data.stale) {
    banners.push({cls: "warn", html: data.newest_poll
      ? `No poll recorded for ${esc(ago(data.newest_poll).replace(" ago", ""))} (expected every ${data.poll_interval}s). The supervisor may not be running.`
      : "No poll has ever been recorded in this database. Is the supervisor running with this config?"});
  }
  const latched = data.miners.filter(m => m.latches.length);
  const clearBtn = (id, label) => data.can_clear ? `<button class="btn" data-clear="${esc(id)}">${label}</button>` : "";
  if (latched.length > 1) {
    banners.push({cls: "bad", html: `<b>${latched.length} miners are latched.</b> MinerWatch will not restart them until they are cleared. ` +
      `Many latched at the same moment usually means a shared outage (power or network), not ${latched.length} broken miners.${clearBtn("all", "Clear all")}`});
  }
  for (const m of latched) {
    banners.push({cls: "bad", html: `<b>${esc(m.id)}</b> is latched (${esc(m.latches.join(" + "))}) since ${esc(when(m.latched_since))}, ${esc(ago(m.latched_since))}. MinerWatch will not act on it until it is cleared` +
      (data.can_clear ? ". Clearing takes effect on the supervisor's next poll." : ` with <code>clear-attention</code> (the Clear button works only on the MinerWatch PC itself, at http://localhost).`) + clearBtn(m.id, "Clear")});
  }
  $("banners").innerHTML = banners.map(b => `<div class="banner ${b.cls}">${b.html}</div>`).join("");
  for (const b of $("banners").querySelectorAll("[data-end]")) b.onclick = () => endMaintenance(b.dataset.end);
  for (const b of document.querySelectorAll("[data-clear]")) b.onclick = (e) => { e.stopPropagation(); clearLatch(b.dataset.clear); };
  $("maintBtn").hidden = !(data.maintenance_editable || data.maintenance.length);
  if (!$("maint").hidden) renderMaintenance();

  const ms = data.miners;
  const total = ms.reduce((a, m) => a + (m.state === "mining" && m.ghs ? m.ghs : 0), 0);
  const count = (f) => ms.filter(f).length;
  const tiles = [
    ["Fleet hashrate", rate(total)],
    ["Mining", `${count(m => m.state === "mining")} / ${ms.length}`],
    ["Not mining in window", count(m => m.state !== "mining" && m.window === "open" && !m.maintenance)],
    ["Asleep", count(m => m.power === "asleep")],
    ["Latched", latched.length],
  ];
  const inMaint = count(m => m.maintenance);
  if (inMaint) tiles.push(["In maintenance", inMaint]);
  $("tiles").innerHTML = tiles.map(([k, v]) => `<div class="tile"><div class="muted">${k}</div><div class="n">${esc(v)}</div></div>`).join("");

  $("rows").innerHTML = ms.map(m => `
    <tr data-id="${esc(m.id)}" class="${m.id === selected ? "sel" : ""}">
      <td><b>${esc(m.id)}</b><div class="muted" style="font-size:12px">${esc(m.host)}</div></td>
      <td>${esc(m.group || "–")}</td>
      <td>${pill(m.state, stateCls(m.state))}${m.diagnosis || m.reason ? `<div class="why">${esc(m.diagnosis || m.reason)}</div>` : ""}</td>
      <td class="num">${rate(m.ghs)}</td>
      <td>${m.maintenance ? pill("maintenance", "maint") : esc(m.window)}</td>
      <td>${["asleep","unsure"].includes(m.power) ? pill(m.power, m.power) : esc(m.power)}</td>
      <td>${m.latches.length ? pill(m.latches.join(" + "), "latched") + (data.can_clear ? ` <button class="btn" data-clear="${esc(m.id)}">Clear</button>` : "") : "–"}</td>
      <td title="${esc(m.last_seen)}">${esc(ago(m.last_seen) || "never")}</td>
      <td>${m.last_decision ? `${esc(m.last_decision.action)}<div class="why">${esc(ago(m.last_decision.ts))}</div>` : "–"}</td>
    </tr>`).join("");
  for (const tr of $("rows").querySelectorAll("tr")) tr.onclick = () => select(tr.dataset.id);
  for (const b of $("rows").querySelectorAll("[data-clear]")) b.onclick = (e) => { e.stopPropagation(); clearLatch(b.dataset.clear); };
  if (selected) loadHistory();
}

function select(id) { selected = id; refresh(); }

async function clearLatch(id) {
  const all = id === "all";
  const msg = (all ? "Clear the latch on every latched miner?" : `Clear the latch on ${id}?`) +
    "\n\nThe watchdog gets its restart budget back and may restart " + (all ? "them" : "it") +
    " on the next poll if " + (all ? "they are" : "it is") + " still not mining. " +
    "If the cause (power, network, hardware) is not fixed, " + (all ? "they" : "it") + " will latch again.";
  if (!confirm(msg)) return;
  try {
    const d = await post("api/clear-attention", {miners: all ? "all" : [id]});
    const n = Object.keys(d.cleared).length;
    $("updated").textContent = n ? `cleared ${n} latch${n === 1 ? "" : "es"}` : "nothing was latched";
  } catch (err) { alert("Could not clear: " + err.message); }
  refresh();
}

// ---- power maintenance --------------------------------------------------
let lastData = null;
function msay(text, ok) { $("mmsg").textContent = text; $("mmsg").className = ok ? "ok" : "bad"; }

function renderMaintenance() {
  const d = lastData;
  if (!d) return;
  const groups = ["active", "scheduled", "ended"];
  const kind = (w) => w.active ? "active" : (w.recurring || !w.end || new Date(w.end) > Date.now()) ? "scheduled" : "ended";
  const label = {active: "Active now", scheduled: "Scheduled", ended: "Ended (last 7 days)"};
  const out = [];
  for (const g of groups) {
    const ws = d.maintenance.filter(w => kind(w) === g);
    if (!ws.length) continue;
    out.push(`<h3>${label[g]}</h3><div class="wrap"><table><thead><tr><th>Name</th><th>Covers</th><th>When</th><th>From</th><th></th></tr></thead><tbody>` +
      ws.map(w => `<tr><td><b>${esc(w.name)}</b>${w.reason ? `<div class="why">${esc(w.reason)}</div>` : ""}</td>` +
        `<td>${esc(w.scope)}</td><td>${esc(w.when)}</td>` +
        `<td>${w.source === "manual" ? esc(w.started_by || "started by hand") : "miners.yaml"}</td>` +
        `<td>${g === "active" && w.source === "manual" && d.maintenance_editable ? `<button class="btn" data-end="${esc(w.id)}">End now</button>` : ""}</td></tr>`).join("") +
      `</tbody></table></div>`);
  }
  $("mlist").innerHTML = out.join("") || `<div class="muted" style="margin-top:8px">No maintenance windows.</div>`;
  for (const b of $("mlist").querySelectorAll("[data-end]")) b.onclick = () => endMaintenance(b.dataset.end);
  $("mform").hidden = !d.maintenance_editable;
  const sel = $("mscope"), keep = sel.value;
  sel.innerHTML = `<option value="fleet">Whole fleet</option>` +
    d.groups.map(g => `<option value="group:${esc(g)}">Group ${esc(g)}</option>`).join("") +
    `<option value="miners">Selected miners…</option>`;
  if ([...sel.options].some(o => o.value === keep)) sel.value = keep;
  if (!$("mminers").dataset.filled) {
    $("mminers").innerHTML = d.miners.map(m => `<label><input type="checkbox" value="${esc(m.id)}"> ${esc(m.id)}</label>`).join("");
    $("mminers").dataset.filled = "1";
  }
  $("mminers").hidden = sel.value !== "miners";
}
$("mscope").onchange = () => { $("mminers").hidden = $("mscope").value !== "miners"; };

$("mform").onsubmit = async (e) => {
  e.preventDefault();
  const f = $("mform").elements, scope = f.scope.value;
  const body = {minutes: Number(f.minutes.value), name: f.name.value, reason: f.reason.value, groups: [], miners: []};
  if (scope.startsWith("group:")) body.groups = [scope.slice(6)];
  if (scope === "miners") {
    body.miners = [...$("mminers").querySelectorAll("input:checked")].map(i => i.value);
    if (!body.miners.length) return msay("Tick at least one miner.", false);
  }
  try {
    const d = await post("api/maintenance/start", body);
    msay(`Started: ${d.window.name} (${d.window.scope}), ${d.window.when}.`, true);
    f.name.value = f.reason.value = "";
    refresh();
  } catch (err) { msay(err.message, false); }
};

async function endMaintenance(id) {
  if (!confirm("End this maintenance window now? Restarts, sleep/wake and alerts resume on the next poll.")) return;
  try { await post("api/maintenance/stop", {id}); msay("Ended.", true); refresh(); }
  catch (err) { if (!$("maint").hidden) msay(err.message, false); else alert(err.message); }
}
$("maintBtn").onclick = () => {
  const sec = $("maint");
  sec.hidden = !sec.hidden;
  if (!sec.hidden) renderMaintenance();
};
$("hours").onchange = () => loadHistory();

async function loadHistory() {
  const hours = $("hours").value;
  const r = await fetch(`api/history?miner=${encodeURIComponent(selected)}&hours=${hours}`, {cache: "no-store"});
  const h = await r.json();
  $("detail").hidden = false;
  $("dtitle").textContent = `${h.miner}: last ${$("hours").selectedOptions[0].text}`;
  $("chart").innerHTML = chart(h.points, h.hours);
  $("dwhy").textContent = h.points.length ? "" : "No polls recorded in this period.";
  $("decisions").innerHTML = h.decisions.length ? h.decisions.map(d => `
    <tr><td>${esc(when(d.ts))}</td><td>${pill(d.state, stateCls(d.state))}</td><td>${esc(d.action)}</td><td class="why">${esc(d.why)}</td></tr>`).join("")
    : `<tr><td colspan="4" class="muted">No decisions in this period: neither the sleep controller nor the watchdog acted on this miner.</td></tr>`;
}

function chart(points, hours) {
  if (!points.length) return "";
  const W = 1000, H = 140, pad = 4;
  const end = Date.now(), start = end - hours * 3600e3;
  const max = Math.max(1, ...points.map(p => p.ghs || 0));
  const x = (ts) => pad + (W - 2 * pad) * (new Date(ts) - start) / (end - start);
  const y = (g) => H - pad - (H - 2 * pad) * (g || 0) / max;
  const gaps = points.filter(p => p.state !== "mining").map(p =>
    `<rect x="${x(p.ts).toFixed(1)}" y="0" width="3" height="${H}" fill="var(--bad)" opacity=".18"/>`).join("");
  const line = points.map((p, i) => `${i ? "L" : "M"}${x(p.ts).toFixed(1)},${y(p.ghs).toFixed(1)}`).join("");
  return `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" role="img" aria-label="hashrate">
    ${gaps}<path d="${line}" fill="none" stroke="var(--ok)" stroke-width="2" vector-effect="non-scaling-stroke"/>
    </svg><div class="muted" style="font-size:12px">peak ${rate(max)} · red bands: not mining</div>`;
}

// ---- email alerts -------------------------------------------------------
const form = $("aform");
const BOOLS = ["enabled","on_latched","on_supervisor_stale","on_sleep_unsure","send_resolved"];
let alertsInfo = null;

async function loadAlerts(fillForm) {
  const r = await fetch("api/alerts", {cache: "no-store"});
  const a = await r.json();
  if (!a.available) return;
  alertsInfo = a;
  $("alertsBtn").hidden = false;
  const st = a.status || {};
  const bits = [a.settings.enabled ? "On" : "Off", `settings file: ${a.path}`];
  if (st.last_sent) bits.push("last email " + ago(st.last_sent));
  if (st.active && st.active.length) bits.push(`${st.active.length} active: ${st.active.map(x => x.title).join("; ")}`);
  $("astatus").innerHTML = esc(bits.join(" · ")) +
    (st.last_error ? `<div style="color:var(--bad)">Last error: ${esc(st.last_error)}</div>` : "") +
    (a.can_edit ? "" : `<div style="color:var(--warn)">View only: settings can be changed from the MinerWatch PC itself.</div>`);
  if (!fillForm) return;
  const s = a.settings;
  for (const el of form.elements) {
    if (!el.name) continue;
    if (BOOLS.includes(el.name)) el.checked = !!s[el.name];
    else if (el.name === "to_addrs") el.value = (s.to_addrs || []).join(", ");
    else if (el.name === "password") { el.value = ""; el.placeholder = s.password_set ? "saved - leave blank to keep" : ""; }
    else el.value = s[el.name] ?? "";
    el.disabled = !a.can_edit;
  }
  $("asave").disabled = $("atest").disabled = !a.can_edit;
}

function formData() {
  const out = {};
  for (const el of form.elements) {
    if (!el.name) continue;
    out[el.name] = BOOLS.includes(el.name) ? el.checked : el.value;
  }
  return out;
}

async function post(path, body) {
  const r = await fetch(path, {method: "POST", body: JSON.stringify(body),
    headers: {"Content-Type": "application/json", "X-MinerWatch": "1"}});
  const data = await r.json();
  if (!r.ok) throw new Error(data.error || r.status);
  return data;
}
function say(text, ok) { $("amsg").textContent = text; $("amsg").className = ok ? "ok" : "bad"; }

form.onsubmit = async (e) => {
  e.preventDefault();
  try { await post("api/alerts", formData()); say("Saved.", true); loadAlerts(true); }
  catch (err) { say(err.message, false); }
};
$("atest").onclick = async () => {
  say("Sending…", true);
  try { const d = await post("api/alerts/test", formData()); say("Test email sent to " + d.sent_to.join(", ") + ".", true); }
  catch (err) { say(err.message, false); }
};
$("alertsBtn").onclick = () => {
  const sec = $("alerts");
  sec.hidden = !sec.hidden;
  if (!sec.hidden) loadAlerts(true);
};

// ---- configuration editor ----------------------------------------------
const ctext = $("ctext");
let cfg = {sha: null, saved: "", checkedText: null, checkOk: false, risky: []};
let checkTimer = null, checkSeq = 0;

async function getJson(path) {
  const r = await fetch(path, {cache: "no-store", headers: {"X-MinerWatch": "1"}});
  const data = await r.json();
  if (!r.ok) { const e = new Error(data.error || r.status); e.data = data; throw e; }
  return data;
}
function csay(text, ok) { $("cmsg").textContent = text; $("cmsg").className = ok ? "ok" : "bad"; }
function dirty() { return ctext.value !== cfg.saved; }
function setSaveState() {
  ctext.classList.toggle("dirty", dirty());
  $("csave").disabled = !(dirty() && cfg.checkOk && cfg.checkedText === ctext.value);
}

async function probeConfig() {
  try { const d = await getJson("api/config"); if (d.available) $("configBtn").hidden = false; }
  catch (e) { if (e.data && e.data.available) $("configBtn").hidden = false; }
}

async function loadConfig() {
  let d;
  try { d = await getJson("api/config"); }
  catch (e) {
    $("cpath").textContent = "";
    $("ceditor").hidden = true;
    $("cview").innerHTML = `<div class="banner warn">${esc(e.message)}</div>`;
    return;
  }
  $("cview").innerHTML = "";
  $("ceditor").hidden = false;
  $("cpath").textContent = d.path;
  cfg.sha = d.sha; cfg.saved = d.text;
  ctext.value = d.text;
  showCheck(d.check, d.text);
  csay("", true);
  loadBackups();
}

async function loadBackups() {
  try {
    const d = await getJson("api/config/backups");
    $("cbackups").innerHTML = `<option value="">Backups (${d.backups.length})…</option>` +
      d.backups.map(b => `<option value="${esc(b.name)}">${esc(when(b.saved))} · ${esc(b.name)}</option>`).join("");
  } catch (e) { /* the editor still works without the list */ }
  $("cload").disabled = true;
}
$("cbackups").onchange = () => { $("cload").disabled = !$("cbackups").value; };
$("cload").onclick = async () => {
  const name = $("cbackups").value;
  if (!name) return;
  if (dirty() && !confirm("Replace your unsaved edits with this backup?")) return;
  try {
    const d = await getJson("api/config/backup?name=" + encodeURIComponent(name));
    ctext.value = d.text;
    csay(`Loaded ${name} into the editor. It is not saved until you check and save it.`, true);
    runCheck();
  } catch (e) { csay(e.message, false); }
};

function showCheck(c, text) {
  cfg.checkedText = text; cfg.checkOk = c.ok;
  cfg.risky = (c.changes || []).filter(x => x.risky);
  const out = [];
  for (const e of c.errors) out.push(`<div class="banner bad"><b>Cannot be saved:</b> ${esc(e)}</div>`);
  for (const w of c.warnings) out.push(`<div class="banner warn">${esc(w)}</div>`);
  if (c.ok && text !== cfg.saved) {
    out.push(`<h3>What changes${cfg.risky.length ? ` · ${cfg.risky.length} to double-check` : ""}</h3>`);
    out.push(c.changes.length ? `<div class="wrap"><table><thead><tr><th>Miner</th><th>Setting</th><th>Before</th><th>After</th><th>Note</th></tr></thead><tbody>` +
      c.changes.map(x => `<tr class="${x.risky ? "risky" : ""}"><td><b>${esc(x.miner)}</b></td><td>${esc(x.field)}</td><td>${esc(x.before)}</td><td>${esc(x.after)}</td><td class="why">${esc(x.why)}</td></tr>`).join("") +
      `</tbody></table></div>` : `<div class="muted">No setting changes after inheritance (comments or layout only).</div>`);
  }
  if (c.ok) {
    out.push(`<details${text === cfg.saved ? " open" : ""}><summary>Each miner's resolved settings (${c.miners.length})</summary><div class="wrap" style="margin-top:6px"><table><thead><tr><th>Miner</th><th>Group</th><th>Address</th><th>Running hours</th><th>Sleep</th><th>Restart</th></tr></thead><tbody>` +
      c.miners.map(m => `<tr><td><b>${esc(m.id)}</b></td><td>${esc(m.group || "–")}</td><td>${esc(m.address)}</td><td>${esc(m["running hours"])}</td><td>${m.live_sleep ? pill(m.sleep, "other") : esc(m.sleep)}</td><td>${esc(m.restart)}</td></tr>`).join("") +
      `</tbody></table></div></details>`);
  }
  if (c.diff) {
    const lines = c.diff.split("\n").map(l => {
      const cls = l.startsWith("+") && !l.startsWith("+++") ? "add" : l.startsWith("-") && !l.startsWith("---") ? "del" : "";
      return cls ? `<span class="${cls}">${esc(l)}</span>` : esc(l);
    });
    out.push(`<details><summary>Line-by-line difference from the saved file</summary><pre>${lines.join("\n")}</pre></details>`);
  }
  $("cresult").innerHTML = out.join("");
  setSaveState();
}

async function runCheck() {
  clearTimeout(checkTimer);
  const text = ctext.value, seq = ++checkSeq;
  try {
    const c = await post("api/config/check", {text});
    if (seq !== checkSeq) return;  // a newer edit is already being checked
    showCheck(c, text);
    if (text === ctext.value && dirty()) csay(c.ok ? "Valid. Review the changes below, then save." : "", true);
  } catch (e) { if (seq === checkSeq) csay(e.message, false); }
}
$("ccheck").onclick = runCheck;
ctext.addEventListener("input", () => {
  setSaveState();
  clearTimeout(checkTimer);
  checkTimer = setTimeout(runCheck, 700);
});
ctext.addEventListener("keydown", (e) => {
  if (e.key === "Tab" && !e.shiftKey) {  // YAML forbids tabs: indent with spaces
    e.preventDefault();
    document.execCommand("insertText", false, "  ");
  }
});

$("csave").onclick = async () => {
  const text = ctext.value;
  if (text !== cfg.checkedText || !cfg.checkOk) return;
  if (cfg.risky.length && !confirm("These changes need a second look:\n\n" +
      cfg.risky.map(x => `• ${x.miner} ${x.field}: ${x.why}`).join("\n") + "\n\nSave anyway?")) return;
  $("csave").disabled = true;
  try {
    const d = await post("api/config/save", {text, base_sha: cfg.sha});
    cfg.sha = d.sha; cfg.saved = text;
    csay(`Saved${d.backup ? `. The previous version is kept as ${d.backup}` : ""}.`, true);
    $("crestart").hidden = false;
    $("crestart").innerHTML = `<b>Not in effect yet.</b> The supervisor reads the file only when it starts. ` +
      `Restart it from an administrator PowerShell with <code>Stop-ScheduledTask -TaskName MinerWatch; Start-ScheduledTask -TaskName MinerWatch</code> ` +
      `(or End, then Run, in Task Scheduler). The dashboard already shows the new miner list.` +
      d.notes.map(n => `<div>${esc(n)}</div>`).join("");
    runCheck();
    loadBackups();
    refresh();
  } catch (e) { csay(e.message, false); setSaveState(); }
};
$("crevert").onclick = () => {
  if (dirty() && !confirm("Discard your edits and reload the saved file?")) return;
  loadConfig();
};
$("configBtn").onclick = () => {
  const sec = $("config");
  if (!sec.hidden && dirty() && !confirm("Close the editor? Your unsaved edits stay until you reload the page.")) return;
  sec.hidden = !sec.hidden;
  if (!sec.hidden && !dirty()) loadConfig();
};
window.addEventListener("beforeunload", (e) => {
  if (!$("config").hidden && dirty()) { e.preventDefault(); e.returnValue = ""; }
});

// ---- detailed log -------------------------------------------------------
let logTab = "events", logSeq = 0, logTimer = null;
function logOpen() { return !$("log").hidden; }
function eventsQuery(fmt) {
  const p = new URLSearchParams({miner: $("lminer").value, hours: $("lhours").value,
    polls: $("lpolls").checked ? "1" : "0", q: $("lq").value.trim()});
  if (fmt) p.set("format", fmt);
  return "api/events?" + p.toString();
}
function fillMinerSelect(ids) {
  const sel = $("lminer"), cur = sel.value;
  const want = ["all", ...ids];
  if ([...sel.options].map(o => o.value).join() === want.join()) return;
  sel.innerHTML = `<option value="all">All miners</option>` + ids.map(id => `<option value="${esc(id)}">${esc(id)}</option>`).join("");
  sel.value = want.includes(cur) ? cur : "all";
}
async function loadEvents() {
  const seq = ++logSeq;
  $("lcsv").href = eventsQuery("csv");
  $("lcount").textContent = "loading…";
  try {
    const r = await fetch(eventsQuery(), {cache: "no-store"});
    const d = await r.json();
    if (seq !== logSeq) return;
    if (!r.ok) throw new Error(d.error || r.status);
    $("lcount").textContent = d.truncated ? `newest ${d.rows.length} rows (narrow the period or filter, or download the CSV for more)` : `${d.rows.length} rows`;
    $("lrows").innerHTML = d.rows.length ? d.rows.map(e => `
      <tr><td class="ts">${esc(when(e.ts))}</td><td>${esc(e.miner)}</td><td>${pill(e.state, stateCls(e.state))}</td>
      <td class="num">${rate(e.ghs)}</td><td>${esc(e.action || "–")}</td>
      <td class="why">${esc(e.reason)}${e.reason && e.meaning ? "<br>" : ""}<span class="muted">${esc(e.reason ? "" : e.meaning)}</span></td></tr>`).join("")
      : `<tr><td colspan="6" class="muted">Nothing recorded in this period${$("lq").value.trim() ? " that matches the filter" : ""}.${$("lpolls").checked ? "" : " Tick Every poll to see the routine readings too."}</td></tr>`;
  } catch (e) {
    if (seq !== logSeq) return;
    $("lcount").textContent = "";
    $("lrows").innerHTML = `<tr><td colspan="6" class="bad">Could not load the event log: ${esc(e.message)}</td></tr>`;
  }
}
function logLineCls(line) {
  if (/\b(ERROR|CRITICAL)\b/.test(line)) return "le";
  if (/\bWARNING\b/.test(line)) return "lw";
  return "";
}
async function loadLogFile() {
  const seq = ++logSeq;
  const p = new URLSearchParams({lines: $("lflines").value, q: $("lfq").value.trim()});
  try {
    const d = await getJson("api/log?" + p.toString());
    if (seq !== logSeq) return;
    if (!d.available) {
      $("lfpath").textContent = d.reason || d.error || "The log file is not available.";
      $("lftext").textContent = "";
      return;
    }
    $("lfpath").textContent = `${d.path} · ${d.lines.length} lines${d.more ? " (older lines not shown)" : ""} · ${d.note}`;
    const pre = $("lftext");
    const atBottom = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 20;
    pre.innerHTML = d.lines.length ? d.lines.map(l => { const c = logLineCls(l); return c ? `<span class="${c}">${esc(l)}</span>` : esc(l); }).join("\n")
      : `<span class="muted">No lines${$("lfq").value.trim() ? " match the filter" : ""}.</span>`;
    if (atBottom || !pre.dataset.seen) { pre.scrollTop = pre.scrollHeight; pre.dataset.seen = "1"; }
  } catch (e) {
    if (seq !== logSeq) return;
    $("lfpath").textContent = e.message;
    $("lftext").textContent = "";
  }
}
function loadLog() { return logTab === "events" ? loadEvents() : loadLogFile(); }
function showLogTab(tab) {
  logTab = tab;
  $("lEvents").hidden = tab !== "events";
  $("lFile").hidden = tab !== "file";
  $("ltabEvents").classList.toggle("on", tab === "events");
  $("ltabFile").classList.toggle("on", tab === "file");
  loadLog();
}
function openLog(minerId) {
  $("log").hidden = false;
  if (minerId) { if (![...$("lminer").options].some(o => o.value === minerId)) fillMinerSelect([minerId]); $("lminer").value = minerId; }
  showLogTab("events");
  $("log").scrollIntoView({behavior: "smooth", block: "start"});
}
$("logBtn").onclick = () => { if (logOpen()) { $("log").hidden = true; } else { openLog(null); } };
$("ltabEvents").onclick = () => showLogTab("events");
$("ltabFile").onclick = () => showLogTab("file");
$("dlog").onclick = () => openLog(selected);
["lminer", "lhours", "lpolls"].forEach(id => $(id).onchange = loadEvents);
$("lreload").onclick = loadEvents;
$("lflines").onchange = loadLogFile;
$("lfreload").onclick = loadLogFile;
let filterTimer = null;
function debounced(fn) { clearTimeout(filterTimer); filterTimer = setTimeout(fn, 350); }
$("lq").oninput = () => debounced(loadEvents);
$("lfq").oninput = () => debounced(loadLogFile);
setInterval(() => { if (logOpen() && logTab === "file" && $("lffollow").checked) loadLogFile(); }, 15000);
// A bookmark to http://localhost:8787/#log (or #log=sxp-01, or #logfile) opens the panel directly.
(function openFromHash() {
  const m = location.hash.match(/^#log(file)?(?:=(.+))?$/);
  if (!m) return;
  if (m[1]) { $("log").hidden = false; showLogTab("file"); } else openLog(m[2] ? decodeURIComponent(m[2]) : null);
})();

refresh();
loadAlerts(false);
probeConfig();
setInterval(() => { refresh(); if (!$("alerts").hidden) loadAlerts(false); }, 15000);
</script>
</body>
</html>
"""
