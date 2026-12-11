"""
core/pipeline_db.py - persistent state for the Client Acquisition Pipeline (SQLite, stdlib only).

Deliberately ISOLATED from core/memory.py's alpha_memory.db (its own file, its own connection):
a bug here can never corrupt your chat history, notes, or screen-time data. Mirrors memory.py's
proven pattern exactly (one shared connection guarded by an RLock, WAL mode) since that pattern has
been stable in production - no new dependency (no SQLAlchemy) is needed for this.

Tables:
  leads           one row per business: discovery data, outreach state, reply, meeting
  pipeline_state  small key/value store for control flags (e.g. "outreach_paused") that must
                  survive a restart - a background scheduler picking it back up is the whole point
  pipeline_runs   a lightweight audit trail of each stage run, for the daily report and for
                  debugging ("why didn't lead_scraper run yesterday?")
"""
from __future__ import annotations

import logging
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional

log = logging.getLogger("alpha.pipeline")

from config.settings import LEADS_DB_PATH

DEFAULT_DB = LEADS_DB_PATH

STATUSES = ("NEW", "DRAFTED", "SENT", "REPLIED_INTERESTED", "REPLIED_NOT_INTERESTED",
            "MEETING_BOOKED", "FOLLOW_UP_NEEDED", "DO_NOT_CONTACT")

SCHEMA = """
CREATE TABLE IF NOT EXISTS leads (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    business_name TEXT NOT NULL,
    category      TEXT,
    location      TEXT,
    website       TEXT,
    email         TEXT UNIQUE COLLATE NOCASE,
    niche         TEXT,                              -- 'ai_agents' | 'motion_graphics'
    summary       TEXT,                              -- scraped description of the business
    status        TEXT NOT NULL DEFAULT 'NEW',
    source        TEXT,                              -- e.g. 'hotfrog'
    draft_subject TEXT,
    draft_body    TEXT,
    sent_at       REAL,
    reply_text    TEXT,
    reply_intent  TEXT,                              -- INTERESTED | NOT_INTERESTED | OUT_OF_OFFICE
    demand        TEXT,                              -- extracted client need, e.g. "30s SaaS promo video"
    meeting_time  REAL,                              -- epoch seconds, already resolved to Asia/Karachi
    meet_link     TEXT,
    created_at    REAL NOT NULL,
    updated_at    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_leads_status ON leads(status);
CREATE INDEX IF NOT EXISTS idx_leads_email ON leads(email);
CREATE INDEX IF NOT EXISTS idx_leads_website ON leads(website);

CREATE TABLE IF NOT EXISTS pipeline_state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pipeline_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    stage       TEXT NOT NULL,                       -- 'scrape' | 'outreach' | 'sync' | 'report'
    status      TEXT NOT NULL,                       -- 'running' | 'done' | 'failed'
    detail      TEXT,
    started_at  REAL NOT NULL,
    finished_at REAL
);
CREATE INDEX IF NOT EXISTS idx_runs_stage ON pipeline_runs(stage, started_at);
"""


