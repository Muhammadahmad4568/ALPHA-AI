"""
tools/daily_reporter.py - Stage 4: one daily summary email (and spoken summary) of what the pipeline did.

Contents: emails sent by niche, replies (with the client's need), meetings booked, pipeline counts by status,
what needs your attention (drafts to approve, follow-ups), current mode, and the last run of each stage.
Sent to PIPELINE_REPORT_TO, or to your own Gmail account when that is blank.
"""
from __future__ import annotations

import logging
import os
import time
from datetime import datetime
from typing import Tuple

from core.registry import tool
from tools.pipeline_common import (daily_limit, fmt_when, get_db, my_address, now_local, safe_mode, send_mail,
                                   status_counts, tz)

log = logging.getLogger("alpha.report")
A = "Client Acquisition"


def build_report(db, day: str = "") -> Tuple[str, str, str]:
    """Returns (subject, full text, one-line spoken summary)."""
    d = day or now_local().strftime("%Y-%m-%d")
    s = db.daily_summary(d)
    counts = status_counts(db)
    nice = datetime.strptime(d, "%Y-%m-%d").strftime("%a %d %b %Y")
    booked_today = [m for m in s["meetings"]]
    by_niche = ", ".join(f"{k} {v}" for k, v in s["sent_by_niche"].items()) or "none"
    lines = [f"Client acquisition report - {nice}", "",
             f"Emails sent: {s['sent_total']} ({by_niche}) | daily limit {daily_limit()}",
             f"Replies: {len(s['replies'])}"]
    for r in s["replies"]:
        lines.append(f"  - {r['business_name']}: {r['reply_intent']}" + (f" - {r['demand']}" if r["demand"] else ""))
    lines.append(f"Meetings: {len(booked_today)}")
    for m in booked_today:
        lines.append(f"  - {m['business_name']}: {fmt_when(m['meeting_time'])}" + (f" - {m['meet_link']}" if m["meet_link"] else ""))
    lines += ["", "Pipeline: " + (", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "empty"),
              "Needs your attention: "
              f"{counts.get('DRAFTED', 0)} draft(s) to review/approve, {counts.get('FOLLOW_UP_NEEDED', 0)} follow-up(s), "
              f"{counts.get('REPLIED_INTERESTED', 0)} interested lead(s) without a meeting",
              "Mode: " + ("SAFE (only approved drafts are sent)" if safe_mode() else "AUTO (drafts are sent automatically)")
              + (" | outreach PAUSED" if db.is_paused("outreach") else "")]
    runs = []
    for stage in ("scrape", "outreach", "sync", "report"):
        r = db.last_run(stage)
        if r:
            runs.append(f"{stage}: {r['status']} {fmt_when(r['started_at'])}")
    if runs:
        lines.append("Last runs: " + " | ".join(runs))
    spoken = (f"{s['sent_total']} emails sent, {len(s['replies'])} replies, {len(booked_today)} meeting(s). "
              f"{counts.get('DRAFTED', 0)} drafts are waiting for you.")
    return f"Alpha report {d}: {s['sent_total']} sent, {len(s['replies'])} replies", "\n".join(lines), spoken


def send_report(db) -> str:
    subject, text, spoken = build_report(db)
    to = os.environ.get("PIPELINE_REPORT_TO", "").strip() or my_address()
    send_mail(to, subject, text)
    db.set_state("last_report_day", now_local().strftime("%Y-%m-%d"))
    return spoken


@tool("daily_report", "Summarise today's client-acquisition results: emails sent, replies, meetings, what needs "
      "attention. Optionally email the report to yourself.",
      params={"email_it": {"type": "boolean", "description": "Also send the full report by email"},
              "day": {"type": "string", "description": "YYYY-MM-DD, default today"}},
      required=[], agent=A, title=lambda a: "Building the daily report")
def daily_report(ctx, email_it: bool = False, day: str = "") -> str:
    db = get_db()
    ctx.step("Collecting today's numbers")
    run = db.run_start("report")
    try:
        _, text, spoken = build_report(db, day)
        if email_it:
            ctx.step("Emailing the report")
            send_report(db)
    except Exception as exc:
        db.run_finish(run, "failed", str(exc))
        return f"I couldn't build the report: {exc}"
    db.run_finish(run, "done")
    return spoken + "\n\n" + text