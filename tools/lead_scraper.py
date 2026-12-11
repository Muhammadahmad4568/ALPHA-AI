"""
tools/lead_scraper.py - Stage 1: Lead Discovery & Enrichment Engine (multi-source).

SOURCES (choose with the `sources` argument or PIPELINE_LEAD_SOURCES in .env; default = all six):
    hotfrog, yellowpages, superpages, manta, bbb   business directories, read with a real browser
    web                                            web search (Tavily) for company websites directly

WHO IT SEARCHES FOR: businesses that BUY your service (marketing agencies, real-estate agencies, software
companies, online stores ...), not other motion-graphics / AI providers. Each run rotates through the buyer
segments in SEGMENTS (or pass `segment`, e.g. "real estate agency") and each source gets a different one.

PIPELINE per run
  Phase 1  one browser session: collect listings from every directory + web results, interleave the sources
           round-robin (so one blocked site can't starve the run), resolve each listing to the business's own site.
  Phase 2  visit each business site (contact/about/home) -> contact email + short summary -> save the lead.
           Duplicates (by email or website) are skipped; no email = not saved.

HONEST LIMITS
  * Directory pages and their HTML change, and several (Yellow Pages, Manta, BBB) run bot protection that can
    show a block page. A blocked source is reported ("blocked") and the run continues with the others; it never
    fails the whole search. The `web` source uses the Tavily API and is the most reliable one.
  * None of these directory patterns are live-verified from the build environment. Read the per-source line in
    the answer and data/alpha.log ("Lead source ...") to see what each site really returned.
  * Directories' terms restrict automated scraping. Keep counts small, personal use only. Freelancing
    marketplaces (Upwork, Fiverr ...) are deliberately NOT sources: they list your competitors, hide client
    contact details and forbid scraping.
"""
from __future__ import annotations

import logging
import os
import random
import re
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote_plus, urljoin, urlparse

from bs4 import BeautifulSoup

from core.pipeline_db import PipelineDB, STATUSES
from core.registry import tool
from tools.web_reader import UA, WebError, WebReader

log = logging.getLogger("alpha.leads")

# --------------------------------------------------------------------------- configuration
SEGMENTS = {
    "motion_graphics": ["marketing agency", "real estate agency", "software company", "online store",
                        "fitness studio", "education academy"],
    "ai_agents": ["real estate agency", "dental clinic", "logistics company", "accounting firm",
                  "recruitment agency", "online store", "marketing agency"],
}
DIRECTORIES: Dict[str, dict] = {
    "hotfrog": {"url": "https://www.hotfrog.com/search/{loc_slug}/{term_slug}", "profile": r"/company/",
                "base": "https://www.hotfrog.com"},
    "yellowpages": {"url": "https://www.yellowpages.com/search?search_terms={term}&geo_location_terms={loc}",
                    "profile": r"/mip/", "base": "https://www.yellowpages.com"},
    "superpages": {"url": "https://www.superpages.com/search?search_terms={term}&geo_location_terms={loc}",
                   "profile": r"/bp/", "base": "https://www.superpages.com"},
    "manta": {"url": "https://www.manta.com/search?search_source=nav&search={term}&context=unknown&search_location={loc}",
              "profile": r"/c/", "base": "https://www.manta.com"},
    "bbb": {"url": "https://www.bbb.org/search?find_country=USA&find_text={term}&find_loc={loc}",
            "profile": r"/profile/", "base": "https://www.bbb.org"},
}
ALL_SOURCES = list(DIRECTORIES) + ["web"]
CONTACT_PATHS = ("/contact", "/contact-us", "/about", "/about-us", "")
EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
_GENERIC_PREFIXES = ("noreply", "no-reply", "donotreply", "webmaster", "postmaster", "info@example")
BLOCK_TITLE = re.compile(r"access denied|just a moment|attention required|captcha|verify you are|are you a (human|robot)|"
                         r"forbidden|unusual traffic|blocked", re.I)
# sites that are never a business's "own website" (entries ending in "." match any TLD, e.g. google.com)
SKIP_DOMAINS = ("facebook.com", "instagram.com", "twitter.com", "x.com", "linkedin.com", "youtube.com", "tiktok.com",
                "pinterest.com", "google.", "apple.com", "yelp.com", "yellowpages.com", "superpages.com", "manta.com",
                "bbb.org", "hotfrog.com", "mapquest.com", "wikipedia.org", "reddit.com", "amazon.", "ebay.com",
                "doubleclick.net", "googleapis.com", "gstatic.com", "cloudfront.net", "clutch.co", "upwork.com",
                "fiverr.com", "indeed.com", "glassdoor.com", "crunchbase.com", "forbes.com", "medium.com",
                "dnb.com", "zoominfo.com", "bloomberg.com", "tripadvisor.com", "trustpilot.com", "angi.com")
