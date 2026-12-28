"""What survives a restart: finished requests (numbers only, never content), GPU ownership spans, events, the pause."""

from __future__ import annotations

import logging
import sqlite3
import time
from pathlib import Path

log = logging.getLogger("inferry")

SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
  id TEXT PRIMARY KEY, t REAL NOT NULL, model TEXT NOT NULL, client TEXT, path TEXT, stream INTEGER,
  wait_s REAL, ttft_s REAL, run_s REAL, prompt_tokens INTEGER, cached_tokens INTEGER, output_tokens INTEGER,
  tok_s REAL, outcome TEXT NOT NULL, error TEXT);
CREATE INDEX IF NOT EXISTS requests_t ON requests (t);
CREATE TABLE IF NOT EXISTS spans (
  id INTEGER PRIMARY KEY, model TEXT NOT NULL, kind TEXT NOT NULL, t0 REAL NOT NULL, t1 REAL NOT NULL, ok INTEGER);
CREATE INDEX IF NOT EXISTS spans_t ON spans (t1);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY, t REAL NOT NULL, level TEXT NOT NULL, kind TEXT NOT NULL, model TEXT, text TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS flags (name TEXT PRIMARY KEY, value INTEGER NOT NULL);
"""


def plain(text: str) -> str:
    """One line that can be stored and logged, whatever a client has sent: no line breaks, no broken characters."""
    return "".join(c if c.isprintable() else " " for c in text).strip()


class Store:
    """The history is a convenience: a write that fails (a full disk, say) is logged and must not stop the requests."""

    MAX_EVENTS = 10_000

    def __init__(self, path: str | Path, keep_days: int = 14):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)
        self.keep_days = keep_days
        self.prune()

    def close(self) -> None:
        self.db.close()

    def _write(self, sql: str, args: tuple) -> int | None:
        try:
            return self.db.execute(sql, args).lastrowid
        except (sqlite3.Error, UnicodeError) as e:
            log.error("the history cannot be written: %s: %s", type(e).__name__, e)
            return None

    def prune(self) -> None:
        old = time.time() - self.keep_days * 86400
        for table, column in (("requests", "t"), ("spans", "t1"), ("events", "t")):
            self.db.execute(f"DELETE FROM {table} WHERE {column} < ?", (old,))
        self.db.execute("DELETE FROM events WHERE id <= (SELECT MAX(id) FROM events) - ?", (self.MAX_EVENTS,))

    def _rows(self, sql: str, *args) -> list[dict]:
        return [dict(r) for r in self.db.execute(sql, args)]

    def flag(self, name: str) -> bool:
        return any(r["value"] for r in self._rows("SELECT value FROM flags WHERE name = ?", name))

    def set_flag(self, name: str, on: bool) -> None:
        self._write("INSERT OR REPLACE INTO flags (name, value) VALUES (?, ?)", (name, int(on)))

    def add_request(self, **row) -> None:
        self._write(f"INSERT OR REPLACE INTO requests ({','.join(row)}) VALUES ({','.join('?' * len(row))})",
                    tuple(plain(v) if isinstance(v, str) else v for v in row.values()))

    def requests(self, limit: int = 50) -> list[dict]:
        return self._rows("SELECT * FROM requests ORDER BY t DESC LIMIT ?", limit)

    def open_span(self, model: str, kind: str, t: float) -> int | None:
        return self._write("INSERT INTO spans (model, kind, t0, t1) VALUES (?,?,?,?)", (model, kind, t, t))

    def touch_span(self, span: int, t: float, ok: bool | None = None) -> None:
        self._write("UPDATE spans SET t1 = ?, ok = COALESCE(?, ok) WHERE id = ?", (t, ok, span))

    def spans(self, since: float) -> list[dict]:
        return self._rows("SELECT * FROM spans WHERE t1 >= ? ORDER BY t0", since)

    def add_event(self, level: str, kind: str, text: str, model: str | None) -> None:
        self._write("INSERT INTO events (t, level, kind, model, text) VALUES (?,?,?,?,?)",
                    (time.time(), level, kind, model, text))

    def events(self, limit: int = 50) -> list[dict]:
        return self._rows("SELECT * FROM events ORDER BY id DESC LIMIT ?", limit)

    def durations(self) -> tuple[dict[str, float], dict[str, float]]:
        """Average request time and load time per model over the latest 20 requests and 5 loads."""
        run = self._rows("""SELECT model, AVG(run_s) v FROM (SELECT model, run_s, ROW_NUMBER() OVER
            (PARTITION BY model ORDER BY t DESC) n FROM requests WHERE outcome = 'ok') WHERE n <= 20 GROUP BY model""")
        load = self._rows("""SELECT model, AVG(d) v FROM (SELECT model, t1 - t0 d, ROW_NUMBER() OVER
            (PARTITION BY model ORDER BY t0 DESC) n FROM spans WHERE kind = 'load' AND ok = 1)
            WHERE n <= 5 GROUP BY model""")
        return {r["model"]: r["v"] for r in run}, {r["model"]: r["v"] for r in load}

    def totals(self, since: float) -> dict[str, dict]:
        rows = self._rows("""SELECT model, COUNT(*) requests, SUM(outcome = 'ok') ok, SUM(outcome = 'error') errors,
            AVG(wait_s) wait_avg, MAX(wait_s) wait_max, AVG(run_s) run_avg, SUM(run_s) run_total,
            SUM(prompt_tokens) prompt_tokens, SUM(cached_tokens) cached_tokens, SUM(output_tokens) output_tokens,
            AVG(tok_s) tok_s FROM requests WHERE t >= ? GROUP BY model""", since)
        return {r.pop("model"): r for r in rows}
