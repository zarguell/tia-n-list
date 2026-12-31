#!/usr/bin/env python3
"""Tia N. List — static site generator (M0: design preview).

Logic only: reads the hybrid store (data/events/<id>.md + <id>.json and
data/stories/<id>.json), builds a render context, and renders the Jinja2
templates in templates/ into the repository root (GitHub Pages serves the
root). No HTML/XML/CSS lives in this file — all markup is in templates/ so it
can be linted and reviewed independently.

Hybrid store:
  data/events/<event-id>.md      markdown content of the article
  data/events/<event-id>.json    metadata: title, kind, source, url, published_at, cves
  data/stories/<story-id>.json   story metadata + ordered event refs + labels

Outputs:
  index.html, style.css, 404.html, robots.txt, sitemap.xml, stories.json
  redirects.json                   merged story URL -> canonical URL (404 map)
  stories/<id>/index.html          per-story timeline pages
  daily/<date>/index.html          daily top-stories digest page
  feeds/index.html                 feeds index
  feeds/feed-all.xml               newest FEED_ALL_LIMIT story events (count-
                                   capped; it used to be every event ever)
  feeds/feed-hot.xml               stories above the hot threshold
  feeds/feed-daily.xml             today's top stories (the digest)

Usage: python3 ssg.py   (run from engine/)
"""
import glob
import json
import os
import subprocess
import posixpath
import re
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from zoneinfo import ZoneInfo

from jinja2 import Environment, FileSystemLoader, select_autoescape
from markdown import markdown as md_to_html
import bleach

import redirects as redir_mod
# Same predicate triage uses when it stamps, so the render gate can never drift
# from the stamp again (2026-12-04: it tested a `verified` key the stamp never
# writes, and every verified low-trust story silently stopped rendering).
from store import provenance_verified, write_json

# merged story id -> canonical id, filled by load_stories() (one pass over the
# store) and consumed by write() so no generated page links a merged-away URL.
STORY_CANON = {}

ENGINE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(ENGINE)                       # repo root = Pages root
TMPL_DIR = os.path.join(ENGINE, "templates")
EVENTS_DIR = os.path.join(ENGINE, "data", "events")
STORIES_DIR = os.path.join(ENGINE, "data", "stories")
DIGESTS_DIR = os.path.join(ENGINE, "data", "digests")
CTI_DIR = os.path.join(ENGINE, "data", "cti")
ANALYSIS_DIR = os.path.join(ENGINE, "data", "analysis")
STATE_FILE = os.path.join(ENGINE, "data", "state.json")

# Where the staged specificity meter (prose_lint.SPECIFICITY_STAGE "warn",
# decision e732e816ab3e) remembers the backlog it last reported. Key only —
# the value rides in state.json, the file ingest already owns (written here
# through store.write_json, the store's atomic writer).
SPECIFICITY_BACKLOG_KEY = "prose_specificity_backlog"


def _read_specificity_backlog():
    """The backlog (list of analysis slugs) recorded by the last build, or
    None when state.json is absent, unreadable, or carries no such value.

    None is the 'first build' signal: it must log the full WARN even though
    there is nothing to compare against."""
    try:
        with open(STATE_FILE, encoding="utf-8") as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(state, dict):
        return None
    prev = state.get(SPECIFICITY_BACKLOG_KEY)
    return sorted(prev) if isinstance(prev, list) else None


def _write_specificity_backlog(backlog):
    """Record the backlog in state.json via the store's atomic writer.

    Read-modify-write so ingest's keys (rss watermarks, seen-reddit ring)
    survive; a failure here is telemetry loss only, never a build failure.
    """
    state = {}
    try:
        with open(STATE_FILE, encoding="utf-8") as fh:
            loaded = json.load(fh)
        if isinstance(loaded, dict):
            state = loaded
    except (OSError, ValueError):
        pass
    state[SPECIFICITY_BACKLOG_KEY] = list(backlog)
    try:
        write_json(STATE_FILE, state, indent=1)
    except OSError:
        pass


def log_specificity_backlog(backlog, probe_count, stage="warn", log=print):
    """Log the store-wide stage-2 meter only when it CHANGED.

    2026-12-03 owner decision 48c64e91703e: keep the meter, kill the
    repetition. The count is useful the day it moves (a new analysis trips
    the rule, a backfill clears one) and is pure noise on every other build,
    so the sorted membership is compared against state.json's
    "prose_specificity_backlog". An unchanged backlog logs nothing; a first
    build (no stored value) and any count/membership change log the full
    line. A zero backlog stays silent — an empty backlog is the signal to
    flip the stage, not log noise (decision e732e816ab3e)."""
    current = sorted(backlog)
    previous = _read_specificity_backlog()
    if previous == current:
        return
    if current:
        log(f"WARN prose specificity (stage={stage}): "
            f"{len(current)} of {probe_count} shipped analysis file(s) "
            f"would newly fail (not quarantined): "
            f"{', '.join(current[:20])}"
            + (" ..." if len(current) > 20 else ""))
    _write_specificity_backlog(current)

# bleach allowlist for article/analysis/digest bodies (the ONLY |safe renders).
# Tags/attrs/protocols here are the complete set that survives sanitize().
ALLOWED_TAGS = ["p", "br", "a", "strong", "em", "b", "i", "u", "s", "code", "pre",
                "blockquote", "ul", "ol", "li", "h1", "h2", "h3", "h4", "h5", "h6",
                "hr", "table", "thead", "tbody", "tr", "th", "td", "span", "div",
                "sup", "sub", "img", "figure", "figcaption"]
def _img_attrs(tag, name, value):
    """bleach attribute filter for <img>: src must be absolute http(s).

    2026-10-07: a literal `<img src=x>` in agent prose survived sanitize
    (relative src passes the scheme check) and the rendered src="x"
    tripped the fail-closed link lint, freezing every deploy for 12h.
    Legit article images are absolute https; a relative src can never
    resolve to a real image on this site, so dropping it loses nothing
    and makes this poison class inert at render time no matter which
    upstream layer misses it.
    """
    if name == "src":
        return (value or "").strip().lower().startswith(("http://", "https://"))
    return name in ("alt", "title")


ALLOWED_ATTRS = {
    "a": ["href", "title"],
    "td": ["colspan", "rowspan"],
    "th": ["colspan", "rowspan"],
    "img": _img_attrs,
    "code": ["class"],
    "pre": ["class"],
}
ALLOWED_PROTOCOLS = {"http", "https", "mailto"}
LOCAL_TZ = ZoneInfo("America/New_York")          # pipeline convention; digest runs 11:15 UTC = 07:15 EDT
DIGEST_RUN_UTC = "11:15:00Z"                      # stable pubDate anchor for the daily feed
BASE_URL = "https://zarguell.github.io/tia-n-list"


def site_url(path):
    """Join a base-relative path (e.g. 'stories/x/' or '/daily/') to the site URL."""
    return BASE_URL + "/" + path.lstrip("/")
HOT_THRESHOLD = 5.0      # display "hot" = the heat() h2 band; merge.py keeps its own 3.3 analysis-queue gate

# feed-all used to carry EVERY event ever published: 17,352 items / 12.8 MB by
# 2026-11-27, rebuilt hourly, so one hourly-polling reader downloaded 12.8 MB
# per change (~9 GB/month) — eleven such readers exhausted GitHub Pages' whole
# 100 GB/month soft bandwidth budget, invisibly (the site has no analytics).
# A feed is a follow stream, not an archive: the site's /stories/ page and the
# per-event pages are the archive. The cap is a COUNT, not a day window, so the
# bound holds when the publishing rate rises; 500 items is ~11 days of coverage
# at the 2026-11 rate (~1,400 events/month) and ~365 KB instead of 12.8 MB.
FEED_ALL_LIMIT = 500
DIGEST_TOP_N = 10      # not a hard limit — how many stories the digest page lists
INLINE_CASES = 4       # CTI coverage rows: cases shown inline before the disclosure

# Daily digest podcast (cronman daily-digest podcast stage): one MP3 per digest
# date on the R2 custom domain + a separate podcast RSS feed. The player only
# appears for dates on/after the launch date, so historical digests never show
# a dead player; the feed itself is generated/uploaded by cronman from its
# state markers (not by this SSG).
PODCAST_BASE_URL = os.environ.get(
    "PODCAST_BASE_URL", "https://threatintel-podcasts.sechostlab.com").rstrip("/")
PODCAST_FEED_URL = f"{PODCAST_BASE_URL}/feed-podcast.xml"
PODCAST_START_DATE = os.environ.get("PODCAST_START_DATE", "2027-01-01")

def pl(n, word):
    """'1 day' / '3 days' for template gap strings; None -> empty."""
    if n is None:
        return ""
    try:
        n = int(n)
    except (TypeError, ValueError):
        return f"{n} {word}s"
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


env = Environment(
    loader=FileSystemLoader(TMPL_DIR),
    autoescape=select_autoescape(["html", "xml"]),
)
env.globals["site_url"] = site_url
env.globals["pl"] = pl
env.globals["podcast_base_url"] = PODCAST_BASE_URL
env.globals["podcast_feed_url"] = PODCAST_FEED_URL


def podcast_audio_url(date):
    """Public MP3 URL for a digest date, or '' before the podcast launch date."""
    if not date or date < PODCAST_START_DATE:
        return ""
    return f"{PODCAST_BASE_URL}/podcast/{date}.mp3"

MD_STRIP = re.compile(r"(!\[[^\]]*\]\([^)]*\)|\[([^\]]*)\]\([^)]*\)|^#{1,6}\s*|^\s*[-*+]\s+|^\s*>\s+|[*_`~]+)", re.M)


# ---------- helpers (data shaping only, no markup) ----------

def parse_utc(iso):
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(timezone.utc)


def reltime(iso):
    secs = (datetime.now(timezone.utc) - parse_utc(iso)).total_seconds()
    if secs < 3600:
        return f"{max(1, int(secs // 60))}m ago"
    if secs < 86400:
        return f"{int(secs // 3600)}h ago"
    return f"{int(secs // 86400)}d ago"


def rfc2822(iso):
    return format_datetime(parse_utc(iso))


def date_human(iso):
    dt = parse_utc(iso)
    day = dt.day
    suffix = "th" if 4 <= day % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    return dt.strftime(f"%B {day}{suffix}, %Y")