class PipelineDB:
    def __init__(self, db_path: Path | str = DEFAULT_DB):
        self.db_path = str(db_path)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=10)
        self._conn.row_factory = sqlite3.Row
        try:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
        except sqlite3.Error:
            log.warning("Could not enable WAL mode; continuing with defaults.")
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    # ------------------------------------------------------------------ core
    def _exec(self, sql: str, params: tuple = (), fetch: bool = False):
        with self._lock:
            try:
                cur = self._conn.execute(sql, params)
                rows = cur.fetchall() if fetch else None
                self._conn.commit()
                return rows if fetch else cur.lastrowid
            except sqlite3.Error:
                log.exception("SQLite error for: %s", sql)
                try:
                    self._conn.rollback()
                except sqlite3.Error:
                    pass
                raise

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.commit()
                self._conn.close()
            except sqlite3.Error:
                pass

    # ----------------------------------------------------------------- leads
    def lead_exists(self, email: str = "", website: str = "") -> bool:
        """Deduplication check - called BEFORE saving a newly scraped lead."""
        if email:
            rows = self._exec("SELECT 1 FROM leads WHERE email = ?", (email.strip(),), fetch=True)
            if rows:
                return True
        if website:
            rows = self._exec("SELECT 1 FROM leads WHERE website = ?", (website.strip(),), fetch=True)
            if rows:
                return True
        return False

    def add_lead(self, business_name: str, niche: str, category: str = "", location: str = "",
                website: str = "", email: str = "", summary: str = "", source: str = "") -> Optional[int]:
        """Returns the new lead's id, or None if it's a duplicate (already in the DB)."""
        if self.lead_exists(email=email, website=website):
            return None
        now = time.time()
        try:
            return self._exec(
                """INSERT INTO leads (business_name, category, location, website, email, niche, summary,
                                     status, source, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?, 'NEW', ?, ?, ?)""",
                (business_name.strip(), category.strip(), location.strip(), website.strip(),
                 (email or "").strip().lower(), niche, summary.strip(), source, now, now))
        except sqlite3.IntegrityError:          # a race against another writer hit the UNIQUE email
            return None

    def set_status(self, lead_id: int, status: str, **fields) -> None:
        if status not in STATUSES:
            raise ValueError(f"Unknown status: {status}")
        sets = ["status = ?", "updated_at = ?"]
        params: List[object] = [status, time.time()]
        for col in ("draft_subject", "draft_body", "sent_at", "reply_text", "reply_intent",
                   "demand", "meeting_time", "meet_link"):
            if col in fields:
                sets.append(f"{col} = ?")
                params.append(fields[col])
        params.append(lead_id)
        self._exec(f"UPDATE leads SET {', '.join(sets)} WHERE id = ?", tuple(params))

    def get_lead(self, lead_id: int) -> Optional[Dict]:
        rows = self._exec("SELECT * FROM leads WHERE id = ?", (lead_id,), fetch=True)
        return dict(rows[0]) if rows else None

    def leads_by_status(self, status: str, limit: int = 50) -> List[Dict]:
        rows = self._exec("SELECT * FROM leads WHERE status = ? ORDER BY updated_at DESC LIMIT ?",
                          (status, int(limit)), fetch=True)
        return [dict(r) for r in rows]

    def today_sent_count(self) -> int:
        """Used by outreach_manager to enforce the daily send limit."""
        start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        rows = self._exec("SELECT COUNT(*) AS n FROM leads WHERE sent_at >= ?", (start,), fetch=True)
        return int(rows[0]["n"]) if rows else 0

    def daily_summary(self, day: Optional[str] = None) -> Dict:
        """For daily_reporter: sends by niche, replies, demands, meetings - for one calendar day (local time)."""
        d = day or datetime.now().strftime("%Y-%m-%d")
        start = datetime.strptime(d, "%Y-%m-%d").timestamp()
        end = start + 86400
        sent = self._exec("SELECT niche, COUNT(*) AS n FROM leads WHERE sent_at BETWEEN ? AND ? GROUP BY niche",
                          (start, end), fetch=True)
        replies = self._exec(
            "SELECT business_name, reply_intent, demand FROM leads WHERE updated_at BETWEEN ? AND ? "
            "AND reply_intent IS NOT NULL", (start, end), fetch=True)
        meetings = self._exec(
            "SELECT business_name, meeting_time, meet_link FROM leads WHERE meeting_time BETWEEN ? AND ?"
            " ORDER BY meeting_time", (start, end + 30 * 86400), fetch=True)  # meetings booked for the near future
        return {
            "sent_by_niche": {r["niche"] or "unspecified": r["n"] for r in sent},
            "sent_total": sum(r["n"] for r in sent),
            "replies": [dict(r) for r in replies],
            "meetings": [dict(r) for r in meetings],
        }

    # ---------------------------------------------------------- control flags
    def get_state(self, key: str, default: str = "") -> str:
        rows = self._exec("SELECT value FROM pipeline_state WHERE key = ?", (key,), fetch=True)
        return rows[0]["value"] if rows else default

    def set_state(self, key: str, value: str) -> None:
        self._exec("INSERT INTO pipeline_state (key, value) VALUES (?, ?) "
                  "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, str(value)))

    def is_paused(self, stage: str) -> bool:
        return self.get_state(f"{stage}_paused", "0") == "1"

    def set_paused(self, stage: str, paused: bool) -> None:
        self.set_state(f"{stage}_paused", "1" if paused else "0")

    # ------------------------------------------------------------------ runs
    def run_start(self, stage: str) -> int:
        return self._exec("INSERT INTO pipeline_runs (stage, status, started_at) VALUES (?, 'running', ?)",
                          (stage, time.time()))

    def run_finish(self, run_id: int, status: str, detail: str = "") -> None:
        self._exec("UPDATE pipeline_runs SET status = ?, detail = ?, finished_at = ? WHERE id = ?",
                  (status, detail[:2000], time.time(), run_id))

    def last_run(self, stage: str) -> Optional[Dict]:
        rows = self._exec("SELECT * FROM pipeline_runs WHERE stage = ? ORDER BY started_at DESC LIMIT 1",
                          (stage,), fetch=True)
        return dict(rows[0]) if rows else None