LISTICLE = re.compile(r"\b(best|top \d+|top|list of|directory|ranking|reviews?)\b", re.I)
GENERIC_LINK_TEXT = {"view profile", "website", "more info", "read more", "visit website", "see more", "claim", "map"}

_db: Optional[PipelineDB] = None
_web: Optional[WebReader] = None


def _get_db() -> PipelineDB:
    global _db
    if _db is None:
        _db = PipelineDB()
    return _db


def _get_web() -> WebReader:
    global _web
    if _web is None:
        _web = WebReader()
    return _web


def _on_db(svc) -> bool:
    return True


def _on_scrape(svc) -> bool:
    try:
        import playwright.sync_api  # noqa: F401
    except ImportError:
        return False
    return True


# --------------------------------------------------------------------------- helpers
def _slugify(text: str) -> str:
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", text.strip().lower())).strip("-")


def _domain(url: str) -> str:
    return urlparse(url).netloc.lower().replace("www.", "")


def _skippable(url: str) -> bool:
    d = _domain(url)
    if not d:
        return True
    for s in SKIP_DOMAINS:
        if s.endswith("."):
            if d.startswith(s) or ("." + s) in d:
                return True
        elif d == s or d.endswith("." + s):
            return True
    return False


def _launch_browser(pw):
    """Installed Edge -> Chrome -> Playwright's bundled Chromium."""
    last = ""
    for channel in dict.fromkeys([os.environ.get("WEB_BROWSER", "msedge"), "msedge", "chrome", None]):
        try:
            browser = pw.chromium.launch(channel=channel, headless=True)
            log.info("Lead scraper browser: %s", channel or "bundled chromium")
            return browser
        except Exception as exc:
            last = str(exc).splitlines()[0][:140]
            log.info("Browser channel %s unavailable: %s", channel, last)
    raise RuntimeError("no usable browser found. Install Microsoft Edge or Chrome, or run: "
                       f"python -m playwright install chromium ({last})")


def _first_external(html: str, own_domain: str) -> str:
    """The business's own website on a directory profile page ('Website' / 'Visit' links win)."""
    soup = BeautifulSoup(html, "html.parser")
    best, fallback = "", ""
    for a in soup.select('a[href^="http"]'):
        href = a.get("href", "")
        if _skippable(href) or _domain(href) == own_domain:
            continue
        label = a.get_text(" ", strip=True).lower()
        if "website" in label or "visit" in label:
            best = best or href
        fallback = fallback or href
    return best or fallback


# --------------------------------------------------------------------------- source: directories
def _directory_search(context, src: str, term: str, location: str, limit: int) -> Tuple[List[dict], str]:
    cfg = DIRECTORIES[src]
    url = cfg["url"].format(term=quote_plus(term), loc=quote_plus(location),
                            term_slug=_slugify(term), loc_slug=_slugify(location))
    page = context.new_page()
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(2000)
        html = page.content()
    except Exception as exc:
        return [], f"could not load ({str(exc).splitlines()[0][:60]})"
    finally:
        page.close()
    soup = BeautifulSoup(html, "html.parser")
    title = (soup.title.string if soup.title and soup.title.string else "").strip()[:80]
    log.info("Lead source %s: %s -> title %r, %d bytes", src, url, title, len(html))
    if BLOCK_TITLE.search(title):
        return [], f"blocked by the site (page title: '{title}')"
    prof, own = re.compile(cfg["profile"]), _domain(cfg["base"])
    out, seen = [], set()
    for a in soup.select("a[href]"):
        href = a.get("href", "")
        if not prof.search(href):
            continue
        full = urljoin(cfg["base"], href)
        name = a.get_text(" ", strip=True)
        if _domain(full) != own or full in seen or len(name) < 3 or name.lower() in GENERIC_LINK_TEXT:
            continue
        seen.add(full)
        out.append({"name": name[:80], "source": src, "profile_url": full, "website": ""})
        if len(out) >= limit:
            break
    return out, ("" if out else f"no listings recognised (page title: '{title or 'none'}')")


