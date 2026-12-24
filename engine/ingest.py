#!/usr/bin/env python3
"""Tia Storyline — hourly ingest: native RSS polling + reddit (Arctic Shift)
+ Hacker News.

Hacker News is a SIGNAL-ONLY community source (owner decision 2026-11-30):
stories are written to data/hn.json for score.hot_score's URL match and are
never promoted to events.

Leaf A (docs/vps-migration.md): miniflux replaced by a stdlib poller over
engine/feeds/cyber.opml (the curated cyber feed list). Dedup = bounded seen-ring of
content-hashed feed+guid + a one-time cutover timestamp (the miniflux backlog
is never re-ingested). Event ids: rss:<sha1>. The two ex-crawler hosts
(bleepingcomputer, securityweek) still get best-effort full-article text;
the remaining feeds consume RSS content as-is — exactly what miniflux stored.

Reddit is read through the Arctic Shift archive (no OAuth: the owner will not
register an app, and Reddit's own .rss endpoints are gone — 2026-11-30 probe:
r/cybersecurity .rss 404, r/netsec .rss 429, hot.json/api/old.reddit 403, all
15 redlib mirrors dead or JS-challenged, rss-bridge 500, PullPush 48 days
frozen). Arctic Shift is a THIRD-PARTY archive, so durability is never assumed:
a failed call, or a sub whose newest post is older than REDDIT_STALE_H, is
degraded input — the cached snapshot for that sub is kept and nothing is
written stale or empty.

Watermark/dedup lives in engine/data/state.json (rss_seen ring, rss_cutover_ts,
seen_reddit). New events are written to data/events/ (md + json) and their ids
queued in data/new-events.json for merge.py to cluster.

Usage: python3 ingest.py [--hours N]
"""
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from build_registry import clean_title, domain_of  # noqa: E402

ENGINE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ENGINE, "data")
EVENTS = os.path.join(DATA, "events")
STATE = os.path.join(DATA, "state.json")
QUEUE = os.path.join(DATA, "new-events.json")
REDDIT = os.path.join(DATA, "reddit.json")
# Reddit is a FULL source now, not just a hot-score signal: posts with an
# outbound article link are promoted to events (queued for merge clustering
# like miniflux entries); link-less posts stay signal-only.
REDDIT_SUBS = ("cybersecurity", "netsec")
# Arctic Shift archive (owner decision 2026-11-30): the only viable non-OAuth
# route from a 9-candidate probe. Measured 2026-11-30: JSON in 1.5-1.8 s,
# limit=100 works, ~60 req/min limiter, newest post minutes old.
ARCTIC_URL = ("https://arctic-shift.photon-reddit.com/api/posts/search"
              "?subreddit={sub}&limit={limit}")
REDDIT_LIMIT = 100
REDDIT_STALE_H = 6.0        # a sub whose newest post is older than this is
                            # degraded: the archive went quiet, so the cached
                            # snapshot is the better input (never publish
                            # a stale or empty file over a good one).
REDDIT_INTER_FEED_S = 2.0   # the 60 s RSS gap is gone (that was Reddit's
                            # limiter); Arctic Shift only needs a small gap
                            # between the two subs.
UA = "tia-storyline/1.0"
CVE_RE = re.compile(r"CVE-\d{4}-\d{4,7}", re.IGNORECASE)
LOOKBACK_H = 48
REDDIT_WINDOW = 500
# Hacker News community signal (owner decision 2026-11-30, fb5609a07032): a
# second, INDEPENDENT community source at EQUAL weight to reddit while the
# reddit route is rebuilt. Signal-only by design — HN submissions never become
# events and no score weight is added here: score.hot_score's existing URL
# match already gives a matched story the flat +0.4 a reddit post earns.
HN = os.path.join(DATA, "hn.json")
HN_API = "https://hn.algolia.com/api/v1/search_by_date"
HN_PER_PAGE = 1000
HN_PAGES = 5                # page=0..4, stop early on a short page
HN_LOOKBACK_H = 24          # per run
HN_WINDOW_H = 72            # rolling file window
HN_CAP = 2000               # newest entries kept in hn.json

