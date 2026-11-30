#!/usr/bin/env python3
"""Repair CTI `references` entries that are not citations.

2026-11-01 audit Issue 3 / Recommendation 2 (owner decision 8d25be0a3cac): 551
of 3,051 `references` entries were bare domains with no path and two were
truncated mid-slug, so ~18% of the case pages' citations could not resolve to
an article and the ref-liveness sweep read "130 dead / 132 walled" on records
that looked well-cited. `cti.reference_state` now classifies both classes and
the publish gates (`ssg.py --lint-only` and the full build) fail closed on
them; this tool repairs the records that already carry them.

Rules, per record (never invent a URL):

  1. record keeps at least one resolvable reference -> drop every
     bare/truncated entry;
  2. none survives -> fall back to the story's own primary-source URL: the
     `original` event's `url`, then any event of that story whose url is
     resolvable; for a story that was merged away, its canonical story's
     events (the merge moved the events there);
  3. still nothing -> drop the unresolvable entries and report the record as
     `no-fallback`. A bare domain is not a citation, so an honest empty list
     beats keeping one; inventing a URL is never an option.

Idempotent and dry-run by default. It rewrites ONLY the `references` block,
textually, so the rest of the record stays byte-identical (same key order,
same indentation, same `updated_at`).

Usage:
  python3 engine/repair_cti_refs.py             # dry run: report the plan
  python3 engine/repair_cti_refs.py --apply     # write the repairs
  python3 engine/repair_cti_refs.py --json      # machine-readable plan
"""
import glob
import json
import os
import re
import sys
from datetime import datetime, timezone

ENGINE = os.path.dirname(os.path.abspath(__file__))

sys.path.insert(0, ENGINE)

import cti  # noqa: E402

CTI_DIR = cti.CTI_DIR
DATA = os.path.join(ENGINE, "data")
STORIES_DIR = os.path.join(DATA, "stories")
EVENTS_DIR = os.path.join(DATA, "events")

REF_BLOCK_RE = re.compile(r'("references"\s*:\s*)\[[^\]]*\]', re.S)