def _resolve_site(web: WebReader, context, cand: dict) -> str:
    """Directory profile -> the business's own website. Static fetch first, then the real browser."""
    own = _domain(cand["profile_url"])
    try:
        html, _ = web.fetch_static(cand["profile_url"])
        site = _first_external(html, own)
        if site:
            return site
    except WebError:
        pass
    page = context.new_page()
    try:
        page.goto(cand["profile_url"], wait_until="domcontentloaded", timeout=20000)
        page.wait_for_timeout(1000)
        return _first_external(page.content(), own)
    except Exception:
        return ""
    finally:
        page.close()


# --------------------------------------------------------------------------- source: web search (Tavily)
def _web_search(web: WebReader, term: str, location: str, limit: int) -> Tuple[List[dict], str]:
    out, seen = [], set()
    for query in (f"{term} in {location}", f"{term} {location} contact us"):
        try:
            hits = web.search(query, n=10)
        except WebError as exc:
            return out, f"search failed ({exc})"
        for h in hits:
            if _skippable(h.url) or LISTICLE.search(h.title or ""):
                continue
            p = urlparse(h.url)
            root = f"{p.scheme}://{p.netloc}"
            if _domain(root) in seen:
                continue
            seen.add(_domain(root))
            name = re.split(r"\s[|\-\u2013\u2014:]\s", h.title or _domain(root))[0].strip()[:80] or _domain(root)
            out.append({"name": name, "source": "web", "profile_url": "", "website": root})
            if len(out) >= limit:
                return out, ""
    return out, ("" if out else "no usable results")


# --------------------------------------------------------------------------- phase 1: gather
def _gather(niche: str, location: str, count: int, sources: List[str], segment: str, step) -> Tuple[List[dict], List[str]]:
    from playwright.sync_api import sync_playwright

    web = _get_web()
    segs = SEGMENTS.get(niche, ["small business"])
    offset = random.randrange(len(segs))
    per_source = max(4, count)
    result: List[dict] = []
    notes: List[str] = []

    def collect(context) -> None:
        pools: Dict[str, List[dict]] = {}
        for i, src in enumerate(sources):
            term = segment or segs[(offset + i) % len(segs)]
            step(f"Searching {src} for '{term}' in {location}")
            try:
                if src == "web":
                    found, note = _web_search(web, term, location, per_source)
                else:
                    found, note = _directory_search(context, src, term, location, per_source)
            except Exception as exc:
                found, note = [], f"error ({type(exc).__name__}: {str(exc)[:60]})"
            pools[src] = found
            notes.append(f"{src} ({term}): {len(found)} found" + (f" - {note}" if note else ""))
            log.info("Lead source %s: %d candidates %s", src, len(found), note)

        live = {k: list(v) for k, v in pools.items() if v}      # round-robin so no single source dominates
        while live and len(result) < count * 3:
            for k in list(live):
                result.append(live[k].pop(0))
                if not live[k]:
                    del live[k]
        for cand in result:                                     # directory profile -> business website
            if not cand["website"] and cand["profile_url"] and context is not None:
                step(f"Finding the website of {cand['name']}")
                cand["website"] = _resolve_site(web, context, cand)

    if any(s in DIRECTORIES for s in sources):
        with sync_playwright() as pw:
            browser = _launch_browser(pw)
            try:
                collect(browser.new_context(user_agent=UA, locale="en-US", viewport={"width": 1280, "height": 900}))
            finally:
                browser.close()
    else:
        collect(None)
    return result, notes


# --------------------------------------------------------------------------- phase 2: enrich
def _extract_contact(web: WebReader, website: str) -> Tuple[str, str]:
    """(email, summary). Empty email = business skipped (no reliable way to contact it)."""
    if not website:
        return "", ""
    try:
        base = web.validate_url(website)
    except WebError:
        return "", ""
    email, summary = "", ""
    for path in CONTACT_PATHS:
        url = urljoin(base, path) if path else base
        try:
            art = web.read(url)
        except WebError:
            continue
        if not summary:
            summary = art.text[:300]
        found = [m for m in EMAIL_RE.findall(art.text) if not any(m.lower().startswith(p) for p in _GENERIC_PREFIXES)]
        if found:
            email = found[0].lower()
            break
    return email, summary


def _parse_sources(raw: str) -> List[str]:
    raw = (raw or os.environ.get("PIPELINE_LEAD_SOURCES", "") or "all").lower()
    if raw.strip() in ("all", "*", ""):
        return list(ALL_SOURCES)
    picked = [s.strip() for s in raw.split(",") if s.strip() in ALL_SOURCES]
    return picked or list(ALL_SOURCES)