SCRIPT_RANGES = [("ko", re.compile(r"[\uAC00-\uD7AF]")), ("ja", re.compile(r"[\u3040-\u30FF]")),
                 ("zh", re.compile(r"[\u4E00-\u9FFF]")), ("ru", re.compile(r"[\u0400-\u04FF]")),
                 ("ar", re.compile(r"[\u0600-\u06FF]")), ("he", re.compile(r"[\u0590-\u05FF]")),
                 ("el", re.compile(r"[\u0370-\u03FF]")), ("hi", re.compile(r"[\u0900-\u097F]"))]


def detect_lang(text):
    """Dominant non-Latin script -> language code; 'en' for Latin content."""
    counts = {name: len(rx.findall(text)) for name, rx in SCRIPT_RANGES}
    total = sum(counts.values())
    if total == 0:
        return "en"
    best = max(counts, key=counts.get)
    return best if counts[best] / max(1, len(text)) > 0.08 else "en"


def norm_dt(s):
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    except ValueError:
        return s          # malformed feed date — pass through, never crash ingest


# ── mint-slug hygiene (2026-11-18 audit Issue 6 / Recommendation 5) ─────────
# A gbhackers affiliate family mints stories from headlines like "11 Cloud
# Email Security ...: The 2026 Buyer's Verdict Guide", producing URLs such as
# /stories/11-cloud-email-security-... — a count, not a story name. The slug
# guard is deliberately narrow: a numeric LEAD that merely counts items in a
# roundup stays legal ("13 Malicious NuGet Packages ..."), but a numeric lead
# plus a generic buyer's-guide phrase is refused at mint time. Empty and
# all-digit slugs are refused too. Existing published ids are left alone
# (no redirect migration in this fix); the guard only stops new mints.
BUYER_GUIDE_RE = re.compile(
    r"\bbuyer(?:['\u2019]?s)?\b[\s-]*(?:verdict[\s-]*)?guide\b", re.I)
NUMERIC_SLUG_LEAD_RE = re.compile(r"^\d+-")


def reject_mint_slug(title, slug):
    """True when a candidate story slug must NOT mint a story.

    Pure: no network, no store access. Callers use it at BOTH mint sites
    (merge.build_slug and triage._slugify) so a rejected title never becomes
    a live /stories/<id>/ page.
    """
    if not slug or slug.isdigit():
        return True
    return bool(NUMERIC_SLUG_LEAD_RE.match(slug)
                and BUYER_GUIDE_RE.search(title or ""))


# A padded feed date >24h ahead of ingest time is not a publish time: it made
# audit.hourly_fresh read a NEGATIVE age and go green while the sources had
# stalled (2026-11-17 audit Issue 3 / Rec 4). Clamp the date used by the store
# to ingest time and keep the feed's own value in `published_at_feed`.
FUTURE_DATE_MAX_H = 24
FUTURE_DATE_FIELD = "published_at_feed"