def _load(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _event_url(event_id, events_dir=None):
    """The event json's `url` when it is a resolvable article path, else ''."""
    events_dir = events_dir or EVENTS_DIR
    ev = _load(os.path.join(events_dir, f"{event_id}.json"))
    url = (ev or {}).get("url") or ""
    return url if cti.reference_state(url) == "ok" else ""


def primary_source_url(story, stories_dir=None, events_dir=None, _depth=0):
    """The story's own primary-source article URL, '' when there is none.

    Order: the event labelled `original` first (that IS the primary source),
    then any event with a resolvable url. A story merged away carries no
    events of its own any more, so the canonical story is consulted once.
    """
    stories_dir = stories_dir or STORIES_DIR
    if not isinstance(story, dict):
        return ""
    events = story.get("events") or []
    originals = [e for e in events if (e.get("label") or "").lower() == "original"]
    ordered = originals + [e for e in events if e not in originals]
    for e in ordered:
        eid = e.get("event_id") or e.get("id")
        if not eid:
            continue
        url = _event_url(eid, events_dir)
        if url:
            return url
    canon = story.get("merged_into")
    if canon and _depth < 2:
        return primary_source_url(_load(os.path.join(stories_dir, f"{canon}.json")),
                                  stories_dir, events_dir, _depth + 1)
    return ""


def plan_record(rec, story, stories_dir=None, events_dir=None):
    """(new_refs, reason, dropped) for one record, or None when it is clean.

    reason: "drop" (resolvable refs survive), "fallback" (primary-source URL
    cited instead) or "no-fallback" (nothing to cite; entries dropped).
    """
    refs = [u for u in (rec.get("references") or []) if isinstance(u, str)]
    bad = [u for u in refs if cti.reference_state(u) != "ok"]
    if not bad:
        return None
    good = [u for u in refs if cti.reference_state(u) == "ok"]
    if good:
        return good, "drop", bad
    fallback = primary_source_url(story, stories_dir, events_dir)
    if fallback:
        return [fallback], "fallback", bad
    return [], "no-fallback", bad


def _render_block(match, refs):
    """The `"references": [...]` block re-rendered in the record's own style."""
    body = match.group(0)
    key_pos = body.index('"references"')
    prev_nl = body.rfind("\n", 0, key_pos)
    key_indent = body[prev_nl + 1:key_pos] if prev_nl >= 0 else ""
    if "\n" in body:
        after_first_nl = body[body.index("\n") + 1:]
        lead = after_first_nl[:len(after_first_nl) - len(after_first_nl.lstrip())]
        inner_indent = lead if lead.strip() == "" else key_indent + "  "
        tail = body[body.rfind("\n") + 1:]
        close_indent = tail[:len(tail) - len(tail.lstrip())] if tail.lstrip() == "]" \
            else key_indent
    else:
        inner_indent, close_indent = key_indent + "  ", key_indent
    if not refs:
        return match.group(1) + "[]"
    lines = ",\n".join(f"{inner_indent}{json.dumps(u)}" for u in refs)
    return f"{match.group(1)}[\n{lines}\n{close_indent}]"


def rewrite_text(text, refs):
    """Rewrite the references block only; None when the block is not found."""
    m = REF_BLOCK_RE.search(text)
    if not m:
        return None
    return text[:m.start()] + _render_block(m, refs) + text[m.end():]


def plan(cti_dir=None, stories_dir=None, events_dir=None):
    """Every repair needed, as dicts (empty list = corpus is clean)."""
    cti_dir = cti_dir or CTI_DIR
    stories_dir = stories_dir or STORIES_DIR
    plans = []
    for path in sorted(glob.glob(os.path.join(cti_dir, "*.json"))):
        sid = os.path.splitext(os.path.basename(path))[0]
        rec = _load(path)
        if not isinstance(rec, dict):
            print(f"WARN {sid}: unreadable record, skipped", file=sys.stderr)
            continue
        story = _load(os.path.join(stories_dir, f"{rec.get('story_id') or sid}.json"))
        planned = plan_record(rec, story, stories_dir, events_dir)
        if planned is None:
            continue
        new_refs, reason, dropped = planned
        plans.append({"story_id": rec.get("story_id") or sid, "path": path,
                      "old": list(rec.get("references") or []), "new": new_refs,
                      "reason": reason, "dropped": dropped})
    return plans


def apply(plans, now=None):
    """Write every plan (textual references block only). Returns written count."""
    written = 0
    for p in plans:
        with open(p["path"], encoding="utf-8") as f:
            text = f.read()
        new_text = rewrite_text(text, p["new"])
        if new_text is None:
            print(f"WARN {p['story_id']}: no references block, skipped", file=sys.stderr)
            continue
        before = json.loads(text)
        after = json.loads(new_text)
        # Guard: only `references` may change, and it must change exactly.
        if after.get("references") != p["new"] or \
                {k: v for k, v in after.items() if k != "references"} != \
                {k: v for k, v in before.items() if k != "references"}:
            print(f"WARN {p['story_id']}: rewrite would alter more than "
                  f"references, skipped", file=sys.stderr)
            continue
        if new_text == text:
            continue
        with open(p["path"], "w", encoding="utf-8") as f:
            f.write(new_text)
        written += 1
    return written


def main(argv):
    do_apply = "--apply" in argv
    as_json = "--json" in argv
    plans = plan()
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if as_json:
        print(json.dumps({"generated": now_iso,
                          "records": [{k: p[k] for k in
                                       ("story_id", "reason", "old", "new")}
                                      for p in plans]}, indent=1))
        return 0
    dropped_entries = sum(len(p["dropped"]) for p in plans if p["reason"] == "drop")
    fallback_entries = sum(len(p["dropped"]) for p in plans if p["reason"] == "fallback")
    empty_entries = sum(len(p["dropped"]) for p in plans if p["reason"] == "no-fallback")
    by = {r: [p for p in plans if p["reason"] == r]
          for r in ("drop", "fallback", "no-fallback")}
    print(f"scan: {len(plans)} record(s) carry a non-citation reference "
          f"({dropped_entries + fallback_entries + empty_entries} entries)")
    print(f"  drop     : {len(by['drop'])} record(s) keep a resolvable ref, "
          f"{dropped_entries} bare/truncated entr(y/ies) removed")
    print(f"  fallback : {len(by['fallback'])} record(s) cite the story's own "
          f"primary-source URL, {fallback_entries} entr(y/ies) replaced")
    print(f"  no-fallback: {len(by['no-fallback'])} record(s), {empty_entries} "
          f"entr(y/ies) dropped with nothing to cite")
    for p in by["no-fallback"]:
        print(f"    no-fallback {p['story_id']}: {len(p['dropped'])} entr(y/ies) "
              f"dropped -> empty references: {', '.join(p['dropped'])}")
    if not plans:
        print("corpus clean: every reference resolves to an article path")
        return 0
    if do_apply:
        written = apply(plans)
        print(f"applied {now_iso}: rewrote {written} record(s)")
    else:
        print("dry run (no writes) — re-run with --apply to write")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
