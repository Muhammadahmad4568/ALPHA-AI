"""
tools/pipeline_scheduler.py - runs the pipeline in the background while Alpha is open.

One daemon thread ticks every 30 s and does (each step guarded, one failure never stops the others):
  sync     every PIPELINE_SYNC_MINUTES (15): read replies, update leads, book/propose meetings
  draft    writes drafts for NEW leads until DRAFTED reaches the daily limit (backs off 10 min on API errors)
  send     one email at a time: needs approval in SAFE_MODE, respects daily limit, sending hours, pause flag,
           and a random 10-15 min gap that survives restarts (stored in pipeline_state)
  report   once a day at PIPELINE_REPORT_TIME
Finding leads (find_leads) is never automatic: it opens a browser, so it always asks you first.

Start it from core/assistant.py (see the 2-line patch). Also provides pipeline_status / pipeline_control tools.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Optional

from config.settings import env_bool, env_float
from core.registry import tool
from tools import outreach_manager as om
from tools import workspace_sync as ws
from tools.daily_reporter import send_report
from tools.pipeline_common import (daily_limit, fmt_when, get_db, now_local, safe_mode, send_gap_seconds,
                                   status_counts)

log = logging.getLogger("alpha.scheduler")
A = "Client Acquisition"
STAGES = ("scrape", "outreach", "sync", "report")


class PipelineScheduler(threading.Thread):
    def __init__(self, notify: Optional[Callable[[str], None]] = None, tick: float = 30.0):
        super().__init__(name="PipelineScheduler", daemon=True)
        self.notify = notify or (lambda s: None)
        self.tick_s = tick
        self._halt = threading.Event()
        self._last_sync = 0.0
        self._draft_backoff = 0.0

    def stop(self) -> None:
        self._halt.set()

    def run(self) -> None:
        log.info("Pipeline scheduler started (safe mode: %s)", safe_mode())
        while not self._halt.wait(self.tick_s):
            if not env_bool("PIPELINE_ENABLED", True):
                continue
            db = get_db()
            for step in (self._sync, self._draft, self._send, self._report):
                try:
                    step(db)
                except Exception:
                    log.exception("Scheduler step %s failed", step.__name__)

    # ------------------------------------------------------------------ steps
    def _sync(self, db) -> None:
        if db.is_paused("sync") or time.time() - self._last_sync < env_float("PIPELINE_SYNC_MINUTES", 15) * 60:
            return
        self._last_sync = time.time()
        if not any(db.leads_by_status(s, 1) for s in ws.WATCHED):
            return
        run = db.run_start("sync")
        try:
            notes = ws.sync_all(db, self.notify)
            db.run_finish(run, "done", f"{len(notes)} update(s)")
        except Exception as exc:
            db.run_finish(run, "failed", str(exc))
            raise

    def _draft(self, db) -> None:
        if db.is_paused("outreach") or time.time() < self._draft_backoff:
            return
        if len(db.leads_by_status("DRAFTED", 200)) >= daily_limit():
            return
        drafted, errors = om.draft_new(db, limit=1)
        if errors:
            self._draft_backoff = time.time() + 600
            log.warning("Drafting problem: %s", errors[0])
        elif drafted:
            self.notify("A new outreach draft is ready. Say 'review drafts'.")

    def _send(self, db) -> None:
        now = time.time()
        if now < float(db.get_state("next_send_at", "0") or 0):
            return
        ok, _ = om.can_send_now(db)
        lead = om.next_sendable(db) if ok else None
        if not lead:
            return
        run = db.run_start("outreach")
        try:
            msg = om.send_lead(db, lead)
        except Exception as exc:
            db.run_finish(run, "failed", str(exc))
            db.set_state("next_send_at", str(now + 600))            # don't retry a failing send every 30 s
            log.warning("Send failed for lead %s: %s", lead["id"], exc)
            return
        db.run_finish(run, "done", msg)
        db.set_state("next_send_at", str(now + send_gap_seconds()))
        self.notify(msg)

    def _report(self, db) -> None:
        try:
            hh, mm = (int(x) for x in __import__("os").environ.get("PIPELINE_REPORT_TIME", "21:00").split(":"))
        except ValueError:
            hh, mm = 21, 0
        n = now_local()
        today = n.strftime("%Y-%m-%d")
        if (n.hour, n.minute) < (hh, mm) or db.get_state("last_report_day") == today:
            return
        db.set_state("last_report_day", today)                       # one attempt per day, success or not
        run = db.run_start("report")
        try:
            db.run_finish(run, "done", send_report(db))
            self.notify("Daily client-acquisition report emailed.")
        except Exception as exc:
            db.run_finish(run, "failed", str(exc))
            raise


_sched: Optional[PipelineScheduler] = None


def start_scheduler(notify: Optional[Callable[[str], None]] = None) -> PipelineScheduler:
    global _sched
    if _sched is None or not _sched.is_alive():
        _sched = PipelineScheduler(notify)
        _sched.start()
    return _sched


# --------------------------------------------------------------------------- tools
@tool("pipeline_status", "Show the client-acquisition pipeline status: leads per stage, drafts waiting, emails sent "
      "today, mode and pause flags.", agent=A, fast=True, title=lambda a: "Pipeline status")
def pipeline_status(ctx) -> str:
    db = get_db()
    c = status_counts(db)
    paused = [s for s in STAGES if db.is_paused(s)]
    nxt = float(db.get_state("next_send_at", "0") or 0)
    return (f"{sum(c.values())} leads: " + (", ".join(f"{k} {v}" for k, v in sorted(c.items())) or "none") + ". "
            f"Sent today {db.today_sent_count()} of {daily_limit()}. "
            f"Mode: {'safe, approval required' if safe_mode() else 'automatic'}. "
            f"Paused: {', '.join(paused) or 'nothing'}."
            + (f" Next email at {fmt_when(nxt)}." if nxt > time.time() else ""))


@tool("pipeline_control", "Pause or resume a pipeline stage: scrape, outreach, sync or report.",
      params={"action": {"type": "string", "enum": ["pause", "resume"]},
              "stage": {"type": "string", "enum": list(STAGES)}},
      required=["action", "stage"], agent=A, title=lambda a: f"{a.get('action', '')} {a.get('stage', '')}")
def pipeline_control(ctx, action: str, stage: str) -> str:
    get_db().set_paused(stage, action == "pause")
    return f"The {stage} stage is {'paused' if action == 'pause' else 'running'}."