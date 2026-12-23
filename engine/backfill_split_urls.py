#!/usr/bin/env python3
"""One-off backfill: repair space-split URLs in stored social event titles.

2026-11-26 audit Issue 2 / Rec 2 (owner decision c30c0d52ff28): PR #112 fixed
the collector for NEW events only; stored event titles still carry URLs broken
at Mastodon/X span boundaries ("https:// krebsonsecurity.com/2026/10/mi
crosoft-patches-more-than-1400-security-flaws/") and render inside live story
timelines. Re-minting from raw toots cannot repair them — the stored raw text
has the same mangled plain_text(). Every mangled event carries a clean `url`
field, so this backfill groups mangled events by `url` (one fetch per article)
and fetches each page once through ingest's fetch path (UA + short timeout).

For each event, in order:

  1. If the fetched page's <title> is credible — final URL on the same
     registrable host as the event's `url`, 20-200 printable characters, no
     bot/chrome template, no split URL — replace the event title with it.
  2. Else fall back to removing ONLY the spaces inserted inside broken
     URL/CVE tokens in the existing title (never inventing words).
  3. Else skip the event and print it. Never blank a title.

Writes are surgical single-line replacements: the `title` line of the event
JSON, the first line of its .md sidecar, and the first line of a legacy
embedded `content_md` (only when that line equals the old title). `cves`,
`lang`, `id`, `url` and every other key stay byte-identical; no event is
re-minted from raw toots. Re-running is idempotent: repaired titles are no
longer candidates.

Usage:
  python3 engine/backfill_split_urls.py [--dry-run] [--apply] [--limit N]
  python3 engine/backfill_split_urls.py --apply --events-dir DIR
"""
import argparse
import concurrent.futures
import glob
import html
import json
import os
import re
import sys
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import ingest                                      # noqa: E402

DATA = os.path.join(HERE, "data")
EVENTS = os.path.join(DATA, "events")
FETCH_TIMEOUT = 6                                   # short timeout, per card
WORKERS = 6                                         # one fetch per unique URL

SPLIT_URL_RE = re.compile(r"https?://\s", re.I)
SPLIT_SCHEME_RE = re.compile(
    r"(?:https?\s+:\s*//\s*|https?:\s+//\s+)", re.I)
SPLIT_CVE_RE = re.compile(
    r"\bCVE\s+[-–]\s*\d|\bCVE[-–]\s+\d|\bCVE-\d{4}\s+[-–]\s*\d{4,7}", re.I)
TITLE_TAG_RE = re.compile(r"<[^>]+>")
PAGE_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.S | re.I)
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

# A URL that was split across span boundaries consists of URL-safe chunks.
_URL_TOKEN_RE = re.compile(r"^[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]+$")
_URL_CHAR_RE = re.compile(r"[./:?#%=@_~&-]")
_PROSE_STOP = frozenset(
    "the a an and or of in on at to for with via from by as is are was were "
    "this that it its read source comments see more article link about new "
    "report says".split())

# Cloudflare / bot-challenge / chrome / placeholder <title> text. Matched on
# the whole lowercased title so a real headline mentioning "403 Forbidden"
# or "404" in passing is not discarded.
_BOT_TITLE_RE = re.compile(
    r"^(?:just a moment|attention required|access denied|403 forbidden|"
    r"404 not found|page not found|error \d+|enable javascript|"
    r"checking your browser|verify you are (?:a )?human|please wait|"
    r"loading|untitled|home|log ?in|sign ?in|sign ?up|forbidden|"
    r"blocked|suspended|service unavailable|domain (?:is )?for sale|"
    r"buy this domain|parked (?:domain|free)|a post by|post by\b|"
    r"\[?no title\]?|\(?untitled\)?)\b",
    re.I)
_BOT_PHRASE_RE = re.compile(
    r"cloudflare|ddos-guard|captcha|just a moment\.\.\.|"
    r"checking your browser|javascript is (?:disabled|required)|"
    r"are you a robot|bot detection",
    re.I)