def md_text(text, max_chars=None):
    text = MD_STRIP.sub(lambda m: m.group(2) or "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text if max_chars is None else text[:max_chars]


def display_domain(s):
    """Defensive: if a source slips in as a full URL, render only its domain."""
    m = re.match(r"https?://(?:www\.)?([^/:]+)", s or "")
    return m.group(1).lower() if m else s


def _host(u):
    """Bare lowercase host of a URL, 'www.' stripped ('https://a.b/c' -> 'a.b')."""
    h = re.sub(r"^https?://", "", (u or "").strip(), flags=re.I).split("/")[0]
    return re.sub(r"^www\.", "", h, flags=re.I).lower()


FEEDS_OPML = os.path.join(ENGINE, "feeds", "cyber.opml")


def load_source_feeds(path=None):
    """The ingest source list (checked-in OPML) as rows for /feeds/sources/.

    This is the same file ingest.py polls, so the page can never describe a
    different set of sources than the pipeline actually reads. Tolerant by
    design: a malformed outline is skipped, a missing/corrupt file yields []
    (the site must still build).
    """
    from store import safe_url
    try:
        root = ET.parse(path or FEEDS_OPML).getroot()
    except (OSError, ET.ParseError):
        return []
    out, seen = [], set()
    for o in root.iter("outline"):
        feed = safe_url((o.get("xmlUrl") or "").strip())
        site = safe_url((o.get("htmlUrl") or "").strip()) or feed
        host = _host(site) or _host(feed)
        if not feed or not host or host in seen:
            continue
        seen.add(host)
        out.append({
            "title": (o.get("title") or o.get("text") or host).strip(),
            "site": site,
            "feed": feed,
            "host": host,
        })
    out.sort(key=lambda f: (f["title"].lower(), f["host"]))
    return out


def source_activity(events, feeds, days=30):
    """How much each source actually produced: {host: {n, latest}}.

    Counts the last `days` days of events per source host and remembers the
    newest one, so the sources page shows live throughput rather than a static
    bookmark list. Events whose source does not match a listed feed host are
    simply not counted (social legs, API legs)."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    hosts = {f["host"] for f in feeds}
    agg = {}
    for e in events.values():
        host = _host(e.get("source") or "")
        if host not in hosts:
            continue
        try:
            dt = parse_utc(str(e.get("published_at") or e.get("added_at") or ""))
        except (ValueError, TypeError):
            continue
        a = agg.setdefault(host, {"n": 0, "latest": None})
        if dt >= cutoff:
            a["n"] += 1
        if a["latest"] is None or dt > a["latest"]:
            a["latest"] = dt
    return agg


def md_snippet(text, max_chars=600):
    return md_text(text, max_chars)


# Wrapper provenance trailer: "Generated by <provider>/<model>. Input tokens: …".
# Owner decision 4526f2c5a49d (2026-10-21) moved it out of the digest narrative,
# but 50 stored digests (2026-09-07 .. 2026-10-26) still carry it from the
# stale-deploy window, and cronman's checkout can lag again. Strip at render
# time so internal model accounting can never reach a reader-facing page.
PROVENANCE_RE = re.compile(r"(?:^|\n)\s*Generated by [^\n]*\Z")


def strip_provenance(md_text):
    """Drop a trailing wrapper provenance paragraph from a digest body.

    Idempotent and anchored to the end of the document, so prose that merely
    mentions the phrase mid-paragraph is untouched. Returns the body with a
    single trailing newline.
    """
    body = PROVENANCE_RE.sub("", md_text.rstrip())
    return body.rstrip() + "\n"


def strip_summary_echo(md_text, summary):
    """Drop a leading body paragraph that is just the digest's meta summary.

    2026-11-28 audit Issue 1 / Rec 1: a repair copied the 430-character deck
    summary into the body's first paragraph, and daily.html prints both
    (summary as .lead, analysis_html verbatim). Compare the FIRST paragraph
    only, on collapsed whitespace, so a deliberate later repeat stays and a
    digest whose opening differs is byte-identical. This is render-time only:
    the stored .md/.json pair is never rewritten. See
    engine/test_ssg_digest_summary_echo.py.
    """
    if not summary:
        return md_text
    def norm(text):
        return " ".join(text.split())
    m = re.match(r"\A(.*?)(?:\n[ \t]*\n)+", md_text, re.S)
    if not m:
        return md_text
    return md_text[m.end():] if norm(m.group(1)) == norm(summary) else md_text


# Collector relay trailers. The Mastodon and Reddit collectors append their own
# provenance line to the event body ("via Mastodon https://…", and on Reddit
# "submitted by /u/… [link] [comments]" followed by "via reddit r/<sub>: …").
# 25,921 masto bodies and 986 reddit bodies in the 38,077-event store ended in
# one (audit 2026-11-15), and delta_body renders the body as article prose, so
# /stories/<id>/ published sentences like "…iPhone attacks on the via Mastodon
# https://english.mathrubhumi.com/…". Stripped at load/render time for the same
# reason as the digest provenance trailer: a lagging deploy or a store that
# still holds the raw bodies can never republish collector scaffolding.
# The collector appends the footer as its own line, but ingest's body cap
# sometimes truncates the post mid-sentence, leaving "… Update your sites
# immediately via Mastodon https://…" as one line (13 bodies on 2026-11-15),
# so a whitespace separator is accepted as well. Observed variants: the label
# with no link at all ("\n\nvia Mastodon"), "(original link omitted in
# snippet)", and the same trailer repeated twice.
_RELAY_TARGET = (r"(?:https?://\S+|\.\.\.|\(original link omitted[^)\n]*\))")
RELAY_FOOTER_RE = re.compile(
    r"(?:(?:(?:\A|\n)[ \t\n]*|[ \t]+)"
    r"via Mastodon(?:\s+" + _RELAY_TARGET + r")?[ \t]*)+\Z")

# Reddit's link-post wrapper line ("submitted by /u/… [link] [comments]") is
# scaffolding, and ingest glues it onto the end of the post text for long
# submissions, so it is matched inline rather than as a line of its own. It is
# only dropped where it is a wrapper — immediately before the "via reddit
# r/<sub>:" attribution or at the end of the body — never where an article
# legitimately discusses Reddit's markup.
# The wrapper is also truncated by the body cap ("… [link] [" at the cut), so
# the tail after the handle is matched loosely up to the attribution line.
REDDIT_SUBMITTER_RE = re.compile(
    r"[ \t]*submitted by\s+/u/\S+[^\n]*?"
    r"(?=\n*\Z|\n*via reddit r/[A-Za-z0-9_]+:)")

# Cheap pre-check so the 38k-event build pays for the regex only on the
# bodies that can match (the load-time pass cost ~7s without it).
RELAY_MARKERS = ("via Mastodon", "submitted by /u/")


def strip_relay_footer(md_text):
    """Drop the collectors' relay scaffolding from an event body.

    Only pure provenance is removed: the Mastodon collector's trailing
    "via Mastodon <url>" line and Reddit's "submitted by /u/… [link]
    [comments]" wrapper line. The Reddit "via reddit r/<sub>: <post text>"
    line stays because it carries the post's own text. The Mastodon footer is
    end-anchored, so prose that merely mentions "via Mastodon" mid-paragraph
    survives, and the strip is idempotent. Returns the body with a single
    trailing newline, or "" when the body was nothing but scaffolding.
    """
    if not any(m in md_text for m in RELAY_MARKERS):
        return md_text
    body = REDDIT_SUBMITTER_RE.sub("", md_text)
    body = RELAY_FOOTER_RE.sub("", body.rstrip()).lstrip("\n").rstrip()
    return body + "\n" if body else ""


def sanitize(html_text):
    """Parse-based HTML sanitizer (bleach / html5lib): allowlist tags,
    attributes and protocols; everything else is stripped with content kept.

    This replaced the regex sanitizer after the 2026-08-11 audit proved it
    bypassable in real browsers: <svg/onload=…> and <img … /onerror=…>
    (slash-prefixed handlers), entity-encoded schemes (jav&#x61;script:),
    and non-href active attributes (action, xlink:href) all survived regex
    filtering. bleach tokenizes per the HTML spec, decodes character
    references BEFORE protocol checks, and drops any attribute not in the
    allowlist — the bypass classes above cannot survive.
    """
    return bleach.clean(
        html_text,
        tags=ALLOWED_TAGS,
        attributes=ALLOWED_ATTRS,
        protocols=ALLOWED_PROTOCOLS,
        strip=True,
    )


def heat(score, last_seen=None):
    # bands are fixed tiers on the 0-10 scale (warm >= 3.3, hot >= 5.0, hottest >= 7.5) —
    # independent of HOT_THRESHOLD, which gates hot_cards/feed-hot/home
    if score >= 7.5:
        return "h3", "hottest", "heat-3"
    if score >= 5.0:
        return "h2", "hot", "heat-2"
    if score >= 3.3:
        return "h1", "warm", "heat-1"
    if last_seen:
        dt = parse_utc(last_seen)
        age_days = (datetime.now(timezone.utc) - dt).total_seconds() / 86400
        if age_days <= 7:
            return "none", "new", "gray-500"
    return "", "", ""    # old and cold: no badge


# ---------- store loading ----------

def load_events():
    from store import load_events as _load
    global store_safe_url
    from store import safe_url as store_safe_url
    # DEAD PRE-RENDER REMOVED (2026-11-13, perf): this used to render every
    # event body to bleach-cleaned HTML and stash it on e["html"] — 37.6k
    # markdown+bleach passes per build (~68s CPU, 46% of all markdown work).
    # Nothing ever read it: story.html has rendered e.body_html (from
    # delta_body, which renders only the sentence-delta of each update) since
    # 18a03c329ba (2026-08-11) swapped {{ e.html | safe }} for body_html and
    # left this loop orphaned. Full-site A/B over 12,927 generated files: byte
    # identical except build timestamps. Do NOT reintroduce a per-event
    # pre-render here: delta_body derives its text from the story's events, so
    # a per-event HTML cache would never be reusable anyway.
    events = _load()
    # Collector relay trailers are scaffolding, not article prose (see
    # strip_relay_footer); drop them once at load so every reader-facing
    # surface (story pages, cards, snippets, feeds, digests) is covered.
    for e in events.values():
        body = e.get("content_md")
        if body:
            e["content_md"] = strip_relay_footer(body)
    return events


SENT_SPLIT = re.compile(r"(?<=[.!?])\s+")


# Digest narrative markers ([NEW] / [UPDATE] / [REVISIT]) are a machine-written
# convention that rendered as literal bracketed words in the published prose
# (514 / 128 / 89 occurrences across the stored digests). Render them as status
# badges — applied AFTER sanitize(), so the badge markup cannot be stripped.
_DIGEST_MARKER = re.compile(
    r"\[(NEW|UPDATE|REVISIT)\]", re.IGNORECASE)
_DIGEST_BADGE_CLASS = {"new": "dg-new", "update": "dg-update", "revisit": "dg-revisit"}


def digest_markers_html(html):
    """Turn [NEW]/[UPDATE]/[REVISIT] markers into <span class=\"dg-badge ...\">.
    Idempotent: an already-rendered badge is not a bracket marker, so a second
    pass is a no-op."""
    if not html:
        return html

    def _sub(m):
        word = m.group(1).upper()
        cls = _DIGEST_BADGE_CLASS[word.lower()]
        return f'<span class="dg-badge {cls}">{word}</span>'

    return _DIGEST_MARKER.sub(_sub, html)


def _toks(s):
    return {w for w in re.findall(r"[a-z0-9]{3,}", s.lower())}


def delta_body(events):
    """The story's ORIGINAL event renders in full; every other event renders only
    the sentences not already covered (accumulated across the original + prior
    deltas). An event whose delta is empty renders as a bare mention."""
    order = [e for e in events if e["kind"] == "original"] + \
            [e for e in events if e["kind"] != "original"]
    acc = set()
    out = {}
    for pos, e in enumerate(order):
        body = e["content_md"]
        if pos == 0:
            delta = body
            acc.update(_toks(body))
        else:
            sents = []
            for sent in SENT_SPLIT.split(body):
                st = _toks(sent)
                if not st:
                    continue
                if len(st) < 5:
                    if not st <= acc:
                        sents.append(sent)
                    continue
                if len(st & acc) / len(st) < 0.7:
                    sents.append(sent)
                    acc.update(st)
            delta = " ".join(sents)
        is_mention = pos > 0 and len(delta.split()) < 10
        out[e["id"]] = {
            "body_html": sanitize(md_to_html(delta, output_format="html5")) if not is_mention else "",
            "is_mention": is_mention,
        }
    return out


def _card_snippet(st, original):
    """Story-card snippet, analysis-preferred.

    The card on / (hot) and /stories/ (all) used to show the FIRST ORIGINAL
    EVENT's auto-extracted body. Sites that strip article bodies (e.g. the
    GeoServer zero-day story's original event is a bare "\\n") rendered
    literally nothing even when an analyst-written analysis existed — and when
    we DID write an analysis it is a better summary than any extracted body.
    So: analysis file exists and has text -> snippet from it (trimmed at a
    sentence boundary, never mid-sentence); otherwise the old event fallback.
    """
    ap = os.path.join(ANALYSIS_DIR, st["id"] + ".md")
    if os.path.exists(ap):
        plain = md_text(open(ap).read())
        if plain:
            if len(plain) <= 600:
                return plain
            out = ""
            for sent in SENT_SPLIT.split(plain):
                if out and len(out) + len(sent) + 1 > 600:
                    break
                out = f"{out} {sent}".strip()
            return out or plain[:600]
    return md_snippet(original["content_md"])


# ---------- story cards ----------

def _build_card(st, evs, max_score):
    """One story card dict, or None when no renderable event survives the gate.

    Pure apart from reading the analysis file for the snippet: it touches only
    its own arguments and the module's render helpers, which is what lets the
    card pass fan out across processes (see _build_cards).
    """
    # Public pages are the product: unverified low-trust events (AI-drafted
    # aggregator reposts, template-inflated) stay in the store but do not
    # render — same amplify-never-establish bar as merge/triage/digest.
    # Verified-provenance events render (the primary source was checked).
    evs = [ev for ev in evs
           if not (ev.get("low_trust")
                   and not provenance_verified(ev))]
    if not evs:
        return None
    evs_sorted = sorted(evs, key=lambda e: e["published_at"])
    deltas = delta_body(evs_sorted)
    original = next((e for e in evs_sorted if e["kind"] == "original"), evs_sorted[0])
    hc, hl, hv = heat(st.get("score", 0), st.get("last_seen"))
    src_domains = [display_domain(s) for s in st.get("sources", [])]
    return {
        "id": st["id"],
        "title": st["title"],
        "url": f"stories/{st['id']}/",
        "snippet": _card_snippet(st, original),
        "sources": src_domains,
        "cves": st.get("cves", []),
        "score": st.get("score", 0),
        "heat_class": hc,
        "heat_label": hl,
        "heat_var": hv,
        "heat_pct": min(100, int(st.get("score", 0) / max_score * 100)),
        "desk": bool(st.get("desk_reviewed_at")),
        "reddit": st.get("reddit_signal", {}).get("best_score") or None,
        "score_breakdown": st.get("score_breakdown", {}),
        "n_sources": st.get("n_sources", len(st.get("sources", []))),
        "first_seen": st.get("first_seen", evs_sorted[0]["published_at"]),
        "last_seen": st.get("last_seen", evs_sorted[-1]["published_at"]),
        "first_seen_human": reltime(st.get("first_seen", evs_sorted[0]["published_at"])),
        "last_seen_human": reltime(st.get("last_seen", evs_sorted[-1]["published_at"])),
        "events": [{
            "kind": e["kind"],
            "event_id": e["id"],
            "title": e.get("title", st["title"]),
            "source": display_domain(e["source"]),
            "url": e["url"],
            "published_human": reltime(e["published_at"]),
            "published_date": date_human(e["published_at"]),
            "published_at": e["published_at"],
            "pub_date": rfc2822(e["published_at"]),
            "snippet": md_snippet(e["content_md"], 400),
            "body_html": deltas[e["id"]]["body_html"],
            "is_mention": deltas[e["id"]]["is_mention"],
        } for e in sorted(evs_sorted,
                          key=lambda e: (e["kind"] != "original", e["published_at"]))],
    }

_CARD_INPUT = []
_CARD_MAX_SCORE = 1


def _card_batch(rng):
    """Worker: cards for one index range of the inherited _CARD_INPUT."""
    lo, hi = rng
    out = []
    for st, evs in _CARD_INPUT[lo:hi]:
        c = _build_card(st, evs, _CARD_MAX_SCORE)
        if c is not None:
            out.append(c)
    return out


# Measured on the 2.9 GB home box (2026-11-17): the fork pool costs ~194 MB
# on top of the serial build (442 MB -> 636 MB peak, ~97 MB/worker). That is
# fine on an idle box and dangerous on a tight one — this host also runs the
# megapatch collector, story-desk and the hosted services, and it has been
# OOM-killing jobs (three times in one evening). So the pool is capped by
# AVAILABLE memory, not just by CPU count: never fork into a box that is
# already at the edge, and never take more than half of what is free.
MIN_FREE_MB_PER_WORKER = 400      # ~97 MB/worker measured; 4x headroom
MAX_FREE_MB_TOTAL = 3500          # never take more than this much of it


def _available_mb():
    """/proc/meminfo MemAvailable in MB, or None when unreadable."""
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) / 1024
    except OSError:
        pass
    return None


def _card_jobs(n):
    """Worker processes for the card pass. SSG_JOBS wins (1 = serial)."""
    try:
        want = int(os.environ.get("SSG_JOBS") or 0)
    except ValueError:
        want = 0
    if want <= 0:
        try:
            cpus = len(os.sched_getaffinity(0))
        except AttributeError:  # pragma: no cover — non-Linux
            cpus = os.cpu_count() or 1
        want = max(1, min(cpus, 8))
    avail = _available_mb()
    if avail is not None:
        budget = min(avail * 0.5, MAX_FREE_MB_TOTAL)
        want = min(want, max(1, int(budget // MIN_FREE_MB_PER_WORKER)))
    return max(1, want)


def _build_cards(parsed, max_score):
    """Cards for every parsed story, serially or fanned out.

    Perf (2026-11-13): the card pass is the build's remaining markdown-heavy
    block — delta_body renders each story's update-article delta, ~24s of a
    150s build. It is embarrassingly parallel (one story = one card, no
    shared state) and the workers inherit the loaded event store through
    fork(), so nothing but the finished cards crosses the process boundary.

    Order is preserved (Pool.map keeps chunk order; the caller's final sort by
    score is stable), so output is byte-identical to the serial pass — pinned
    by test_ssg.py::test_card_pass_serial_matches_fanout.

    Fail-open on infrastructure only: if the pool cannot start or a worker
    dies, the same pass is redone serially (a warning on stderr) instead of
    failing the publish. Content errors still propagate.
    """
    n = len(parsed)
    jobs = _card_jobs(n)
    if jobs <= 1 or n < 200:          # below ~200 cards fork() costs more than it saves
        return [c for c in (_build_card(st, evs, max_score) for st, evs in parsed)
                if c is not None]
    global _CARD_INPUT, _CARD_MAX_SCORE
    _CARD_INPUT, _CARD_MAX_SCORE = parsed, max_score
    try:
        import multiprocessing as mp
        ctx = mp.get_context("fork")  # fork so children inherit `parsed` COW
        chunk = max(1, n // (jobs * 4))   # 4 chunks/worker smooths the tail
        ranges = [(i, min(i + chunk, n)) for i in range(0, n, chunk)]
        with ctx.Pool(jobs) as pool:
            parts = pool.map(_card_batch, ranges)
        return [c for part in parts for c in part]
    except Exception as exc:  # noqa: BLE001 — never fail a publish over a pool
        print(f"WARN: card-pass fan-out failed ({exc!r}); redoing serially",
              file=sys.stderr)
    finally:
        _CARD_INPUT, _CARD_MAX_SCORE = [], 1
    return [c for c in (_build_card(st, evs, max_score) for st, evs in parsed)
            if c is not None]


def load_stories(events):
    import lifecycle
    import redirects as redir_mod
    # ---- cold-tier freeze ----
    # STALE-FILE FINDING (2026-09-24, leaf verification): ssg.py has NO
    # prune/cleanup pass — main() and write() only ever create or overwrite;
    # nothing deletes output it stops regenerating. In the live checkout a
    # frozen story's last-built page therefore stays on disk. BUT the deploy
    # path is .github/workflows/site-deploy.yml, which clones CLEAN (all
    # generated output is gitignored) and deploys the fresh build artifact —
    # so for the published site, skipping the render is equivalent to a
    # prune: frozen pages leave the site on the next deploy. This is the
    # task's branch A (skip rendering entirely — the cheap path): no frozen
    # story is re-rendered and no events are re-read for it. It is safe
    # against dangling links because freeze_sweep spares digest-referenced
    # ids (the only narrative source that hard-links stories — enforced by
    # lint_backlinks) and the kev/cti "mentioned-in" joins derive from cards.
    # A story that BECOMES digest-referenced after freezing fails that lint
    # loudly (fail-closed): unfreeze it (triage keep / drop the id from
    # frozen.json) and the next build heals.
    frozen = lifecycle.frozen_ids()
    # Single story pass (perf phase 1): the old code globbed + parsed every
    # story json twice (once for max_score, once for cards).
    parsed = []
    all_stories = {}
    max_score = 1
    for path in sorted(glob.glob(os.path.join(STORIES_DIR, "*.json"))):
        st = json.load(open(path))
        all_stories[st["id"]] = st
        if st["id"] in frozen:
            continue
        evs = [events[e["event_id"]] for e in st["events"] if e["event_id"] in events]
        max_score = max(max_score, st.get("score", 0))
        parsed.append((st, evs))
    # Pinned by a redirect: every merged-away URL must land somewhere, so the
    # story a merge chain terminates at renders even when the cold tier froze
    # it. A redirect to a 404 is worse than a low-score page, and this is the
    # smallest possible pin set (2026-11-27: 1 story — the CTI case for the
    # "astra" story linked a merged shell whose canonical was frozen, which
    # only looked healthy because the shell rendered an absolute-URL stub that
    # the link lint skips).
    chains_all = redir_mod.build_map(all_stories, renderable=set(all_stories))
    have = {st["id"] for st, _ in parsed}
    pinned = sorted(set(chains_all.values()) - have)
    for sid in pinned:
        st = all_stories[sid]
        evs = [events[e["event_id"]] for e in st["events"] if e["event_id"] in events]
        max_score = max(max_score, st.get("score", 0))
        parsed.append((st, evs))
    cards = _build_cards(parsed, max_score)
    if pinned:
        print(f"  redirect-pinned stories rendered despite the cold tier: "
              f"{len(pinned)}")
    # Merged-story redirect map (one key per merge, never one page per merge):
    # built from the SAME single story pass, and only for chains that end at a
    # story this build renders — a canonical that is missing has no page, so it
    # is dropped rather than guessed at. Consumed by write() (href
    # canonicalization) and published as redirects.json for 404s.
    global STORY_CANON
    STORY_CANON = redir_mod.build_map(all_stories,
                                      renderable={c["id"] for c in cards})
    # kev cross-link join: which of a story's CVEs have a kevrichment record?
    # (story cves are CVE_RE-validated + upper-cased at ingestion, so the
    # normalized membership check is exact; template renders linked chips)
    import kev as kev_mod
    kev_ids = kev_mod.kev_id_set()
    # megapatch cross-link join: which of a story's CVEs ship in a tracked
    # mega-patch release (CVE -> releases map written by the megapatch job).
    # Bidirectional by design: the release page lists the same stories.
    import megapatch as mp_mod
    mp_map = mp_mod.cve_index()
    for c in cards:
        c["kev_cves"] = [x for x in c["cves"] if kev_mod.gate_cve(x) in kev_ids]
        c["mp_cves"] = [x for x in c["cves"] if x in mp_map]
        # the map entry carries its own track: a CVE can ship in more than
        # one vendor's release (Oracle and Microsoft both fix OpenSSL etc.),
        # and the link must stay on the vendor the CVE actually ships with
        c["mp_links"] = [
            {"cve": x,
             "url": mp_mod.release_url(mp_map[x][0]["slug"],
                                       mp_map[x][0].get("track")) +
                    "?cve=" + x + "#all-cves",
             "label": (f"{mp_map[x][0].get('vendor', '')} "
                       f"{mp_map[x][0].get('label', '')}").strip()}
            for x in c["mp_cves"]][:4]
        # card chip rows are trimmed for the grid: 2 outlets + "+N more";
        # KEV CVEs first, 2 shown + "+N more". Full lists stay on c["sources"]
        # / c["cves"] (story page + all-stories search keep everything).
        c["card_sources"] = c["sources"][:2]
        c["sources_more"] = max(0, len(c["sources"]) - 2)
        kev_first = [x for x in c["cves"] if x in c["kev_cves"]] + \
                    [x for x in c["cves"] if x not in c["kev_cves"]]
        c["card_cves"] = kev_first[:2]
        c["cves_more"] = max(0, len(c["cves"]) - 2)
    return sorted(cards, key=lambda c: c["score"], reverse=True)


# ---------- feed contexts (RSS is an MVP requirement) ----------

def feed_all_items(cards, limit=FEED_ALL_LIMIT):
    """Newest `limit` story events, newest first (see FEED_ALL_LIMIT).

    The cap applies to the GLOBAL sort, not per story: a story with many
    update events competes for the window like any other item, and the window
    is never filled with older items to reach `limit`.
    """
    items = []
    for c in cards:
        for e in c["events"]:
            items.append({
                "title": e["title"],
                "link": e["url"],
                "pub_date": e["pub_date"],
                "iso": e["published_at"],
                "description": e["snippet"],
            })
    items.sort(key=lambda i: i["iso"], reverse=True)
    items = items[:limit] if limit is not None else items
    for it in items:
        del it["iso"]
    return items


def feed_hot_items(cards):
    return [{
        "title": c["title"],
        "link": site_url(c["url"]),
        "pub_date": rfc2822(c["last_seen"]),
        "description": c["snippet"],
    } for c in cards if c["score"] >= HOT_THRESHOLD]


def feed_daily_items(digest_dates, meta_by_date, limit=5):
    """Feed-daily = the latest digest PAGES, one item per day, newest first:
    title = the emoji headline, link = the digest page, description = summary."""
    items = []
    for d in reversed(digest_dates[-limit:]):
        meta = meta_by_date.get(d, {})
        items.append({
            "title": meta.get("headline") or f"Daily threat landscape — {d}",
            "link": site_url(f"daily/{d}/"),
            "pub_date": rfc2822(f"{d}T{DIGEST_RUN_UTC}"),
            "description": meta.get("summary") or "The day's top stories, once a day.",
        })
    return items


# ---------- render ----------

def deploy_info():
    """Build stamp for deploy verification (perf/ops 2026-10-07).

    The async deploy-watch polls the LIVE site instead of the Actions API
    (API windowing missed green runs and paged UNKNOWN on healthy
    deploys). The stamp names the exact commit the rendered output came
    from: GITHUB_SHA on Actions, else local HEAD. Pure dict — the caller
    writes it. Pinned by test_ssg.py.
    """
    sha = os.environ.get("GITHUB_SHA", "")
    if not sha:
        try:
            r = subprocess.run(["git", "rev-parse", "HEAD"],
                               cwd=ROOT, capture_output=True, text=True)
            sha = r.stdout.strip() if r.returncode == 0 else ""
        except Exception:
            sha = ""
    return {"sha": sha,
            "built_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}


def render(template, **ctx):
    return env.get_template(template).render(**ctx)


LINT_HITS = []

# The only *.html the generator writes at ROOT. Everything else the site
# publishes lives in a subdirectory (stories/, daily/, kev/, ...). A root
# .html the generator does not write can only be a stray — and it is expensive:
# lint_links walks EVERY .html under ROOT, so one committed scrape reds the
# whole deploy (2026-11-19: cna.html + e2.html, raw article dumps saved during
# research, contributed 1112 unresolvable/origin-absolute links and froze the
# site for 15h; ms.html rode along in the same publish). The VPS gate
# (--lint-only) does no render, so it could not see them before pushing.
GENERATED_ROOT_HTML = {"index.html", "404.html"}


def stray_root_html(root=None):
    """Root-level *.html files the generator does not produce (sorted).

    Checked at source, so --lint-only (the VPS publish gate) catches a stray
    before it is committed/pushed, not 40s into the Actions link lint.
    Pure/testable: pass root=<dir>.
    """
    root = root or ROOT
    try:
        names = os.listdir(root)
    except OSError:
        return []
    return sorted(n for n in names
                  if n.endswith(".html")
                  and os.path.isfile(os.path.join(root, n))
                  and n not in GENERATED_ROOT_HTML)


def lint_md_refs(story_ids, digest_dates, paths):
    """Markdown cross-references resolvable without a render.

    2026-10-07 follow-up to the raw-HTML freeze: the other prose-link
    failure mode is [text](stories/<slug>/) pointing at a story that does
    not exist (or daily/<date>/ with no digest) — same red-deploy outcome,
    checkable at source in milliseconds. Merged shells render redirects,
    so id-existence (not liveness) is the bar, matching the remote check.
    Code spans/fences are stripped (documented links are not links).
    Returns error strings (empty = clean). Pure — pinned by test_ssg.py.
    """
    errs = []
    for f in sorted(paths):
        try:
            with open(f, encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError:
            continue
        text = re.sub(r"```.*?```", "", text, flags=re.S)
        text = re.sub(r"`[^`\n]+`", "", text)
        for kind, slug in re.findall(r"\]\((stories|daily)/([a-z0-9-]+)/\)", text):
            if kind == "stories" and slug not in story_ids:
                errs.append(f"{os.path.basename(f)}: stories/{slug}/ has no story")
            elif kind == "daily" and slug not in digest_dates:
                errs.append(f"{os.path.basename(f)}: daily/{slug}/ has no digest")
    return errs


def lint_links():
    """Every internal href/src in generated HTML must resolve (against the base,
    i.e. root-relative-without-slash) to an existing output file. Same-directory
    relative links like href=\"feed-daily.xml\" from /feeds/ resolve to the base
    root and are caught here."""
    bad = []
    for root, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in (".git", "engine", "kevrichment")]
        for fn in sorted(files):
            if not fn.endswith(".html"):
                continue
            rel = os.path.relpath(os.path.join(root, fn), ROOT)
            content = open(os.path.join(root, fn)).read()
            # href/src attributes AND inline-script fetch() targets: both must
            # resolve (against the base) to an existing output file. fetch URLs
            # used to escape the href/src check (2026-08-13: the candidates
            # dashboard fetched 'kev-candidates-index.json', resolving to the
            # repo root -> live 404; the kev dashboard's 'kev/kev-index.json'
            # was the correct base-relative form).
            for m in re.finditer(
                    r'(?:href|src)="([^"]+)"|fetch\(([\'"])([^\'"]+)\2\)', content):
                url = m.group(1) or m.group(3)
                # JS-generated hrefs (string concatenation in inline scripts)
                # are built at runtime from location.pathname — not lintable
                if "'" in url or "+" in url:
                    continue
                if url.startswith(("http://", "https://", "mailto:", "tel:", "#", "data:")):
                    continue
                target = url.split("#")[0].split("?")[0]
                if target.startswith("/"):
                    bad.append((rel, url, "origin-absolute, not base-relative"))
                    continue
                resolved = target.rstrip("/") + "/index.html" if target.endswith("/") or target == "." or target == "" else target
                if target in ("", "."):
                    resolved = "index.html"
                if not os.path.exists(os.path.join(ROOT, resolved)):
                    bad.append((rel, url, f"resolves to {resolved!r}, which does not exist"))
    return bad


def lint_chips():
    """Chips must render domains, never full URLs."""
    bad = []
    for root, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in (".git", "engine", "kevrichment")]
        for fn in sorted(files):
            if not fn.endswith(".html"):
                continue
            rel = os.path.relpath(os.path.join(root, fn), ROOT)
            content = open(os.path.join(root, fn)).read()
            for m in re.finditer(r'<span class="chip[^"]*">([^<]*)</span>', content):
                if "://" in m.group(1).lower():
                    bad.append((rel, m.group(1)[:70]))
    return bad


def lint_kev_links(cards):
    """Scoped link lint for `--kev` mode: walks /kev/ only (a fresh clone has
    no other generated output). KeV-internal targets must resolve on disk;
    stories/<slug>/ must be a loaded card (data-level existence); base.html
    chrome + footer targets are exempt from existence (they exist only in the
    full build); scheme/format behavior mirrors lint_links (defense-in-depth
    behind kev.py's safe_url allowlist)."""
    card_ids = {c["id"] for c in cards}
    bad = []
    kev_root = os.path.join(ROOT, "kev")
    if not os.path.isdir(kev_root):
        return [("kev/", "(missing)", "kev section not built")]
    # base.html chrome + footer + head targets, not generated by --kev
    # base.html chrome + footer + head targets, not generated by --kev.
    # megapatch/ and the KEV-candidates feed were added to the chrome after
    # this list was written, so on a CLEAN clone (no full build present) every
    # /kev/ page failed the lint for links it does not own — the gate could only
    # pass where a full site happened to exist (2026-11-13).
    exempt = {"", ".", "./", "index.html",
              "stories/", "daily/", "feeds/", "cti/", "methodology/", "about/",
              "subscribe/", "style.css", "404.html", "robots.txt",
              "stories-index.json",
              "feeds/feed-all.xml", "feeds/feed-hot.xml", "feeds/feed-daily.xml",
              "feeds/feed-kev.xml", "feeds/feed-kev-candidates.xml",
              "megapatch/"}
    for root, dirs, files in os.walk(kev_root):
        dirs[:] = [d for d in dirs if d != ".git"]
        for fn in sorted(files):
            if not fn.endswith(".html"):
                continue
            rel = os.path.relpath(os.path.join(root, fn), ROOT)
            content = open(os.path.join(root, fn)).read()
            # href/src + inline-script fetch() targets (mirrors lint_links)
            for m in re.finditer(
                    r'(?:href|src)="([^"]+)"|fetch\(([\'"])([^\'"]+)\2\)', content):
                url = m.group(1) or m.group(3)
                if "'" in url or "+" in url:
                    continue
                if url.startswith(("http://", "https://", "mailto:", "tel:", "#", "data:")):
                    continue
                target = url.split("#")[0].split("?")[0]
                if target.startswith("/"):
                    bad.append((rel, url, "origin-absolute, not base-relative"))
                    continue
                if target in exempt:
                    continue
                sm = re.match(r"^stories/([^/]+)/?$", target)
                if sm:
                    if sm.group(1) not in card_ids:
                        bad.append((rel, url, f"mentions story {sm.group(1)!r}, not in the loaded cards"))
                    continue
                resolved = (target.rstrip("/") + "/index.html" if (target.endswith("/") or target in (".", ""))
                            else target)
                if target in ("", "."):
                    resolved = "index.html"
                if not os.path.exists(os.path.join(ROOT, resolved)):
                    bad.append((rel, url, f"resolves to {resolved!r}, which does not exist"))
    return bad


def lint_megapatch_links(cards):
    """Scoped link lint for `--megapatch` mode (mirror of lint_kev_links):
    /megapatch/ targets must resolve on disk, stories/<slug>/ must be a
    loaded card, base.html chrome targets are exempt (full build only)."""
    card_ids = {c["id"] for c in cards}
    bad = []
    mp_root = os.path.join(ROOT, "megapatch")
    if not os.path.isdir(mp_root):
        return [("megapatch/", "(missing)", "megapatch section not built")]
    exempt = {"", ".", "./", "index.html",
              "stories/", "daily/", "feeds/", "cti/", "methodology/", "about/",
              "subscribe/", "style.css", "404.html", "robots.txt",
              "stories-index.json",
              "feeds/feed-all.xml", "feeds/feed-hot.xml", "feeds/feed-daily.xml",
              "feeds/feed-kev.xml", "feeds/feed-kev-candidates.xml", "kev/",
              "megapatch/"}
    for root, dirs, files in os.walk(mp_root):
        dirs[:] = [d for d in dirs if d != ".git"]
        for fn in sorted(files):
            if not fn.endswith(".html"):
                continue
            rel = os.path.relpath(os.path.join(root, fn), ROOT)
            content = open(os.path.join(root, fn)).read()
            for m in re.finditer(
                    r'(?:href|src)="([^"]+)"|fetch\(([\'"])([^\'"]+)\2\)', content):
                url = m.group(1) or m.group(3)
                if "'" in url or "+" in url:
                    continue
                if url.startswith(("http://", "https://", "mailto:", "tel:", "#", "data:")):
                    continue
                target = url.split("#")[0].split("?")[0]
                if target.startswith("/"):
                    bad.append((rel, url, "origin-absolute, not base-relative"))
                    continue
                if target in exempt:
                    continue
                sm = re.match(r"^stories/([^/]+)/?$", target)
                if sm:
                    if sm.group(1) not in card_ids:
                        bad.append((rel, url, f"mentions story {sm.group(1)!r}, not in the loaded cards"))
                    continue
                resolved = (target.rstrip("/") + "/index.html" if (target.endswith("/") or target in (".", ""))
                            else target)
                if target in ("", "."):
                    resolved = "index.html"
                if not os.path.exists(os.path.join(ROOT, resolved)):
                    bad.append((rel, url, f"resolves to {resolved!r}, which does not exist"))
    return bad


def lint_kev_chips(subdir="kev"):
    """Chip lint scoped to one generated section (mirror of lint_chips)."""
    bad = []
    kev_root = os.path.join(ROOT, subdir)
    for root, dirs, files in os.walk(kev_root):
        dirs[:] = [d for d in dirs if d != ".git"]
        for fn in sorted(files):
            if not fn.endswith(".html"):
                continue
            rel = os.path.relpath(os.path.join(root, fn), ROOT)
            content = open(os.path.join(root, fn)).read()
            for m in re.finditer(r'<span class="chip[^"]*">([^<]*)</span>', content):
                if "://" in m.group(1).lower():
                    bad.append((rel, m.group(1)[:70]))
    return bad


def run_prose_gate(cards_by_id, today=None, log=print):
    """Prose-quality gate (store-health LEAF-3): KEV records get a hard verify
    gate; prose had none, and the gap shipped — one analysis read exactly
    "Analyst note based on event content. Watch for updates." (the generic
    filler prompts/tia-hourly.md bans). Two halves, two failure modes:

    ANALYSES (non-fatal, self-healing): lint every analysis whose story is a
    live card — cards already exclude frozen/merged, so orphan/frozen files
    are never quarantined. Violations move the file to .rejects/ and clear
    the story json's "analysis" key, which re-queues the story via
    merge.emit_needs (it queues any story whose analysis file is missing);
    the story is re-analyzed next hour under the prompt that already bans
    this. WARN per quarantined file, never a build failure.

    DIGEST (fail-closed, PROSE FAIL): today's digest md is the flagship
    artifact and daily_digest's recover sweep would republish a violating
    one in a loop — a failed build records telemetry and pages via autodiag
    instead of shipping slop. Absent digest: skip silently (no digest day).

    Returns the digest violations (empty list = gate passed); analysis
    quarantine is reported via log only. Sequenced after the other lints by
    the caller so link/path errors surface first.

    Under the staged specificity rule (prose_lint.SPECIFICITY_STAGE "warn",
    decision e732e816ab3e) this also logs the STORE-WIDE count of shipped
    analyses that would newly fail, so the backlog is measurable before the
    stage flips to "hard" and files start being quarantined. Since decision
    48c64e91703e that line is change-triggered only (see
    log_specificity_backlog): the backlog is recorded in state.json and an
    unchanged backlog is silent. Hash shape (2026-11-17 audit Rec 2) uses the
    same staged WARN count for analyses; its digest arm is hard here — the
    flagship artifact fails closed."""
    import prose_lint
    # Digest-linked set (2026-11-30 owner decision 813337214ed0): a page a
    # published digest already links must keep a Desk analysis even when the
    # only complaint is the depth floor — the rescue ships the longest
    # rejected attempt instead of leaving a Timeline-only card.
    digest_linked = prose_lint.digest_linked_slugs(DIGESTS_DIR)
    probe = {}
    for cid in sorted(cards_by_id):
        card = cards_by_id[cid] or {}
        # 2026-10-04 (audit issue #3): pass the card title — without it
        # quarantine_analysis can never enable the subject-grounding
        # fallback, so every CVE-less analysis without a number/version
        # token was quarantined even when it named the story's subject
        # (the UK Resilience Act analyses passed the gate with a title
        # and were quarantined 8x without one).
        #
        # source_text (decision e732e816ab3e): the stage-2 specificity rule
        # grounds on a tool/malware/actor designation only when the EVENT's
        # own text carries it, so the writer cannot invent a name to pass.
        source_text = "\n".join(
            f"{e.get('title') or ''} {e.get('snippet') or ''}"
            for e in (card.get("events") or []))
        probe[cid] = {"title": card.get("title", ""),
                      "source_text": source_text}
        prose_lint.quarantine_analysis(STORIES_DIR, ANALYSIS_DIR,
                                       {"id": cid,
                                        "title": card.get("title", ""),
                                        "score": card.get("score", 0),
                                        "source_text": source_text},
                                       log=log,
                                       digest_linked=cid in digest_linked)
    if prose_lint.SPECIFICITY_STAGE != "hard":
        # Decision e732e816ab3e, stage 1: "emit the new rule as a WARN over
        # the whole store and report the count of shipped analyses that
        # would newly fail (do not quarantine yet)". Orphan/frozen analysis
        # FILES without a live card are never published, so the shipped
        # count is the card-backed subset (and a zero count stays silent —
        # an empty backlog is the signal to flip the stage, not log noise).
        backlog = [sid for sid in
                   prose_lint.specificity_backlog(ANALYSIS_DIR, probe)
                   if sid in probe]
        # 2026-12-03 owner decision 48c64e91703e: log the full line only
        # when the backlog changed (see log_specificity_backlog).
        log_specificity_backlog(backlog, len(probe),
                                stage=prose_lint.SPECIFICITY_STAGE, log=log)
    if prose_lint.HASH_STAGE != "hard":
        # 2026-11-17 audit Rec 2, staged like specificity: count the shipped
        # analyses with a wrong-shaped hash (analysis/shai-hulud-index-js.md
        # reproduces a 34-character SHA-256 from its source) so the backlog
        # is visible before the owner flips PROSE_LINT_HASH_STAGE=hard.
        hash_backlog = [sid for sid in prose_lint.hash_backlog(ANALYSIS_DIR)
                        if sid in probe]
        if hash_backlog:
            log(f"WARN hash shape (stage={prose_lint.HASH_STAGE}): "
                f"{len(hash_backlog)} of {len(probe)} shipped analysis "
                f"file(s) would newly fail (not quarantined): "
                f"{', '.join(hash_backlog[:20])}"
                + (" ..." if len(hash_backlog) > 20 else ""))
    today = today or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    dp = os.path.join(DIGESTS_DIR, today + ".md")
    if not os.path.exists(dp):
        return []
    with open(dp, encoding="utf-8") as f:
        return [f"digest {today}.md: {v}"
                for v in prose_lint.lint_digest(f.read())]


def lint_backlinks(cards):
    """Integrity: every digest narrative link and every explicit digest 'stories'
    entry must resolve to an existing story — INCLUDING merged-away stories
    (they render as redirect pages, so their URLs still work). (Stories with
    zero featured digests are legitimate — backlinks only exist for featured
    coverage.)"""
    errs = []
    story_ids = {c["id"] for c in cards}
    for p in sorted(glob.glob(os.path.join(STORIES_DIR, "*.json"))):
        st = json.load(open(p))
        if st.get("merged_into"):
            story_ids.add(st["id"])
    for d in os.listdir(DIGESTS_DIR):
        base = os.path.splitext(d)[0]
        if d.endswith(".md"):
            body = open(os.path.join(DIGESTS_DIR, d)).read()
            for s in re.findall(r"\]\(stories/([^/]+)/\)", body):
                if s not in story_ids:
                    errs.append(f"digest {d}: link to unknown story {s}")
        if d.endswith(".json"):
            meta = json.load(open(os.path.join(DIGESTS_DIR, d)))
            for s in meta.get("stories", []):
                if s not in story_ids:
                    errs.append(f"digest {base}: stories list references unknown story {s}")
    return errs


WROTE = 0
SKIPPED = 0


def write(rel, content):
    global WROTE, SKIPPED
    if rel.endswith(".html") and STORY_CANON:
        # No generated page may link a merged-away story's URL: the stub pages
        # those links used to reach are gone (one redirects.json key each now),
        # so rewrite at the single point every module writes through.
        content = redir_mod.canon_hrefs(content, STORY_CANON, BASE_URL)
    path = os.path.join(ROOT, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # Write-if-changed (perf phase 1): 8k+ files per build, a handful ever
    # differ. Skipping identical writes saves the bulk of local I/O and
    # keeps unrelated mtimes stable. The LINT_HITS scan still runs on the
    # in-memory content, so new lints fire on old files too.
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                if f.read() == content:
                    SKIPPED += 1
                    _scan_html_hits(rel, content)
                    return
        except (OSError, UnicodeDecodeError):
            pass
    with open(path, "w") as f:
        f.write(content)
    WROTE += 1
    _scan_html_hits(rel, content)


def _scan_html_hits(rel, content):
    if rel.endswith(".html"):
        for m in re.finditer(r'(?:href|src|action)="/', content):
            snippet = content[max(0, m.start() - 34):m.end() + 16].replace("\n", " ")
            LINT_HITS.append((rel, snippet))
            print(f"WARN {rel}: path-absolute internal URL (resolves against the origin,"
                  f" not the Pages base): …{snippet}…", file=sys.stderr)


def _present(paths):
    """Yield only glob results that still exist, re-checked per path.

    2026-10-23: the CTI pass agent (our own concurrent job) authors a
    candidate <slug>.sigma, runs `sigma check`, and deletes the file when the
    rule is inexpressible. It does that WHILE another job's publish gate is
    running `ssg.py --lint-only`, whose glob snapshot was taken before the
    delete; validating that snapshot runs one `sigma check` subprocess per
    rule (minutes), so a path deleted mid-fan-out raised FileNotFoundError and
    aborted the whole gate with an ssg-build-failed (story-desk publish,
    11:43Z). The check is therefore per path, not per glob: a rule file that
    is gone is simply not in the tree — nothing to validate.

    Holding the git lock across the whole lint was the alternative and was
    rejected: the gate takes minutes and would stall every concurrent
    publisher instead of tolerating one vanished rule.
    """
    for path in paths:
        if os.path.exists(path):
            yield path
        else:
            print(f"WARN {os.path.relpath(path, ROOT)}: vanished mid-lint — "
                  f"skipped", file=sys.stderr)


def main():
    events = load_events()
    cards = load_stories(events)

    # --kev mode: self-contained kev-section build + scoped lints, used as the
    # kev automation's pre-push verify. A fresh clone has NO generated output
    # (all gitignored), so this writes the shared assets the kev pages
    # reference, loads the story cards for the Mentioned-in join (identical to
    # the full build), and runs the scoped fail-closed lints.
    if "--kev" in sys.argv:
        write("style.css", open(os.path.join(TMPL_DIR, "style.css")).read())
        write("404.html", render("404.html", active=None))
        write("robots.txt", open(os.path.join(TMPL_DIR, "robots.txt")).read())
        import kev as kev_mod
        kev_total = kev_mod.render_site(env, write, cards)
        print(f"kev section: {kev_total} CVEs")
        bad_links = lint_kev_links(cards)
        for rel, url, why in bad_links:
            print(f"KEV LINK FAIL {rel}: href/src {url!r} {why}", file=sys.stderr)
        bad_chips = lint_kev_chips()
        for rel, chip in bad_chips:
            print(f"KEV CHIP FAIL {rel}: full URL in chip {chip!r}", file=sys.stderr)
        if LINT_HITS or bad_links or bad_chips:
            print(f"KEV LINT FAIL: {len(LINT_HITS)} path-absolute + {len(bad_links)}"
                  f" kev link errors + {len(bad_chips)} chip errors - fix before publishing.",
                  file=sys.stderr)
            sys.exit(1)
        print(f"done (--kev): wrote {WROTE} files, {SKIPPED} unchanged.")
        return

    # --megapatch mode: megapatch-section-only build + scoped lints, used as
    # the megapatch job's pre-push verify (mirror of --kev).
    if "--megapatch" in sys.argv:
        write("style.css", open(os.path.join(TMPL_DIR, "style.css")).read())
        write("404.html", render("404.html", active=None))
        write("robots.txt", open(os.path.join(TMPL_DIR, "robots.txt")).read())
        import megapatch as mp_mod
        mp_total = mp_mod.render_site(env, write, cards)
        print(f"megapatch section: {mp_total} releases")
        bad_links = lint_megapatch_links(cards)
        for rel, url, why in bad_links:
            print(f"MEGAPATCH LINK FAIL {rel}: href/src {url!r} {why}", file=sys.stderr)
        bad_chips = lint_kev_chips("megapatch")
        for rel, chip in bad_chips:
            print(f"MEGAPATCH CHIP FAIL {rel}: full URL in chip {chip!r}", file=sys.stderr)
        if LINT_HITS or bad_links or bad_chips:
            print(f"MEGAPATCH LINT FAIL: {len(LINT_HITS)} path-absolute + "
                  f"{len(bad_links)} link errors + {len(bad_chips)} chip errors — "
                  f"fix before publishing.", file=sys.stderr)
            sys.exit(1)
        print(f"done (--megapatch): wrote {WROTE} files, {SKIPPED} unchanged.")
        return

    # --lint-only (leaf A architecture): source-level fail-closed lints for
    # the VPS publish gate — NO site render. The VPS no longer renders the
    # site (GitHub Actions does, via site-deploy.yml, which fails closed on
    # the full build). Render-dependent lints (internal links, backlinks,
    # path-absolute in HTML) run on the Actions builder instead.
    if "--lint-only" in sys.argv:
        cards_by_id = {c["id"]: c for c in cards}
        import cti as cti_mod
        cti_errs = cti_mod.validate_records(cti_mod.load_records())
        for e in cti_errs:
            print(f"CTI FAIL {e}", file=sys.stderr)
        import sigma as sigma_mod
        sigma_files = sorted(glob.glob(os.path.join(CTI_DIR, "*.sigma")))
        sigma_errs = []
        sigma_hashes = {}
        for f in _present(sigma_files):
            sigma_hashes[os.path.splitext(os.path.basename(f))[0]] = \
                sigma_mod.source_sha256(f)
            for e in sigma_mod.validate(f):
                sigma_errs.append(f"{os.path.basename(f)}: {e}")
        # Validation receipt (perf phase 1): the remote build runs minutes
        # later against identical content — a committed receipt lets it skip
        # 136 CLI re-validations. Written only when clean (a failing gate
        # aborts the publish, so a failing receipt can never land).
        if not sigma_errs:
            import json as _json
            receipt = sigma_mod.validation_receipt(sigma_hashes)
            rp = os.path.join(ENGINE, "data", sigma_mod.RECEIPT_NAME)
            try:
                old = open(rp).read() if os.path.exists(rp) else None
                new = _json.dumps(receipt, indent=1, sort_keys=True) + "\n"
                if old != new:
                    open(rp, "w").write(new)
            except OSError:
                pass
        for f in sorted(glob.glob(os.path.join(CTI_DIR, "*.splunk"))):
            sigma_errs += [f"{os.path.basename(f)}: {e}" for e in sigma_mod.validate_variant(f, "splunk")]
        for f in sorted(glob.glob(os.path.join(CTI_DIR, "*.kql"))):
            sigma_errs += [f"{os.path.basename(f)}: {e}" for e in sigma_mod.validate_variant(f, "kql")]
        for e in sigma_errs:
            print(f"SIGMA FAIL {e}", file=sys.stderr)

        import yara as yara_mod
        yara_errs = []
        for f in sorted(glob.glob(os.path.join(CTI_DIR, "*.yara"))):
            yara_errs += yara_mod.validate_yara(f)
        for e in yara_errs:
            print(f"YARA FAIL {e}", file=sys.stderr)
        prose_digest_errs = run_prose_gate(
            cards_by_id, datetime.now(timezone.utc).strftime("%Y-%m-%d"), log=print)
        for e in prose_digest_errs:
            print(f"PROSE FAIL {e}", file=sys.stderr)
        # Raw HTML in EVENT prose (2026-10-07: a backfill event's literal
        # `<img src=x>` sailed through lint-only and red-ed every deploy
        # for 12h — the remote link lint is fail-closed but the VPS gate
        # never saw it). Analyses self-heal via quarantine above; events
        # are source data with no requeue path, so this is fail-closed:
        # fix the file (payloads in code spans), never the gate.
        import prose_lint as _pl_mod
        html_errs = []
        for f in sorted(glob.glob(os.path.join(EVENTS_DIR, "*.md"))):
            try:
                with open(f, encoding="utf-8", errors="replace") as fh:
                    hits = _pl_mod.raw_html_hits(fh.read())
            except OSError:
                continue
            for tag in hits:
                html_errs.append(f"{os.path.basename(f)}: raw HTML {tag}")
        for e in html_errs:
            print(f"HTML FAIL {e}", file=sys.stderr)
        # Markdown cross-reference check (2026-10-07 follow-up to the
        # raw-HTML freeze: the other prose-link failure mode is
        # [text](stories/<slug>/) pointing at a story that does not exist
        # (or daily/<date>/ with no digest) — same red-deploy outcome,
        # checkable at source in milliseconds, no render needed. Merged
        # shells render redirects, so id-existence (not liveness) is the
        # bar, matching the remote check. Quarantined *.rejected-* digests
        # are inert and never gate a publish.
        story_ids = {os.path.splitext(os.path.basename(f))[0]
                     for f in glob.glob(os.path.join(STORIES_DIR, "*.json"))}
        digest_dates = {os.path.splitext(os.path.basename(f))[0]
                        for f in glob.glob(os.path.join(DIGESTS_DIR, "*.md"))
                        if ".rejected-" not in f}
        ref_errs = []
        ref_srcs = (glob.glob(os.path.join(ANALYSIS_DIR, "*.md"))
                    + glob.glob(os.path.join(EVENTS_DIR, "*.md"))
                    + [f for f in glob.glob(os.path.join(DIGESTS_DIR, "*.md"))
                       if ".rejected-" not in f])
        ref_errs = lint_md_refs(story_ids, digest_dates, ref_srcs)
        for e in ref_errs:
            print(f"REF FAIL {e}", file=sys.stderr)
        # Digest backlinks (2026-12-04): the remote build fails closed when a
        # digest links a story it does not render (lint_backlinks, run after
        # the render). Story-JSON existence is NOT that bar — a story whose
        # every event is unrenderable (low-trust without a verified provenance
        # stamp) or that the cold tier froze has a JSON file and no page, and
        # the push went through to a red deploy that left the whole site
        # stale. Same function the remote build reds on, so the VPS refuses
        # the push instead of the deploy failing hours later.
        backlink_errs = lint_backlinks(cards)
        for e in backlink_errs:
            print(f"BACKLINK FAIL {e}", file=sys.stderr)
        # Stray root-level HTML (2026-11-19): render-free and deterministic, so
        # the VPS gate can catch what only the remote link lint used to see.
        # A stray is committed scratch from the prod checkout — remove the file
        # (it is not site content); never widen the gate.
        stray = stray_root_html()
        for rel in stray:
            print(f"STRAY FAIL {rel}: root-level HTML the generator does not write "
                  f"(scraped page / scratch export — remove it, it is not site "
                  f"content; lint_links would red every deploy on its links)",
                  file=sys.stderr)
        errs = (len(cti_errs) + len(sigma_errs) + len(yara_errs)
                + len(prose_digest_errs) + len(html_errs) + len(ref_errs)
                + len(backlink_errs) + len(stray))
        if errs:
            print(f"LINT-ONLY FAIL: {len(cti_errs)} CTI + {len(sigma_errs)} Sigma "
                  f"+ {len(yara_errs)} YARA + {len(prose_digest_errs)} prose + "
                  f"{len(html_errs)} HTML + {len(ref_errs)} ref + "
                  f"{len(backlink_errs)} backlink + {len(stray)} stray "
                  f"root HTML errors.",
                  file=sys.stderr)
            sys.exit(1)
        print(f"lint-only: OK ({len(cards)} stories, {errs} errors)")
        return

    hot_cards = [c for c in cards if c["score"] >= HOT_THRESHOLD]

    manifest = {}
    manifest_path = os.path.join(ENGINE, "data", "manifest.json")
    if os.path.exists(manifest_path):
        manifest = json.load(open(manifest_path))
    digest_dates = sorted(
        os.path.splitext(f)[0] for f in os.listdir(DIGESTS_DIR)
        if f.endswith(".md") and re.fullmatch(r"\d{4}-\d{2}-\d{2}\.md", f)
    )
    story_days = {}
    # backlinks = FEATURED coverage only: a story is "covered in" a digest when the
    # digest's narrative links it OR its metadata lists it. The manifest day-assignment
    # (which the live engine extends with every ingested article) is NOT featured
    # coverage — it would backlink articles the digest never wrote about.
    for d in digest_dates:
        body = open(os.path.join(DIGESTS_DIR, d + ".md")).read()
        for s in re.findall(r"\]\(stories/([^/]+)/\)", body):
            story_days.setdefault(s, []).append(d)
        jp = os.path.join(DIGESTS_DIR, d + ".json")
        if os.path.exists(jp):
            meta = json.load(open(jp))
            for s in meta.get("stories", []):
                story_days.setdefault(s, []).append(d)
    for c in cards:
        days = sorted({x for x in story_days.get(c["id"], [])}, reverse=True)
        c["digests"] = [{"date": x, "url": f"daily/{x}/"} for x in days]
        ap = os.path.join(ENGINE, "data", "analysis", c["id"] + ".md")
        if os.path.exists(ap):
            c["analysis_html"] = sanitize(md_to_html(open(ap).read(), output_format="html5"))
        else:
            c["analysis_html"] = ""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    rfc_now = format_datetime(datetime.now(timezone.utc))

    # home = hot only, capped at 30 (a wall of 97 near-identical cards was
    # visual noise; "All stories" is one click away); when fewer than 2
    # stories clear the hot bar (quiet weekend), fall back to the top-30 so
    # the page is never empty — the quiet banner explains the state
    home_cards = (hot_cards if len(hot_cards) >= 2 else cards)[:30]
    quiet = len(hot_cards) < 2
    print(f"rendering {len(cards)} stories, {len(hot_cards)} hot, {len(home_cards)} on home...")

    write("index.html", render("index.html", active="index", og_url=site_url(""),
                               hero=home_cards[0] if home_cards else None,
                               cards=home_cards[1:],
                               quiet=quiet,
                               hot_threshold=HOT_THRESHOLD,
                               total_hot=len(hot_cards)))
    write("404.html", render("404.html", active=None))
    write("deploy.json", json.dumps(deploy_info(), indent=1))
    write("feeds/index.html", render("feeds.html", active="feeds", og_url=site_url("feeds/")))
    # Public source list: the OPML the ingest pass polls, rendered as a page so
    # readers can see (and import) exactly what we track (2026-11-13).
    source_feeds = load_source_feeds()
    activity = source_activity(events, source_feeds)
    for f in source_feeds:
        a = activity.get(f["host"]) or {}
        f["last_30d"] = a.get("n", 0)
        f["latest"] = a["latest"].strftime("%Y-%m-%d") if a.get("latest") else ""
    write("feeds/sources/index.html", render(
        "feeds-sources.html", active="feeds", og_url=site_url("feeds/sources/"),
        feeds=source_feeds,
        src_count=len(source_feeds),
        active_count=sum(1 for f in source_feeds if f["last_30d"]),
        total_30d=sum(f["last_30d"] for f in source_feeds)))
    try:
        write("feeds/sources.opml", open(FEEDS_OPML, encoding="utf-8").read())
    except OSError:
        pass          # no checked-in list on this checkout -> page still builds
    write("methodology/index.html", render("methodology.html", active=None, og_url=site_url("methodology/")))
    write("about/index.html", render("about.html", active=None, og_url=site_url("about/")))
    write("subscribe/index.html", render("subscribe.html", active="subscribe", og_url=site_url("subscribe/")))

    # CTI & detection tier: matrix + case pages
    import cti as cti_mod
    import sigma as sigma_mod
    import ioc as ioc_mod
    cti_records = cti_mod.load_records()
    cards_by_id_cti = {c["id"]: c for c in cards}
    # curated IOC set (built once, used by case sidecars, feeds and snapshots).
    # Built BEFORE the matrix now: the coverage table shows which cases carry
    # indicators, so the join has to exist when the matrix is built.
    iocs = ioc_mod.build_index(cards, events)
    curated_path = os.path.join(ENGINE, "data", "iocs-curated.json")
    if os.path.exists(curated_path):
        curated = {c["value"]: c for c in json.load(open(curated_path))}
        kept = [i for i in iocs if i["value"] in curated]
        for i in kept:
            i["reason"] = curated[i["value"]]["reason"]
        iocs = kept

    # Hoisted lookups (perf phase 1): techniques.json was re-read per
    # record (750x) and the IOC join scanned all IOCs per record.
    tech_by_id = cti_mod.load_techniques()
    iocs_by_story = {}
    for _ioc in iocs:
        for _s in _ioc.get("stories", []):
            iocs_by_story.setdefault(_s, []).append(_ioc)

    # Derive Splunk/KQL variants from the authored Sigma rules (deterministic —
    # never hand-written, so they cannot drift). Content-hash freshness
    # (perf phase 1): each present variant carries its source sha256, so an
    # unchanged rule costs two header regexes and zero subprocesses. The
    # Actions cache restores prior variants (keyed by rule content); a cold
    # build derives everything once. Variants stay build-derived and
    # untracked — a missing CLI or inexpressible rule keeps the old behavior
    # (that backend silently absent from output).
    #
    # ORDER MATTERS (fixed 2026-11-13): this loop used to run AFTER the CTI
    # section, but cti_intel() and the case pages read <slug>.splunk/.kql off
    # CTI_DIR at render time. On a clean clone (every CI build — the variants
    # are gitignored) nothing was derived yet, so every published case page
    # rendered EMPTY SPL/KQL sections and the coverage matrix flagged
    # splunk/kql as absent, even though the raw files were published. Verified
    # on the live site: 0 "Splunk SPL" blocks on a case page. Deriving first
    # makes the first build on a cold clone identical to the steady state.
    _fresh = _derived = 0
    for f in _present(sorted(glob.glob(os.path.join(CTI_DIR, "*.sigma")))):
        slug = os.path.splitext(os.path.basename(f))[0]
        sigma_text = open(f).read()
        # raw rule copy in the site output (write-if-changed downstream)
        write(f"cti/{slug}.sigma", sigma_text)
        _digest = sigma_mod.source_sha256(f)
        _cached = {}
        _stale = False
        for _ext in (".splunk", ".kql"):
            _vp = os.path.join(CTI_DIR, slug + _ext)
            try:
                _cur = open(_vp).read() if os.path.exists(_vp) else ""
            except OSError:
                _cur = ""
            if _cur and sigma_mod.variant_fresh_text(_cur, _digest):
                _cached[_ext] = _cur
            else:
                _stale = True
        if _stale:
            _derived += 1
            splunk, kql = sigma_mod.convert_variants(f)
            for _ext, _kind, _body in ((".splunk", "Splunk SPL", splunk),
                                      (".kql", "KQL", kql)):
                if _body is None:
                    continue
                _cached[_ext] = (sigma_mod.variant_header(slug, _kind, _digest)
                                 + _body + "\n")
                # Persist next to the .sigma so the next build's freshness
                # check (and the Actions cache save, which globs
                # engine/data/cti/*.splunk|*.kql) actually hits. Without this
                # every build re-derives every rule — see
                # sigma.persist_variant.
                sigma_mod.persist_variant(f, _ext, _cached[_ext])
        else:
            _fresh += 1
        for _ext, _text in _cached.items():
            write(f"cti/{slug}{_ext}", _text)
    print(f"sigma variants: {_fresh} fresh, {_derived} derived")


    def cti_intel(sid):
        """Published artifacts a CTI case actually carries. The coverage table
        shows these per case so an empty case page is visible before the click
        (2026-11-13: cases were listed with no signal, and most opened to
        empty Detections/IOC sections)."""
        return {
            "sigma": os.path.exists(os.path.join(CTI_DIR, sid + ".sigma")),
            "splunk": os.path.exists(os.path.join(CTI_DIR, sid + ".splunk")),
            "kql": os.path.exists(os.path.join(CTI_DIR, sid + ".kql")),
            "yara": os.path.exists(os.path.join(CTI_DIR, sid + ".yara")),
            "iocs": len(iocs_by_story.get(sid, [])),
        }

    intel_by_case = {sid: cti_intel(sid) for sid in cti_records}
    cti_matrix = cti_mod.build_matrix(
        cti_records, cards_by_id_cti, lambda sid: intel_by_case.get(sid, {}))
    cti_covered = cti_mod.all_covered(cti_matrix)
    write("cti/index.html", render("cti.html", active="cti", og_url=site_url("cti/"),
                                   matrix=cti_matrix, covered=cti_covered,
                                   INLINE_CASES=INLINE_CASES))
    for sid, r in cti_records.items():
        card = cards_by_id_cti.get(sid)
        texts = {}
        for suffix in (".sigma", ".splunk", ".kql", ".yara"):
            p = os.path.join(CTI_DIR, sid + suffix)
            texts[suffix.lstrip(".") + "_text"] = open(p).read() if os.path.exists(p) else ""
        rec_iocs = iocs_by_story.get(sid, [])
        write(f"cti/{sid}.ioc.json", json.dumps(rec_iocs, indent=1))
        # Story link: only when the story actually renders (live card, or
        # merged-away -> redirect page). Orphaned stories (all events dropped
        # by triage, no merged_into) render no page - the link would 404.
        story_url = ""
        if sid in cards_by_id_cti:
            story_url = f"stories/{sid}/"
        else:
            sp = os.path.join(STORIES_DIR, sid + ".json")
            if os.path.exists(sp) and json.load(open(sp)).get("merged_into"):
                story_url = f"stories/{sid}/"
        r = {**r, "confidence": cti_mod.confidence(r, card),
             "updated_at": r.get("updated_at", r.get("_generated", today)),
             "references": [u for u in r.get("references", [])
                            if store_safe_url(u)],   # LLM-authored refs: http/https only
             "attack": [{**t, "tactic_name": tech_by_id.get(t["id"], {}).get("tactic_name", "")}
                        for t in r.get("attack", [])],
             "iocs": rec_iocs, "story_url": story_url, **texts}
        write(f"cti/{sid}/index.html", render("cti_case.html", active=None, rec=r,
                                      og_url=site_url(f"cti/{sid}/")))

    # author-authored YARA rules: publish raw for defenders
    for f in sorted(glob.glob(os.path.join(CTI_DIR, "*.yara"))):
        slug = os.path.splitext(os.path.basename(f))[0]
        write(f"cti/{slug}.yara", open(f).read())

    # IOC feeds (curated set -> JSON/CSV/TXT/STIX + readable page)
    corroborated = [i for i in iocs if i["confidence"] == "corroborated"]
    reported = [i for i in iocs if i["confidence"] != "corroborated"]
    # Live observables lead the table (2026-10-25 audit Issue 3 / Rec 5): the
    # order used to be type/story-count, so six expired/revoked indicators sat
    # above every live one. Sort on the status/last_seen the page already
    # renders — active first, then newest — so a dead observable never leads.
    corroborated = ioc_mod.sort_by_liveness(corroborated)
    write("cti/iocs/index.html", render("iocs.html", active="cti", og_url=site_url("cti/iocs/"),
                                        iocs=iocs, corroborated=corroborated,
                                        reported=reported, generated=today))
    write("cti/iocs/iocs.json", json.dumps(iocs, indent=1))
    write("cti/iocs/iocs.csv", ioc_mod.to_csv(iocs))
    write("cti/iocs/iocs.txt", ioc_mod.to_txt(iocs))
    write("cti/iocs/iocs-stix.json", ioc_mod.to_stix(iocs, BASE_URL + "/"))

    # Tier 4: immutable daily STIX snapshots + latest pointer + index page
    import snapshots as snap_mod
    snap_dir = os.path.join(ROOT, "cti", "snapshots", today)
    snap_mod.write_snapshot(iocs, cti_records, BASE_URL + "/", snap_dir, today)
    latest = {"date": today, "url": site_url("cti/snapshots/" + today + "/")}
    write("cti/snapshots/latest.json", json.dumps(latest, indent=1))
    snap_manifest = json.load(open(os.path.join(snap_dir, "manifest.json")))
    write("cti/snapshots/" + today + "/index.html",
          render("snapshot_day.html", active="cti", snap=snap_manifest,
                          og_url=site_url(f"cti/snapshots/{today}/")))
    snap_index = [{"date": d, "m": m}
                  for d, m in snap_mod.list_snapshots(os.path.join(ROOT, "cti", "snapshots"))]
    write("cti/snapshots/index.html", render("snapshots.html", active="cti", og_url=site_url("cti/snapshots/"),
                                             snapshots=snap_index,
                                             latest=snap_manifest))

    # KEV catalog section (/kev/) — kevrichment data rendered in the Tia design
    # system; story pages cross-link enriched CVEs via the kev_cves join.
    # Timeline rows are built ONCE here and threaded through the kev section,
    # the sitemap and the candidates feed (perf 2026-11-13: three bare
    # cve_timeline.build() calls were ~35s of every build, each re-reading the
    # full event+story store for the same answer).
    import kev as kev_mod
    import cve_timeline as tl_mod
    tl_rows = tl_mod.build(today=datetime.now(timezone.utc).date())
    kev_total = kev_mod.render_site(env, write, cards, timeline_rows=tl_rows)
    print(f"  kev section: {kev_total} CVEs")

    # Mega Patch Tracker (/megapatch/) — monthly vendor mega-patch releases
    # from committed engine/data/megapatch data (cronman megapatch job).
    import megapatch as mp_mod
    mp_total = mp_mod.render_site(env, write, cards)
    print(f"  megapatch section: {mp_total} releases")

    write("style.css", open(os.path.join(TMPL_DIR, "style.css")).read())
    write("robots.txt", open(os.path.join(TMPL_DIR, "robots.txt")).read())

    derived = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "stories": [{
            "id": c["id"], "title": c["title"], "url": site_url(c["url"]),
            "score": c["score"], "sources": c["sources"], "cves": c["cves"],
            "reddit_signal": {"best_score": c["reddit"] or 0},
            "first_seen": c["first_seen"], "last_seen": c["last_seen"],
            "snippet": c["snippet"],
            "events": [{
                "kind": e["kind"], "title": e["title"], "source": e["source"],
                "url": e["url"], "published_at": e["published_at"],
            } for e in c["events"]],
        } for c in cards],
    }
    write("stories.json", json.dumps(derived, indent=1))

    # compact index for the all-stories page (JS-windowed render): card fields
    # only, snippet trimmed, no events arrays — ~300KB vs 1.46MB of DOM nodes
    write("stories-index.json", json.dumps([{
        "id": c["id"], "title": c["title"], "url": c["url"],
        "score": c["score"], "first_seen": c["first_seen"], "last_seen": c["last_seen"],
        "heat_label": c.get("heat_label", ""), "heat_class": c.get("heat_class", ""),
        "reddit": c.get("reddit") or 0, "last_seen_human": c.get("last_seen_human", ""),
        "snippet": c["snippet"][:220], "sources": c["sources"], "cves": c["cves"],
        "kev_cves": c.get("kev_cves", []),
        "mp_cves": c.get("mp_cves", []),
        "mp_links": c.get("mp_links", []),
        "card_sources": c["card_sources"], "sources_more": c["sources_more"],
        "card_cves": c["card_cves"], "cves_more": c["cves_more"],
    } for c in cards]))

    for c in cards:
        write(f"stories/{c['id']}/index.html", render("story.html", active=None, story=c,
                                       og_url=site_url(f"stories/{c['id']}/")))

    # stories merged away by the LLM triage gate keep their URL working through
    # redirects.json (one key per merge) + the 404 resolver, not through a
    # rendered stub page per merge — 3,085 such pages, ~780/month of growth,
    # 44% of every published story page (measured 2026-11-27). In-page links
    # never need the resolver: write() canonicalizes them (see redirects.py).
    write("redirects.json", json.dumps(redir_mod.published_map(STORY_CANON), indent=0) + "\n")
    years = sorted({c["first_seen"][:4] for c in cards}, reverse=True)
    months = [(i, __import__("calendar").month_name[i]) for i in range(1, 13)]
    write("stories/index.html", render("stories-all.html", active="all", og_url=site_url("stories/"),
                                       cards=sorted(cards, key=lambda c: c["last_seen"], reverse=True),
                                       total=len(cards),
                                       years=years, months=months))

    build_today = datetime.now(LOCAL_TZ).strftime("%Y-%m-%d")
    cards_by_id = {c["id"]: c for c in cards}

    def day_cards(date):
        """The stories the digest's narrative actually covered: the digest's explicit
        'stories' field (analyst-authored) if present, else the manifest stories with a
        backport event dated that day. Live engine events never inflate a digest's list."""
        meta = digest_meta.get(date, {})
        if meta.get("stories"):
            slugs = [s for s in meta["stories"] if s in cards_by_id]
        else:
            slugs = []
            for slug in manifest.get("stories_per_day", {}).get(date, []):
                sp = os.path.join(STORIES_DIR, slug + ".json")
                if not os.path.exists(sp):
                    continue
                stj = json.load(open(sp))
                if any(events.get(ref["event_id"]) and
                       ":" not in events[ref["event_id"]]["id"] and
                       events[ref["event_id"]]["published_at"][:10] == date
                       for ref in stj.get("events", [])):
                    slugs.append(slug)
        # frozen stories render no card (cold tier) — the manifest fallback
        # path above never needed a membership check before because every
        # event-bearing story got a card; now it does (KeyError otherwise).
        slugs = [s for s in slugs if s in cards_by_id]
        return sorted((cards_by_id[s] for s in slugs), key=lambda c: -c["score"])[:DIGEST_TOP_N]

    digest_meta = {}
    for d in digest_dates:
        mp = os.path.join(DIGESTS_DIR, d + ".json")
        if os.path.exists(mp):
            digest_meta[d] = json.load(open(mp))
    digests_meta = []
    for d in reversed(digest_dates):                      # newest first
        meta = digest_meta.get(d, {})
        md_content = strip_summary_echo(
            strip_provenance(
                open(os.path.join(DIGESTS_DIR, d + ".md")).read()),
            meta.get("summary", ""))
        analysis_html = digest_markers_html(
            sanitize(md_to_html(md_content, output_format="html5")))
        write(f"daily/{d}/index.html", render("daily.html", active="daily",
                                              og_url=site_url(f"daily/{d}/"), digest={
            "date": d,
            "headline": meta.get("headline") or f"Daily threat landscape — {d}",
            "summary": meta.get("summary", ""),
            "audio_url": podcast_audio_url(d),
            "analysis_html": analysis_html,
            "stories": [{
                "title": c["title"],
                "url": c["url"],
                "last_seen_human": c["last_seen_human"],
            } for c in day_cards(d)],
        }))
        digests_meta.append({"date": d, "url": f"daily/{d}/",
                             "headline": meta.get("headline") or f"Daily threat landscape — {d}",
                             "summary": meta.get("summary", "")})
    write("daily/index.html", render("daily-index.html", active="daily", og_url=site_url("daily/"), digests=digests_meta))
    # old-scheme redirects: posts/YYYY-MM-DD-daily-summary/ -> daily/YYYY-MM-DD/
    # targets are ABSOLUTE (relative meta-refresh URLs resolve against the page
    # path, not the base, in some browsers — verified broken)
    for d in digest_dates:
        write(f"posts/{d}-daily-summary/index.html",
              render("redirect.html", target_abs=site_url(f"daily/{d}/")))
    digest_date = digest_dates[-1] if digest_dates else build_today

    write("sitemap.xml", render("sitemap.xml", stories=cards,
                                kev_entries=kev_mod.kev_sitemap_entries(
                                    kev_mod.load_index(), rows=tl_rows),
                                megapatch_entries=mp_mod.sitemap_entries()))

    # feeds — MVP: all / hot / daily
    all_items = feed_all_items(cards)
    feeds = [
        ("feeds/feed-all.xml", "Tia N. List — Every article",
         f"The newest {FEED_ALL_LIMIT} articles, newest first.", "/feeds/feed-all.xml",
         all_items, rfc_now),
        ("feeds/feed-hot.xml", "Tia N. List — Hot stories",
         f"Stories scoring {HOT_THRESHOLD}+ on the hot ranking.", "/feeds/feed-hot.xml",
         feed_hot_items(cards), rfc_now),
        ("feeds/feed-daily.xml", "Tia N. List — Daily digest",
         "The daily threat landscape, one item per day.", "/feeds/feed-daily.xml",
         feed_daily_items(digest_dates, digest_meta), rfc_now),
        ("feeds/feed-kev.xml", "Tia N. List — KEV catalog",
         "New CISA KEV and ENISA EU KEV entries with kevrichment enrichment (90-day window); items name the list(s).", "/feeds/feed-kev.xml",
         kev_mod.feed_items(kev_mod.load_index()), rfc_now),
        ("feeds/feed-kev-candidates.xml", "Tia N. List — KEV candidates",
         "Exploited CVEs Tia's reporting is tracking that neither CISA KEV nor ENISA EU KEV has listed yet (the live candidate set).", "/feeds/feed-kev-candidates.xml",
         kev_mod.candidate_feed_items(tl_rows), rfc_now),
    ]
    for rel, title, desc, self_url, items, built in feeds:
        write(rel, render("feed.xml", feed={
            "title": title, "description": desc, "self": self_url,
            "last_build": built, "entries": items,
        }))

    print(f"done: wrote {WROTE} files, {SKIPPED} unchanged.")

    stray = stray_root_html()
    for rel in stray:
        print(f"STRAY FAIL {rel}: root-level HTML the generator does not write "
              f"(scraped page / scratch export — remove it, it is not site "
              f"content)", file=sys.stderr)
    bad_links = lint_links()
    for rel, url, why in bad_links:
        print(f"LINK FAIL {rel}: href/src {url!r} {why}", file=sys.stderr)
    bad_chips = lint_chips()
    for rel, chip in bad_chips:
        print(f"CHIP FAIL {rel}: full URL in chip {chip!r} (must be a domain)", file=sys.stderr)
    backlink_errs = lint_backlinks(cards)
    for e in backlink_errs:
        print(f"BACKLINK FAIL {e}", file=sys.stderr)
    import cti as cti_mod
    cti_errs = cti_mod.validate_records(cti_mod.load_records())
    for e in cti_errs:
        print(f"CTI FAIL {e}", file=sys.stderr)
    import sigma as sigma_mod
    sigma_errs = []
    # Fan-out (perf phase 1): same rationale as the lint-only loop.
    sigma_files = sorted(glob.glob(os.path.join(CTI_DIR, "*.sigma")))
    # Receipt fast path (perf phase 1): the VPS lint-only gate validated
    # identical content minutes ago and committed the receipt — skip CLI
    # re-validation for covered rules, validate only the uncovered ones.
    # Any doubt validates fully (failure mode is slowness, never unsound).
    sigma_hashes = {os.path.splitext(os.path.basename(f))[0]:
                    sigma_mod.source_sha256(f) for f in _present(sigma_files)}
    try:
        import json as _json2
        _receipt = _json2.load(open(os.path.join(
            ENGINE, "data", sigma_mod.RECEIPT_NAME)))
    except (OSError, ValueError):
        _receipt = None
    _cli = sigma_mod.cli_version()
    _rfiles = (_receipt.get("files") or {}) if isinstance(_receipt, dict) else {}
    # sigma.validate() = the same gate-grade check authors are told to run
    # (sigma-cli spec check, structural fallback only if the CLI is gone).
    sigma_errs = []
    if sigma_mod.receipt_covers(_receipt, sigma_hashes, _cli):
        print(f"sigma: receipt covers {len(sigma_hashes)} rules "
              f"(cli {_cli}) — skipped re-validate")
    else:
        for f in _present(sigma_files):
            _slug = os.path.splitext(os.path.basename(f))[0]
            if _rfiles.get(_slug) == sigma_hashes[_slug]:
                continue
            for e in sigma_mod.validate(f):
                sigma_errs.append(f"{os.path.basename(f)}: {e}")
    for f in sorted(glob.glob(os.path.join(CTI_DIR, "*.splunk"))):
        sigma_errs += [f"{os.path.basename(f)}: {e}" for e in sigma_mod.validate_variant(f, "splunk")]
    for f in sorted(glob.glob(os.path.join(CTI_DIR, "*.kql"))):
        sigma_errs += [f"{os.path.basename(f)}: {e}" for e in sigma_mod.validate_variant(f, "kql")]
    # per-file lines, so the failure excerpt names the offending rule instead of
    # only a count (2026-09-10: a bare "2 Sigma errors" needed manual
    # reproduction to identify the two files).
    for e in sigma_errs:
        print(f"SIGMA FAIL {e}", file=sys.stderr)
    import yara as yara_mod
    yara_errs = []
    for f in sorted(glob.glob(os.path.join(CTI_DIR, "*.yara"))):
        yara_errs += yara_mod.validate_yara(f)
    for e in yara_errs:
        print(f"YARA FAIL {e}", file=sys.stderr)
    # prose gate runs after the existing lints: link/path errors surface first
    prose_digest_errs = run_prose_gate(cards_by_id, today, log=print)
    for e in prose_digest_errs:
        print(f"PROSE FAIL {e}", file=sys.stderr)
    if (LINT_HITS or stray or bad_links or bad_chips or backlink_errs or cti_errs
            or sigma_errs or yara_errs or prose_digest_errs):
        print(f"LINT FAIL: {len(LINT_HITS)} path-absolute + {len(bad_links)} unresolvable"
              f" internal URL(s) + {len(bad_chips)} URL-in-chip + {len(backlink_errs)}"
              f" backlink errors + {len(cti_errs)} CTI errors + {len(sigma_errs)}"
              f" Sigma errors + {len(yara_errs)} YARA errors + {len(prose_digest_errs)}"
              f" prose errors + {len(stray)} stray root HTML — fix before publishing.",
              file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