def clamp_future_published_at(value, now=None):
    """Return (published_at, original_feed_value_or_None) for an incoming
    feed date. More than FUTURE_DATE_MAX_H hours ahead of `now` means the
    feed's date is unusable: the store gets `now` and the original is kept
    separately for forensics (never silently discarded). Within the window
    the source value passes through normalised, with no extra field.
    Malformed dates keep the existing pass-through behavior."""
    now = now or datetime.now(timezone.utc)
    if not value:
        return now.isoformat().replace("+00:00", "Z"), None
    original = str(value)
    try:
        dt = datetime.fromisoformat(original.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return original, None             # never crash ingest on a bad date
    norm = dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    if (dt - now).total_seconds() > FUTURE_DATE_MAX_H * 3600:
        return now.isoformat().replace("+00:00", "Z"), original
    return norm, None


def strip_html(content, max_chars=1500):
    # Some feeds (e.g. CCyber advisories via malware.news) deliver their body
    # ENTITY-ENCODED — literal "&lt;div&gt;" text, not tags, sometimes double-
    # encoded ("&amp;nbsp;") — so unescape until stable BEFORE the tag regexes,
    # or the junk lands in content_md and shows up in card snippets.
    text = content or ""
    while True:
        nxt = html.unescape(text)
        if nxt == text:
            break
        text = nxt
    text = re.sub(r"<br\s*/?>", "\n", text)
    text = re.sub(r"</?(p|div|li|h[1-6]|tr|blockquote)\b[^>]*>", "\n", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_chars]


MARKETING_BLOCKS = [
    # malware.news affiliate block ("Introduction to Malware Binary Triage (IMBT)
    # Course ... no extra cost to you.")
    re.compile(r"(?:Key Points\s+)?Introduction to Malware Binary Triage \(IMBT\)"
               r" Course.*?no extra cost to you\.?\s*", re.S | re.I),
    re.compile(r"\b(?:Get|Save)\s+\d+%\s+off using coupon code[^\n]*", re.I),
    re.compile(r"\bcoupon code:?\s+[A-Z0-9]+\b[^\n]*", re.I),
    re.compile(r"\bMWNEWS\d+\b[^\n]*", re.I),
    re.compile(r"\baffiliate link[^\n]*", re.I),
    re.compile(r"^\s*Key Points\s+", re.I),
    # SecurityWeek nav + newsletter block
    re.compile(r"SECURITYWEEK NETWORK:.*?what are you looking for\??\s*", re.S | re.I),
    re.compile(r"SecurityWeek Daily Briefing Newsletter.*?Unsubscribe at any time\.?\s*(Close\s*)?", re.S | re.I),
    re.compile(r"SecurityWeek Email Briefing.*?Unsubscribe at any time\.?\s*(Close\s*)?", re.S | re.I),
    # generic newsletter/read-more boilerplate across outlets
    re.compile(r"\bSubscribe to the \w+(?: Email)? Briefing\b[^\n]*", re.I),
    re.compile(r"\b(?:Sign up|Subscribe) to our (?:free |daily )?newsletter\b[^\n]*", re.I),
    re.compile(r"\bAdvertisement\.? Scroll to continue reading\.?\s*", re.I),
    re.compile(r"^\s*(?:Advertisement|Advertisement\.)\s*$", re.I),
    re.compile(r"\bUnsubscribe at any time\.?\s*(Close\s*)?", re.I),
    re.compile(r"^\s*Close\s*$", re.I),
]


def strip_marketing(text):
    """Deterministically remove known marketing/affiliate boilerplate from article
    bodies (e.g. the malware.news course promo appended to every post)."""
    if not text:
        return text
    for rx in MARKETING_BLOCKS:
        text = rx.sub("", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text


def load_state():
    if os.path.exists(STATE):
        return json.load(open(STATE))
    return {"last_miniflux_id": 0, "seen_reddit": []}


def save_state(st):
    json.dump(st, open(STATE, "w"), indent=1)


# --- native RSS polling (replaces miniflux — docs/vps-migration.md leaf A) ---

FEEDS_OPML = os.path.join(ENGINE, "feeds", "cyber.opml")
FETCH_WORKERS = 8          # IO-only parallelism (AGENTS rule: never parallel pi)
FETCH_TIMEOUT = 15
RSS_WINDOW = 2000          # seen-guid ring buffer
# Feeds whose content miniflux historically upgraded via its crawler — keep
# fetching best-effort full article text for just these (every other feed
# consumes its RSS content as-is; their scraper config: SecurityWeek
# div.zox-post-body, BleepingComputer default readability).
# therecord.media added 2026-11-18: its feed ships one-paragraph teasers
# (130-260 chars), so 71% of its kept events were sub-200c stubs and the
# audit's ingest_noise invariant failed; the article pages read cleanly
# (2.0-2.7k chars of prose) through the same paragraph join.
FULL_TEXT_HOSTS = ("bleepingcomputer.com", "securityweek.com",
                   "therecord.media")


def _load_feed_urls(path=None):
    """OPML -> [(xml_url, title)] — the cyber category export, checked in."""
    path = path or FEEDS_OPML          # module attr at CALL time (tests patch it)
    tree = ET.parse(path)
    out = []
    for o in tree.iter("outline"):
        url = o.get("xmlUrl")
        if url:
            out.append((url, o.get("title") or o.get("text") or url))
    if not out:
        raise RuntimeError(f"no feeds in {path}")
    return out


def _fetch(url, timeout=FETCH_TIMEOUT):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _child_text(el, localname):
    """Namespace-proof text lookup by local tag name (content:encoded etc.)."""
    for child in el.iter():
        if child.tag.rsplit("}", 1)[-1] == localname and child.text:
            return child.text.strip()
    return ""


# XML 1.0 forbids C0 controls other than tab/LF/CR outright, and a declaration
# may not be preceded by whitespace. Real publisher feeds ship both: two
# sources in the OPML were failing every hour on parser strictness alone, not
# on being dead (2026-10-31 audit).
_XML_ILLEGAL = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_XML_BOM = b"\xef\xbb\xbf"


def _sanitize_xml(xml_bytes):
    """Strip a leading BOM/blank lines and C0 controls ET refuses to parse.

    paloaltonetworks.com/blog/prisma-cloud/feed/ answers with a literal newline
    before its `<?xml ...?>` declaration ("XML or text declaration not at
    start of entity: line 2, column 0") and rapid7.com/rss.xml embeds a raw
    vertical tab inside a <description> ("not well-formed (invalid token):
    line 384, column 37"). Both documents are otherwise well-formed, so
    recover the source instead of dropping it.
    """
    if isinstance(xml_bytes, str):
        xml_bytes = xml_bytes.encode("utf-8", "replace")
    if xml_bytes.startswith(_XML_BOM):
        xml_bytes = xml_bytes[len(_XML_BOM):]
    return _XML_ILLEGAL.sub(b"", xml_bytes.lstrip(b" \t\r\n"))


def _parse_feed(xml_bytes):
    """RSS 2.0 + Atom -> entry dicts (stdlib ET, same style as ingest_reddit)."""
    root = ET.fromstring(_sanitize_xml(xml_bytes))
    entries = []
    for el in root.iter():
        local = el.tag.rsplit("}", 1)[-1]
        if local == "item":                                   # RSS 2.0
            link = _child_text(el, "link")
            entries.append({
                "guid": _child_text(el, "guid") or link,
                "link": link,
                "title": _child_text(el, "title"),
                "published": _child_text(el, "pubDate") or _child_text(el, "date"),
                "content": _child_text(el, "encoded") or _child_text(el, "description"),
            })
        elif local == "entry":                                # Atom
            link = ""
            for l in el.iter():
                if l.tag.rsplit("}", 1)[-1] == "link" and l.get("rel") in (None, "alternate"):
                    link = l.get("href") or ""
                    break
            entries.append({
                "guid": _child_text(el, "id") or link,
                "link": link,
                "title": _child_text(el, "title"),
                "published": _child_text(el, "published") or _child_text(el, "updated"),
                "content": _child_text(el, "content") or _child_text(el, "summary"),
            })
    return entries


def _parse_datetime(s):
    """RFC822 (RSS) or ISO8601 (Atom) -> aware datetime | None."""
    if not s:
        return None
    s = s.strip()
    try:
        from email.utils import parsedate_to_datetime
        dt = parsedate_to_datetime(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        pass
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        # Date-only ISO strings (e.g. Swiss federal news: "2026-12-16") parse
        # naive; normalize to UTC so the 48h window/sort never mixes naive and
        # aware datetimes.
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _entry_id(feed_url, e):
    raw = f"{feed_url}|{e['guid'] or e['link']}"
    return "rss:" + hashlib.sha1(raw.encode()).hexdigest()[:16]


def _canonical_gbhackers_url(url):
    """Canonical article URL for gbhackers.com links, or None to drop.

    cti-pass ref-liveness (2026-10-17 owner decision e8c64d8b78e0): ~36% of
    tracked gbhackers refs are dead vs ~9% overall — feed/host variants
    (www.) and non-article paths keep entering citations as corroboration.
    WordPress article permalinks are exactly one path segment on the bare
    host with a trailing slash, so: other hosts pass through untouched, the
    www variant canonicalizes to bare, and anything that is not a
    single-segment article path (feed/paging/taxonomy/author links, ?p=
    stubs, queries, fragments) is dropped before it can become an event.
    Pure: string in, string-or-None out (no network, no liveness check)."""
    from urllib.parse import urlsplit
    try:
        p = urlsplit((url or "").strip())
    except ValueError:
        return None
    if p.netloc.lower() not in ("gbhackers.com", "www.gbhackers.com"):
        return url                      # not ours — untouched
    segs = [s for s in p.path.split("/") if s]
    if len(segs) != 1 or p.query or p.fragment:
        return None                     # non-article path: drop
    # functional endpoints share the single-segment shape (/feed/ is the
    # feed index itself) — never article slugs.
    if segs[0].lower() in ("feed", "comments", "search", "author",
                            "category", "tag", "page", "wp-json",
                            "xmlrpc", "wp-admin", "login"):
        return None
    return f"https://gbhackers.com/{segs[0]}/"


def _fetch_full_text(url):
    """Readability-lite for the two ex-crawler hosts: join article <p> text.
    Best-effort — None on any failure, caller falls back to RSS content."""
    try:
        page = _fetch(url).decode("utf-8", "replace")
    except Exception:
        return None
    page = re.sub(r"<(script|style|nav|footer|header|form)[^>]*>.*?</\1>",
                  " ", page, flags=re.S | re.I)
    paras = [re.sub(r"<[^>]+>", " ", p)
             for p in re.findall(r"<p[^>]*>(.*?)</p>", page, flags=re.S | re.I)]
    paras = [re.sub(r"\s+", " ", p).strip() for p in paras]
    paras = [p for p in paras if len(p) > 40]
    return "\n\n".join(paras)[:6000] if paras else None


def _poll_feed(feed_url, hours):
    """Fetch + parse one feed -> (entries within window, error|None)."""
    try:
        entries = _parse_feed(_fetch(feed_url))
    except Exception as e:
        return [], str(e)
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    keep = []
    for e in entries:
        dt = _parse_datetime(e["published"])
        e["dt"] = dt
        # date-less entries: keep (the seen-ring dedups them)
        if dt is None or dt >= cutoff:
            keep.append(e)
    return keep, None


def ingest_rss(st, hours):
    """Poll cyber.opml natively. Dedup = seen-ring of content-hashed
    feed+guid + one-time cutover timestamp (pre-cutover backlog is never
    re-ingested). Writes events identically to the old miniflux path."""
    feeds = _load_feed_urls()
    seen_list = list(st.get("rss_seen", []))
    seen_set = set(seen_list)
    now = datetime.now(timezone.utc)
    if not st.get("rss_cutover_ts"):
        st["rss_cutover_ts"] = now.isoformat().replace("+00:00", "Z")
    cutoff = datetime.fromisoformat(st["rss_cutover_ts"].replace("Z", "+00:00"))

    new_ids, errors, candidates = [], [], []
    dropped_noncanonical = 0
    with ThreadPoolExecutor(max_workers=FETCH_WORKERS) as pool:
        results = pool.map(lambda u: _poll_feed(u, hours), [f for f, _ in feeds])
        for (feed_url, _t), (entries, err) in zip(feeds, results):
            if err:
                errors.append(f"{domain_of(feed_url)}: {err}")
            for e in entries:
                e["feed"] = feed_url
                candidates.append(e)

    for e in sorted(candidates, key=lambda x: x.get("dt") or now):
        eid = _entry_id(e["feed"], e)
        if eid in seen_set:
            continue
        seen_set.add(eid)
        seen_list.append(eid)
        dt = e.get("dt")
        if dt is not None and dt < cutoff:
            continue                       # pre-cutover backlog — never re-ingest
        title = clean_title(e["title"] or "")
        url = _canonical_gbhackers_url(e["link"] or "")
        if url is None:
            dropped_noncanonical += 1
            continue                # non-article gbhackers path — never an event
        content = e["content"] or ""
        host = domain_of(url).lower()
        if url and any(h in host for h in FULL_TEXT_HOSTS):
            full = _fetch_full_text(url)
            if full:
                content = full
        body = strip_marketing(strip_html(content))
        cves = sorted({c.upper() for c in CVE_RE.findall(title + " " + body)})
        published, feed_published = clamp_future_published_at(
            e["dt"].isoformat() if e.get("dt") else None, now)
        meta = {"id": eid, "title": title, "kind": "pending",
                "source": domain_of(url), "url": url,
                "published_at": published,
                "cves": cves, "lang": detect_lang(title + " " + body)}
        if feed_published is not None:
            meta[FUTURE_DATE_FIELD] = feed_published
        with open(os.path.join(EVENTS, eid + ".md"), "w") as f:
            f.write(body + "\n")
        json.dump(meta, open(os.path.join(EVENTS, eid + ".json"), "w"),
                  indent=1)
        new_ids.append(eid)

    if len(seen_list) > RSS_WINDOW:
        seen_list = seen_list[-RSS_WINDOW:]
    st["rss_seen"] = seen_list
    st["rss_last_fetch"] = {"ok": len(feeds) - len(errors), "errors": len(errors)}
    if errors:
        print(f"rss fetch errors ({len(errors)}): " + "; ".join(errors[:3]),
              file=sys.stderr)
    if dropped_noncanonical:
        print(f"rss dropped {dropped_noncanonical} non-canonical "
              f"gbhackers links", file=sys.stderr)
    return new_ids



def fetch_arctic(sub, limit=REDDIT_LIMIT, timeout=30):
    """GET one subreddit's newest posts from the Arctic Shift archive.

    Third-party Reddit mirror: keyless JSON, ~60 req/min. Raises on any
    HTTP/JSON error — the caller treats that as degraded input (cached
    snapshot kept), never as a run failure. Tests inject this function.
    """
    req = urllib.request.Request(ARCTIC_URL.format(sub=sub, limit=limit),
                                 headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _reddit_iso(post):
    """created_utc (epoch seconds) -> ISO-Z; None when unusable."""
    try:
        ts = float(post.get("created_utc"))
    except (TypeError, ValueError):
        return None
    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace(
        "+00:00", "Z")


def _reddit_article_url(post):
    """Outbound article link for a post, or None for signal-only posts.

    Mapping rule (owner decision 2026-11-30): prefer url_overridden_by_dest
    (the outbound target of a link post); fall back to url only for non-self
    posts whose url is not Reddit itself — a self post's url is its own
    permalink, which must never be minted as an event (today's behaviour).
    """
    dest = (post.get("url_overridden_by_dest") or "").strip()
    if dest:
        return dest
    url = (post.get("url") or "").strip()
    if not url or post.get("is_self"):
        return None
    if "reddit.com" in url or "redd.it" in url:
        return None
    return url


def ingest_reddit(st):
    """Fetch the newest r/cybersecurity + r/netsec posts from the Arctic
    Shift archive; write data/reddit.json (signal layer) AND promote
    link-posts to events (queued for merge like RSS entries).
    Returns (post_count, new_event_ids).

    FAIL SAFE: a failed call, a malformed payload or a sub whose newest post
    is older than REDDIT_STALE_H marks that sub degraded — cached posts for
    it are re-published (no duplicate events: they are already in the
    seen-ring), and an empty result never overwrites the existing file.
    """
    posts = []          # signal layer (reddit.json shape)
    new_ids = []        # promoted event ids for the merge queue
    seen_set = set(st.get("seen_reddit", []))
    seen_list = st.get("seen_reddit", [])
    seen_urls = set()
    fetch_errors = 0
    failed_subs = set()
    live_posts = 0      # posts from subs that answered fresh this run
    newest_h = None     # youngest post age across the subs that answered
    try:
        cached = json.load(open(REDDIT)) if os.path.exists(REDDIT) else []
        if not isinstance(cached, list):
            cached = []
    except (OSError, ValueError):
        cached = []
    now = datetime.now(timezone.utc)
    for idx, sub in enumerate(REDDIT_SUBS):
        if idx:
            time.sleep(REDDIT_INTER_FEED_S)
        try:
            payload = fetch_arctic(sub)
            items = payload.get("data") if isinstance(payload, dict) else payload
            if not isinstance(items, list) or not items:
                raise ValueError("no posts in response")
            ages = []
            for p in items:
                iso = _reddit_iso(p)
                if iso:
                    ages.append((now - datetime.fromisoformat(
                        iso.replace("Z", "+00:00"))).total_seconds() / 3600)
            if not ages:
                raise ValueError("no usable created_utc in response")
            sub_newest_h = min(ages)
            if sub_newest_h > REDDIT_STALE_H:
                raise ValueError(
                    f"newest post is {sub_newest_h:.1f}h old "
                    f"(> {REDDIT_STALE_H:.0f}h) — archive looks stalled")
        except Exception as e:  # noqa: BLE001 — network/HTTP/JSON/stale
            fetch_errors += 1
            failed_subs.add(sub)
            print(f"reddit DEGRADED ({sub}): {e} — serving cached signal "
                  f"for this sub, file left untouched", file=sys.stderr)
            continue
        newest_h = sub_newest_h if newest_h is None else min(
            newest_h, sub_newest_h)
        for post in items:
            pid = (post.get("name") or "").strip()
            if not pid and post.get("id"):
                pid = "t3_" + str(post["id"]).strip()
            title = (post.get("title") or "").strip()
            article_url = _reddit_article_url(post)
            key = pid or (article_url or title[:40])
            if not key or key in seen_set:
                continue
            seen_set.add(key)
            seen_list.append(key)
            live_posts += 1
            pub, feed_pub = clamp_future_published_at(_reddit_iso(post), now)
            # one event per article per run — two subs posting the same
            # link must not double-count
            if article_url and article_url.lower() in seen_urls:
                article_url_dupe = True
            else:
                article_url_dupe = False
            if article_url:
                seen_urls.add(article_url.lower())
            posts.append({"id": pid, "title": title, "sub": sub,
                          "article_url": article_url,
                          "published_at": pub})
            # ── promotion: link-posts become events ──
            if not article_url or article_url_dupe:
                continue
            eid = "rd:" + re.sub(r"[^A-Za-z0-9_-]", "",
                                 pid or article_url)[:40]
            if not eid[3:]:
                continue
            body = strip_html(post.get("selftext") or "", max_chars=800)
            ev = {"id": eid,
                  "title": clean_title(title) or title[:140],
                  "kind": "pending",
                  "source": domain_of(article_url),
                  "url": article_url,
                  "published_at": pub,
                  "cves": sorted({c.upper() for c in CVE_RE.findall(
                      title + " " + body)}),
                  "lang": detect_lang(title + " " + body)}
            if feed_pub is not None:
                ev[FUTURE_DATE_FIELD] = feed_pub
            with open(os.path.join(EVENTS, eid + ".md"), "w") as f:
                f.write((body + "\n\n" if body else "") +
                        f"via reddit r/{sub}: {title}\n")
            json.dump(ev, open(os.path.join(EVENTS, eid + ".json"), "w"),
                      indent=1)
            new_ids.append(eid)
    # trim from the FRONT (insertion order), not set order
    if len(seen_list) > REDDIT_WINDOW:
        seen_list = seen_list[-REDDIT_WINDOW:]
        seen_set = set(seen_list)
    if failed_subs and cached:
        for p in cached:
            if isinstance(p, dict) and p.get("sub") in failed_subs:
                posts.append(p)
    st["seen_reddit"] = seen_list
    st["reddit_last_fetch"] = {
        "ok": len(REDDIT_SUBS) - fetch_errors,
        "errors": fetch_errors,
        "source": "arctic-shift",
        "newest_age_min": None if newest_h is None else round(newest_h * 60, 1),
    }
    # Never blank or stale-out the signal layer. A run where every sub
    # degraded re-publishes cached posts internally but must not rewrite the
    # file (that would push a stale snapshot forward or blank it when there
    # is no cache); an empty result leaves the existing file alone.
    if live_posts:
        json.dump(posts, open(REDDIT, "w"), indent=1)
    return len(posts), new_ids


def fetch_hn(page=0, lookback_h=HN_LOOKBACK_H, timeout=30):
    """GET one page of HN stories from Algolia (keyless, no auth).

    Raises on any HTTP/JSON error — the caller keeps the previous hn.json
    rather than blanking the signal layer. Tests inject this function.
    """
    cutoff = int(time.time() - lookback_h * 3600)
    query = urllib.parse.urlencode({
        "tags": "story",
        "hitsPerPage": HN_PER_PAGE,
        "page": page,
        "numericFilters": f"created_at_i>{cutoff}",
    })
    req = urllib.request.Request(f"{HN_API}?{query}",
                                 headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _hn_iso(hit):
    """created_at_i (epoch seconds) -> ISO-Z; None when unusable."""
    try:
        ts = float(hit.get("created_at_i"))
    except (TypeError, ValueError):
        return None
    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace(
        "+00:00", "Z")


def ingest_hn(st):
    """Hacker News community signal -> data/hn.json (SIGNAL-ONLY).

    Owner decision 2026-11-30 (fb5609a07032): HN is a second community source
    at EQUAL weight to reddit — submissions are never promoted to events and
    no weight is added here; score.hot_score's existing article_url match
    supplies the same flat +0.4. Only stories with an external url are kept
    (text/self posts carry no matchable target). The file is trimmed to the
    newest HN_CAP entries inside a rolling HN_WINDOW_H window so it cannot
    grow unbounded.

    Degraded behaviour mirrors reddit: a fetch error keeps the previous
    hn.json untouched and prints a DEGRADED line; an empty result is never
    written over a good file. Returns the number of posts published.
    """
    fetched = []
    pages = 0
    try:
        for page in range(HN_PAGES):
            payload = fetch_hn(page)
            pages += 1
            hits = payload.get("hits") if isinstance(payload, dict) else payload
            if not isinstance(hits, list):
                raise ValueError("malformed hits payload")
            fetched.extend(hits)
            if len(hits) < HN_PER_PAGE:
                break
    except Exception as e:  # noqa: BLE001 — network/HTTP/JSON
        print(f"hn DEGRADED: {e} — keeping the previous hn.json signal",
              file=sys.stderr)
        st["hn_last_fetch"] = {"ok": 0, "errors": 1, "source": "hn-algolia",
                               "pages": pages}
        return 0

    fresh = {}
    for hit in fetched:
        url = (hit.get("url") or "").strip()
        if not url:
            continue            # text/self post — nothing to match on
        oid = str(hit.get("objectID") or "").strip()
        iso = _hn_iso(hit)
        if not oid or not iso:
            continue
        fresh[f"hn:{oid}"] = {
            "id": f"hn:{oid}",
            "title": (hit.get("title") or "").strip(),
            "article_url": url,
            "points": hit.get("points"),
            "comments": hit.get("num_comments"),
            "published_at": iso,
            "source": "hn",
        }

    # rolling window over new + already-published entries (each run only
    # fetches HN_LOOKBACK_H, the file keeps HN_WINDOW_H)
    posts = dict(fresh)
    try:
        with open(HN) as f:
            for p in json.load(f):
                if isinstance(p, dict) and p.get("id") and p.get("published_at"):
                    posts.setdefault(p["id"], p)
    except (OSError, ValueError):
        pass
    cutoff = datetime.now(timezone.utc) - timedelta(hours=HN_WINDOW_H)
    kept = []
    for p in posts.values():
        try:
            when = datetime.fromisoformat(
                str(p["published_at"]).replace("Z", "+00:00"))
        except ValueError:
            continue
        if when >= cutoff:
            kept.append(p)
    kept.sort(key=lambda p: p["published_at"], reverse=True)
    kept = kept[:HN_CAP]
    if not kept:
        print(f"hn DEGRADED: no stories inside the {HN_WINDOW_H}h window — "
              f"keeping the previous hn.json signal", file=sys.stderr)
        st["hn_last_fetch"] = {"ok": 0, "errors": 1, "source": "hn-algolia",
                               "pages": pages, "posts": 0}
        return 0
    json.dump(kept, open(HN, "w"), indent=1)
    newest_age_min = round((datetime.now(timezone.utc) - datetime.fromisoformat(
        kept[0]["published_at"].replace("Z", "+00:00"))).total_seconds() / 60, 1)
    st["hn_last_fetch"] = {"ok": 1, "errors": 0, "source": "hn-algolia",
                           "pages": pages, "posts": len(kept),
                           "newest_age_min": newest_age_min}
    return len(kept)


def main():
    hours = LOOKBACK_H
    if "--hours" in sys.argv:
        hours = int(sys.argv[sys.argv.index("--hours") + 1])
    st = load_state()
    new_ids = ingest_rss(st, hours)
    reddit_n, reddit_event_ids = ingest_reddit(st)
    hn_n = ingest_hn(st)
    save_state(st)
    # append to any unconsumed queue (merge may have failed between runs)
    prev = json.load(open(QUEUE)) if os.path.exists(QUEUE) else {"events": []}
    merged_q = list(dict.fromkeys(
        prev.get("events", []) + new_ids + reddit_event_ids))
    queue = {"date": datetime.now(timezone.utc).strftime("%Y-%m-%d"), "events": merged_q}
    json.dump(queue, open(QUEUE, "w"), indent=1)
    fetch = st.get("rss_last_fetch", {})
    print(f"rss new events: {len(new_ids)} | reddit posts: {reddit_n} "
          f"(+{len(reddit_event_ids)} promoted) | hn posts: {hn_n} | feeds: "
          f"{fetch.get('ok', '?')}/{fetch.get('ok', 0) + fetch.get('errors', 0)} ok "
          f"| queue: {len(merged_q)}")


if __name__ == "__main__":
    main()