# Common two-level public suffixes; everything else uses the last 2 labels.
_2LD_SUFFIXES = frozenset(
    "co.uk org.uk ac.uk gov.uk net.uk me.uk com.au net.au org.au edu.au "
    "gov.au co.jp ne.jp or.jp ac.jp go.jp co.nz net.nz org.nz co.in "
    "net.in org.in co.za com.br com.mx com.cn com.tw com.hk com.sg "
    "co.kr co.il".split())


def is_mangled(title):
    """A stored title carrying a space-split URL or a space-split CVE id."""
    t = title or ""
    return bool(SPLIT_URL_RE.search(t) or SPLIT_SCHEME_RE.search(t)
                or SPLIT_CVE_RE.search(t))


def registrable(host):
    """Registrable domain for a hostname (lowercased, www. stripped)."""
    h = (host or "").lower().strip().rstrip(".")
    if h.startswith("www."):
        h = h[4:]
    parts = h.split(".")
    if len(parts) <= 2:
        return h
    if ".".join(parts[-2:]) in _2LD_SUFFIXES and len(parts) >= 3:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def same_registrable_host(a, b):
    ra, rb = registrable(a), registrable(b)
    return bool(ra) and ra == rb


def host_of(url):
    m = re.match(r"https?://([^/:?#]+)", url or "", re.I)
    return m.group(1) if m else ""


