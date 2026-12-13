#!/usr/bin/env python3
"""One-off backfill: rewrite published therecord.media stub events.

The 2026-11-18 fix (PR #214) added therecord.media to ingest.FULL_TEXT_HOSTS,
so NEW entries get article prose, but it deliberately left the events already
stored as one-sentence teasers alone. This script is the data migration for
those events: fetch each URL through ingest._fetch_full_text (the same path
ingest uses), replace the .md body with ingest's strip_marketing/strip_html
pipeline, recompute `cves` and `lang` from the new body exactly as ingest.py
does, and roll the owning stories' derived fields with
triage._recompute_derived (cves/last_seen/sources/n_sources).

Scope: events whose `source` is therecord.media and whose .md is under 200 B
(the audit's kept-stub threshold), skipping `rd:` ids (Reddit link-post stubs
are content-free by construction). The three stories named in the 2026-11-19
audit recommendation are explicitly included even when a teaser is slightly
over that threshold (the CISA Java4Shell alert is 264 B); they are processed
first, in the order java2shell, optimizely, nsa-net-disruptions.

A failed/empty fetch is NEVER written: the old .md, meta and story stay as
they were, and the event is reported as SKIP. Re-running is safe: a rewritten
event is no longer a stub and is skipped on the next pass (the three priority
URLs would be refetched, but writing the same body is a no-op).

Usage:  python3 engine/backfill_therecord_stubs.py [--dry-run]
"""
import glob
import json
import os
import sys

ENGINE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ENGINE)

import ingest                                      # noqa: E402
from store import write_json                       # noqa: E402
import triage                                      # noqa: E402

DATA = os.path.join(ENGINE, "data")
EVENTS = os.path.join(DATA, "events")
STORIES = os.path.join(DATA, "stories")
SOURCE = "therecord.media"
STUB_BYTES = 200

# The three cited 2026-11-19 audit stories, in the recommendation's order.
# The Java4Shell teaser is 264 B, above the generic stub threshold, but is
# one of the three stories the digest and analyses cite.
PRIORITY_URLS = (
    "https://therecord.media/cisa-issues-java4shell-alert",
    "https://therecord.media/optimizely-malicious-code-customer-sites",
    "https://therecord.media/nsa-net-disruptions",
)


def _md_path(eid):
    return os.path.join(EVENTS, eid + ".md")


def _priority(url):
    try:
        return PRIORITY_URLS.index(url)
    except ValueError:
        return len(PRIORITY_URLS)


def candidates():
    """[(eid, meta, md_bytes, body)] to attempt, priority order first.

    Pure filesystem read: no network and no writes.
    """
    out = []
    for path in sorted(glob.glob(os.path.join(EVENTS, "*.json"))):
        eid = os.path.splitext(os.path.basename(path))[0]
        if eid.startswith("rd:"):
            continue                    # Reddit wrapper stubs, not articles
        try:
            with open(path) as fh:
                meta = json.load(fh)
        except (OSError, ValueError):
            continue
        if meta.get("source") != SOURCE:
            continue
        md = _md_path(eid)
        try:
            body = open(md).read()
        except OSError:
            continue
        md_bytes = os.path.getsize(md)
        url = meta.get("url") or ""
        if md_bytes >= STUB_BYTES and url not in PRIORITY_URLS:
            continue
        out.append((eid, meta, md_bytes, body, url))
    out.sort(key=lambda r: (_priority(r[4]), r[1].get("published_at") or "", r[0]))
    return out


def _rewrite_body(meta, full_text):
    """Exactly ingest.ingest_rss' body derivation, plus its derived fields."""
    body = ingest.strip_marketing(ingest.strip_html(full_text))
    title = meta.get("title") or ""
    cves = sorted({c.upper() for c in ingest.CVE_RE.findall(title + " " + body)})
    return body, cves, ingest.detect_lang(title + " " + body)


def _story_owners(eids):
    """{story_path: story} for every live story holding one of `eids`."""
    owners = {}
    wanted = set(eids)
    for path in sorted(glob.glob(os.path.join(STORIES, "*.json"))):
        try:
            with open(path) as fh:
                story = json.load(fh)
        except (OSError, ValueError):
            continue
        if story.get("merged_into"):
            continue                    # redirect shell, never a derived source
        if any(r.get("event_id") in wanted for r in story.get("events", [])):
            owners[path] = story
    return owners


def run(dry_run=False):
    updated, failed, skipped = [], [], []
    for eid, meta, before, old_body, url in candidates():
        label = f"{eid} {url}"
        if not url:
            skipped.append(label)
            print(f"SKIP  {label}: no URL")
            continue
        try:
            full = ingest._fetch_full_text(url)
        except Exception as exc:            # best effort, same as ingest
            full = None
            print(f"      {label}: fetch error {type(exc).__name__}: {exc}",
                  file=sys.stderr)
        if not full:
            failed.append(label)
            print(f"SKIP  {label}: fetch failed ({before} B, left untouched)")
            continue
        body, cves, lang = _rewrite_body(meta, full)
        if not body:
            failed.append(label)
            print(f"SKIP  {label}: empty body after cleanup ({before} B, "
                  f"left untouched)")
            continue
        after = len((body + "\n").encode("utf-8"))
        if dry_run:
            print(f"DRY   {label}: {before} -> {after} B, "
                  f"cves={cves} lang={lang}")
            continue
        # Atomic writes: the pipeline reads these files concurrently.
        md_tmp = _md_path(eid) + ".tmp"
        with open(md_tmp, "w") as fh:
            fh.write(body + "\n")
        os.replace(md_tmp, _md_path(eid))
        meta["cves"] = cves
        meta["lang"] = lang
        # Older collector records carry an embedded copy; keep it in sync.
        # ingest itself writes only the .md sidecar, so do not ADD the key
        # to records that never had one.
        if "content_md" in meta:
            meta["content_md"] = body + "\n"
        write_json(os.path.join(EVENTS, eid + ".json"), meta)
        print(f"WRITE {label}: {before} -> {after} B, "
              f"cves={cves} lang={lang}")
        updated.append(eid)

    if updated and not dry_run:
        # Recompute once per story, AFTER every body/meta is written, so a
        # story holding several of these events sees all of their new CVEs.
        owners = _story_owners(updated)
        for path, story in sorted(owners.items()):
            before = json.dumps(story, sort_keys=True)
            triage._recompute_derived(story)
            if json.dumps(story, sort_keys=True) != before:
                write_json(path, story)
                print(f"STORY {os.path.basename(path)}: derived fields rolled")
    print(f"backfill: {len(updated)} rewritten, {len(failed)} failed/empty, "
          f"{len(skipped)} skipped (dry-run={dry_run})")
    return 0 if not failed else 1


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    dry_run = "--dry-run" in argv
    unknown = [a for a in argv if a != "--dry-run"]
    if unknown:
        print(f"unknown args: {unknown}", file=sys.stderr)
        return 2
    return run(dry_run=dry_run)


if __name__ == "__main__":
    sys.exit(main())