# --------------------------------------------------------------------------- tools
@tool("find_leads", "Find potential CLIENTS in a niche - 'ai_agents' (custom AI agents / workflow automation) or "
      "'motion_graphics' (motion graphics / video editing) - in a location, from several sources: Hotfrog, Yellow "
      "Pages, Superpages, Manta, BBB and a web search. It searches for businesses that would BUY the service "
      "(agencies, real-estate firms, software companies, stores...), visits each business's own website for a "
      "contact email and a short summary, and saves only new leads (duplicates skipped). It only FINDS leads; "
      "it never sends any email. Call it ONCE per request; if it fails, report the reason instead of retrying.",
      params={"niche": {"type": "string", "enum": ["ai_agents", "motion_graphics"]},
              "location": {"type": "string", "description": "City or state, e.g. 'california' or 'los angeles'"},
              "count": {"type": "integer", "minimum": 1, "maximum": 50, "description": "How many leads to find"},
              "sources": {"type": "string", "description": "Comma-separated subset of hotfrog,yellowpages,superpages,"
                                                           "manta,bbb,web - or 'all' (default)"},
              "segment": {"type": "string", "description": "Optional business type to target, e.g. 'real estate agency'"}},
      required=["niche", "location"], agent="Client Acquisition", available=_on_scrape, confirm=True,
      confirm_text=lambda a: f"Search {len(_parse_sources(a.get('sources', '')))} sources for {a.get('count', 10)} "
                             f"{a.get('niche', '')} leads in {a.get('location', '')}? Please say yes or no.",
      title=lambda a: f"Finding {a.get('niche', '')} leads in {a.get('location', '')}")
def find_leads(ctx, niche: str, location: str, count: int = 10, sources: str = "", segment: str = "") -> str:
    db, web = _get_db(), _get_web()
    srcs = _parse_sources(sources)
    run_id = db.run_start("scrape")
    try:
        candidates, notes = _gather(niche, location, int(count or 10), srcs, (segment or "").strip(), ctx.step)
    except Exception as exc:
        log.exception("Lead search failed")
        db.run_finish(run_id, "failed", str(exc))
        return f"I couldn't search for leads: {exc}"
    report = " | ".join(notes)
    if not candidates:
        db.run_finish(run_id, "done", "0 candidates: " + report)
        return (f"I couldn't find any {niche} leads in {location}. Per source: {report}. Try a city or state name, "
                "and check data/alpha.log for the 'Lead source' lines.")
    saved_by: Dict[str, int] = {}
    saved, checked = 0, 0
    for cand in candidates:
        if saved >= int(count or 10):
            break
        website = cand.get("website") or ""
        if not website or _skippable(website) or db.lead_exists(website=website):
            continue
        checked += 1
        ctx.step(f"Checking {cand['name']} ({cand['source']}) - {checked}/{len(candidates)}")
        email, summary = _extract_contact(web, website)
        if not email:
            continue
        lead_id = db.add_lead(business_name=cand["name"], niche=niche, category=segment or niche, location=location,
                              website=website, email=email, summary=summary, source=cand["source"])
        if lead_id:
            saved += 1
            saved_by[cand["source"]] = saved_by.get(cand["source"], 0) + 1
    db.run_finish(run_id, "done", f"saved {saved} of {checked} checked | {report}")
    by = ", ".join(f"{k} {v}" for k, v in saved_by.items()) or "none"
    return (f"Saved {saved} new {niche} lead(s) in {location} (by source: {by}). Checked {checked} businesses; "
            f"duplicates and sites with no findable email were skipped. Sources: {report}. "
            "Say 'draft outreach' to write the emails.")


@tool("list_leads", "List leads from the acquisition pipeline's database, optionally filtered by status.",
      params={"status": {"type": "string", "enum": list(STATUSES)},
              "limit": {"type": "integer", "minimum": 1, "maximum": 100}},
      required=[], agent="Client Acquisition", available=_on_db,
      title=lambda a: f"Listing leads ({a.get('status', 'NEW')})")
def list_leads(ctx, status: str = "NEW", limit: int = 20) -> str:
    rows = _get_db().leads_by_status(status, limit)
    if not rows:
        return f"No leads with status {status}."
    lines = [f"#{r['id']} {r['business_name']} ({r['niche']}, {r['location']}, via {r['source']}) - {r['email']}"
             for r in rows]
    return f"{len(rows)} lead(s) with status {status}:\n" + "\n".join(lines)