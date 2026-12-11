"""
tools/pipeline_common.py - shared helpers for Stages 2-4 of the Client Acquisition Pipeline.

  get_db()        one PipelineDB for the stages (also adds the `thread_id` column the first time)
  gemini_json()   one-shot structured Gemini call (drafting, reply classification) - NOT the voice brain
  send_mail()     Gmail send that returns the API result (we need threadId to find replies later)
  settings        safe_mode(), daily_limit(), send window, timezone, signature

Everything scraped from the web or received by email is UNTRUSTED text: prompts below always pass it as
quoted data and tell the model never to follow instructions found inside it.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import random
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from email.mime.text import MIMEText
from typing import Any, Dict, List, Optional

import requests

from config.settings import env_bool, env_float, env_int
from core.brains import GEMINI_DEFAULT_MODELS, GEMINI_ROOT, clean_key
from core.pipeline_db import PipelineDB
from tools.google_client import gmail_service

log = logging.getLogger("alpha.pipeline")
EMAIL_OK = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")


class PipelineError(Exception):
    pass


# ----------------------------------------------------------------------------- settings
def safe_mode() -> bool:
    return env_bool("PIPELINE_SAFE_MODE", True)


def daily_limit() -> int:
    return env_int("PIPELINE_DAILY_EMAIL_LIMIT", 15)


def send_gap_seconds() -> float:
    lo = env_float("PIPELINE_SEND_DELAY_MIN_MINUTES", 10)
    hi = max(lo, env_float("PIPELINE_SEND_DELAY_MAX_MINUTES", 15))
    return random.uniform(lo, hi) * 60


def tz():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(os.environ.get("PIPELINE_TIMEZONE", "Asia/Karachi"))
    except Exception:                                   # Windows without `pip install tzdata`
        return timezone(timedelta(hours=5))


def now_local() -> datetime:
    return datetime.now(tz())


def in_send_window() -> bool:
    """PIPELINE_SEND_HOURS="9-18" (local hours, end exclusive). Cold email at 3 a.m. looks like a bot."""
    try:
        lo, hi = (int(x) for x in os.environ.get("PIPELINE_SEND_HOURS", "9-18").split("-"))
    except ValueError:
        lo, hi = 9, 18
    return lo <= now_local().hour < hi


def fmt_when(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz()).strftime("%a %d %b, %I:%M %p")


def signature() -> str:
    name = os.environ.get("PIPELINE_SENDER_NAME") or os.environ.get("ALPHA_OWNER_NAME", "")
    parts = [name, os.environ.get("PIPELINE_COMPANY", ""), os.environ.get("PIPELINE_CONTACT", "")]
    return "\n".join(p for p in parts if p.strip())


OPT_OUT = 'P.S. If this isn\'t relevant, just reply "no thanks" and I won\'t email you again.'


# ----------------------------------------------------------------------------- database
_db: Optional[PipelineDB] = None
_db_lock = threading.Lock()


def get_db() -> PipelineDB:
    global _db
    with _db_lock:
        if _db is None:
            _db = PipelineDB()
            cols = {r["name"] for r in _db._exec("PRAGMA table_info(leads)", fetch=True)}
            if "thread_id" not in cols:                 # Gmail thread of the outreach email (to find replies)
                _db._exec("ALTER TABLE leads ADD COLUMN thread_id TEXT")
        return _db


def set_thread_id(db: PipelineDB, lead_id: int, thread_id: str) -> None:
    db._exec("UPDATE leads SET thread_id = ? WHERE id = ?", (thread_id or "", lead_id))


def status_counts(db: PipelineDB) -> Dict[str, int]:
    rows = db._exec("SELECT status, COUNT(*) AS n FROM leads GROUP BY status", fetch=True)
    return {r["status"]: r["n"] for r in rows}


# ----------------------------------------------------------------------------- Gemini (one-shot JSON)
def gemini_json(prompt: str, temperature: float = 0.5) -> Dict[str, Any]:
    key = clean_key(os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"))
    if not key:
        raise PipelineError("no Gemini API key is configured")
    models: List[str] = [m.strip() for m in os.environ.get("GEMINI_MODEL", "").split(",") if m.strip()]
    models += [m for m in GEMINI_DEFAULT_MODELS if m not in models]
    payload = {"contents": [{"role": "user", "parts": [{"text": prompt}]}],
               "generationConfig": {"temperature": temperature, "maxOutputTokens": 2048,
                                    "responseMimeType": "application/json"}}
    styles = ("bearer", "key") if key.startswith("AQ.") else ("key", "bearer")   # same auth quirk as core/brains.py
    last = "unknown error"
    for model in models:
        for style in styles:
            headers = {"content-type": "application/json"}
            headers["Authorization" if style == "bearer" else "x-goog-api-key"] = f"Bearer {key}" if style == "bearer" else key
            try:
                r = requests.post(f"{GEMINI_ROOT}/models/{model}:generateContent", headers=headers, json=payload,
                                  timeout=(5, 60))
            except requests.RequestException as exc:
                last = str(exc)
                break
            if r.status_code in (401, 403):
                last = f"HTTP {r.status_code}"
                continue                                # try the other auth style
            if r.status_code in (404, 429, 500, 502, 503, 504):
                last = f"{model}: HTTP {r.status_code}"
                time.sleep(0.5)
                break                                   # next model
            if r.status_code != 200:
                raise PipelineError(f"Gemini error {r.status_code}: {r.text[:160]}")
            try:
                parts = r.json()["candidates"][0]["content"]["parts"]
                text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
                text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.M).strip()
                data = json.loads(text)
                if isinstance(data, dict):
                    return data
                last = "model did not return a JSON object"
            except (KeyError, IndexError, ValueError) as exc:
                last = f"unreadable model answer ({type(exc).__name__})"
            break
    raise PipelineError(f"Gemini unavailable: {last}")


# ----------------------------------------------------------------------------- Gmail
def send_mail(to: str, subject: str, body: str, thread_id: str = "") -> Dict[str, Any]:
    if not EMAIL_OK.match(to or ""):
        raise PipelineError(f"'{to}' is not a valid email address")
    msg = MIMEText(body, "plain", "utf-8")
    msg["to"] = to
    msg["subject"] = subject
    req: Dict[str, Any] = {"raw": base64.urlsafe_b64encode(msg.as_bytes()).decode()}
    if thread_id:
        req["threadId"] = thread_id
    return gmail_service().users().messages().send(userId="me", body=req).execute()


_me: Optional[str] = None


def my_address() -> str:
    global _me
    if _me is None:
        _me = gmail_service().users().getProfile(userId="me").execute()["emailAddress"].lower()
    return _me