def _fetch_page(url, timeout=FETCH_TIMEOUT):
    """Fetch once through ingest's UA (and timeout shape), returning
    (final_url, html_text). urllib's response URL lets the credibility check
    verify redirects did not land on an unrelated host."""
    req = urllib.request.Request(url, headers={"User-Agent": ingest.UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.geturl(), r.read().decode("utf-8", "replace")


def extract_page_title(page):
    m = PAGE_TITLE_RE.search(page or "")
    if not m:
        return ""
    return re.sub(r"\s+", " ", html.unescape(
        TITLE_TAG_RE.sub(" ", m.group(1)))).strip()


def credible_title(title, final_url, source_url):
    """True only for a fetched <title> that can safely replace a toot title."""
    t = (title or "").strip()
    if not (20 <= len(t) <= 200):
        return False
    if CONTROL_RE.search(t) or not all(c.isprintable() or c.isspace() for c in t):
        return False
    if SPLIT_URL_RE.search(t) or SPLIT_SCHEME_RE.search(t) or "<" in t or ">" in t:
        return False
    if _BOT_TITLE_RE.search(t) or _BOT_PHRASE_RE.search(t):
        return False
    low = t.lower()
    if low.startswith(("http://", "https://", "www.")):
        return False
    return same_registrable_host(host_of(final_url or source_url),
                                 host_of(source_url))


def _repair_split_urls(title):
    """Rejoin only the URL chunks after each broken `https:// `, stopping at
    the first prose token. Never invents characters and never eats the rest of
    the toot."""
    out, pos = [], 0
    for m in SPLIT_URL_RE.finditer(title):
        if m.start() < pos:
            continue
        out.append(title[pos:m.start()])
        tail = title[m.end():]
        joined, consumed = [], 0
        for mt in list(re.finditer(r"\S+", tail))[:12]:
            tok = mt.group(0)
            if tok.startswith("#") or not _URL_TOKEN_RE.match(tok):
                break
            has_url_char = bool(_URL_CHAR_RE.search(tok)) and not tok.startswith("#")
            low = tok.lower().strip(".,;:!?)]}")
            if not joined and not has_url_char:
                break
            if joined and (not has_url_char and not tok.isdigit()):
                if low in _PROSE_STOP or tok[0].isupper() or joined[-1].endswith(
                        (".", "!", "?", ":", ";")):
                    break
                joined.append(tok)
                consumed = mt.end()
                break                  # stop after one bare continuation word
            joined.append(tok)
            consumed = mt.end()
        if joined:
            out.append("http://" if m.group(0).lower().startswith("http://")
                       else "https://")
            out.append("".join(joined))
            pos = m.end() + consumed
        else:
            out.append(m.group(0))
            pos = m.end()
    out.append(title[pos:])
    return "".join(out)


def repair_in_place(title):
    """Remove ONLY spaces inserted inside broken URL/CVE tokens."""
    t = title or ""
    t = _repair_split_urls(t)
    t = SPLIT_SCHEME_RE.sub("https://", t)
    t = re.sub(r"\bCVE\s+[-–]\s*(?=\d)", "CVE-", t, flags=re.I)
    t = re.sub(r"\bCVE[-–]\s+(?=\d)", "CVE-", t, flags=re.I)
    t = re.sub(r"\b(CVE-\d{4})\s+[-–]\s+(?=\d{4,7}\b)", r"\1-", t, flags=re.I)
    return re.sub(r"\s+", " ", t).strip()


def candidates(events_dir=EVENTS):
    """[(eid, old_title, url)] for every mangled event, oldest first."""
    out = []
    for path in sorted(glob.glob(os.path.join(events_dir, "*.json"))):
        eid = os.path.splitext(os.path.basename(path))[0]
        try:
            with open(path) as fh:
                meta = json.load(fh)
        except (OSError, ValueError):
            continue
        title = meta.get("title") or ""
        if not is_mangled(title):
            continue
        out.append((eid, title, meta.get("url") or ""))
    out.sort(key=lambda r: (r[2], r[0]))
    return out


def fetch_titles(groups, timeout=FETCH_TIMEOUT, workers=WORKERS):
    """{url: (final_url, fetched_title_or_None)} — one fetch per unique URL."""
    def _one(url):
        try:
            final_url, page = _fetch_page(url, timeout=timeout)
            return url, (final_url, extract_page_title(page))
        except Exception as exc:            # best effort, same as ingest
            print(f"      fetch {url}: {type(exc).__name__}: {exc}",
                  file=sys.stderr)
            return url, (None, None)

    result = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for url, value in pool.map(_one, groups):
            result[url] = value
    return result


def _replace_json_line(lines, key, old_value, new_value):
    """Replace one JSON string value on the key's own line, matching either
    the store's escaped-ASCII encoding or literal UTF-8."""
    hits = [i for i, line in enumerate(lines)
            if line.lstrip().startswith('"' + key + '":')]
    if len(hits) != 1:
        return False
    i = hits[0]
    for enc in (True, False):
        # Strip the surrounding JSON quotes so a prefix of a longer string
        # (e.g. content_md's first line) still matches.
        old_enc = json.dumps(old_value, ensure_ascii=enc)[1:-1]
        if old_enc in lines[i]:
            new_enc = json.dumps(new_value, ensure_ascii=enc)[1:-1]
            lines[i] = lines[i].replace(old_enc, new_enc, 1)
            return True
    return False


def _surgical_json_title(path, old_title, new_title):
    """Replace ONLY the `"title": "<old_title>"` line of an event JSON."""
    with open(path) as fh:
        lines = fh.readlines()
    if not _replace_json_line(lines, "title", old_title, new_title):
        return False
    with open(path + ".tmp", "w") as fh:
        fh.writelines(lines)
    os.replace(path + ".tmp", path)
    return True


def _surgical_md_first_line(path, old_title, new_title):
    """Replace ONLY the first line of the .md sidecar, and only if it is the
    old title."""
    try:
        with open(path) as fh:
            text = fh.read()
    except OSError:
        return False
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].rstrip("\r\n") != old_title:
        return False
    eol = "\r\n" if lines[0].endswith("\r\n") else ("\n" if lines[0].endswith("\n") else "")
    lines[0] = new_title + eol
    with open(path + ".tmp", "w") as fh:
        fh.write("".join(lines))
    os.replace(path + ".tmp", path)
    return True


def _surgical_content_md_first_line(path, old_title, new_title):
    """Same first-line replacement for a legacy embedded `content_md` string,
    when present and matching the old title."""
    try:
        with open(path) as fh:
            lines = fh.readlines()
    except OSError:
        return False
    key = '"content_md":'
    hits = [i for i, line in enumerate(lines) if line.lstrip().startswith(key)]
    if len(hits) != 1:
        return False
    # Only the first line of content_md may be rewritten: the encoded title
    # must be a prefix of the encoded value, not a match further in the body.
    line = lines[hits[0]]
    m = re.search(r'"content_md"\s*:\s*"', line)
    if not m:
        return False
    for enc in (True, False):
        old_enc = json.dumps(old_title + "\n", ensure_ascii=enc)[1:-1]
        if line[m.end():].startswith(old_enc):
            break
    else:
        return False
    if not _replace_json_line(lines, "content_md", old_title + "\n",
                              new_title + "\n"):
        return False
    with open(path + ".tmp", "w") as fh:
        fh.writelines(lines)
    os.replace(path + ".tmp", path)
    return True


def repair(events_dir=EVENTS, dry_run=True, limit=0, timeout=FETCH_TIMEOUT,
           workers=WORKERS):
    """Run the backfill; returns (written, skipped, failed_fetches)."""
    cands = candidates(events_dir)
    if limit:
        cands = cands[:limit]
    urls = list(dict.fromkeys(u for _eid, _t, u in cands if u))
    fetched = fetch_titles(urls, timeout=timeout, workers=workers) if cands else {}
    fetched_ok = {u: t for u, (_final, t) in fetched.items() if t}
    written = skipped = failed = 0

    for eid, old_title, url in cands:
        json_path = os.path.join(events_dir, eid + ".json")
        md_path = os.path.join(events_dir, eid + ".md")
        final_url, page_title = fetched.get(url, (None, None))
        new_title = ""
        source = ""
        if url and page_title and credible_title(page_title, final_url, url):
            new_title, source = page_title.strip(), "fetched"
        else:
            fixed = repair_in_place(old_title)
            # Only accept a fallback that actually repairs something and
            # leaves a usable title (never blank, never still split).
            had_split_token = bool(re.search(
                r"https?://\s+\S|https?\s+:\s*//|https?:\s+//|\bCVE[-– ]\s*\d",
                old_title, re.I))
            if (had_split_token and fixed and fixed != old_title.strip()
                    and not SPLIT_URL_RE.search(fixed)):
                new_title, source = fixed, "in-place"
            else:
                if url and not fetched.get(url, (None, None))[1]:
                    failed += 1
                skipped += 1
                print(f"SKIP  {eid} {url}: no credible title, left untouched")
                continue
        if dry_run:
            written += 1
            print(f"DRY   {eid} [{source}] {url}\n"
                  f"  - {old_title}\n  + {new_title}")
            continue
        ok = _surgical_json_title(json_path, old_title, new_title)
        if not ok:
            skipped += 1
            print(f"SKIP  {eid}: title line not safely replaceable")
            continue
        _surgical_md_first_line(md_path, old_title, new_title)
        _surgical_content_md_first_line(json_path, old_title, new_title)
        written += 1
        print(f"WRITE {eid} [{source}]: {old_title[:90]!r} -> {new_title[:90]!r}")

    print(f"backfill_split_urls: {written} {'planned' if dry_run else 'written'}, "
          f"{skipped} skipped, {failed} fetch failures "
          f"({len(cands)} candidates, {len(urls)} unique urls, dry_run={dry_run})")
    return written, skipped, failed


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--events-dir", default=EVENTS)
    ap.add_argument("--timeout", type=float, default=FETCH_TIMEOUT)
    ap.add_argument("--workers", type=int, default=WORKERS)
    args = ap.parse_args(argv)
    if args.dry_run and args.apply:
        ap.error("--dry-run and --apply are mutually exclusive")
    return 0 if repair(args.events_dir, dry_run=not args.apply,
                       limit=args.limit, timeout=args.timeout,
                       workers=args.workers)[2] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
