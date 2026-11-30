#!/usr/bin/env python3
"""CTI reference contract suite (2026-11-01 audit Issue 3 / Rec 2).

A `references` entry is a citation: it must resolve to an article, not to an
outlet's front page. The corpus used to carry both classes — 551 of 3,051
entries were bare domains and two were truncated mid-slug — so the case pages
looked well-cited while 18% of their citations could not resolve, and the
ref-liveness sweep's "130 dead / 132 walled" could not be read as link rot.

Contracts:
  1. `cti.reference_state` classifies bare domains, truncated slugs and
     resolvable article paths, and a trailing "/" after a real slug is a
     canonical path, not truncation.
  2. `cti.validate_records` reports a bare-domain record and a
     truncated-slug record and stays silent on a good one (the publish gate
     prints these as `CTI FAIL …` and exits non-zero).
  3. `repair_cti_refs` drops a non-citation when the record keeps a resolvable
     reference, falls back to the story's own primary-source URL when none
     survives, and reports `no-fallback` (empty list, never an invented URL)
     when the story has no resolvable source at all. It is idempotent and
     rewrites nothing but the `references` block.

Run:  python3 engine/test_cti_refs.py   (exit 0 = pass)
      or: pytest engine/test_cti_refs.py
"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cti  # noqa: E402
import repair_cti_refs  # noqa: E402

failures = []


def check(name, got, expect, detail=""):
    ok = got == expect
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}: got {got!r} want {expect!r} {detail}")
    if not ok:
        failures.append(name)
    return ok


def record(sid, refs, attack=None):
    """A minimal schema-complete CTI record."""
    return {"story_id": sid, "title": f"Title {sid}", "actors": [], "malware": [],
            "campaigns": [], "cves": [], "victim_sectors": [], "geography": [],
            "attack": attack or [], "references": list(refs),
            "updated_at": "2026-11-01T12:55:00Z",
            "detections": {"sigma": False, "yara": False}}


# --- fixtures: one bare domain, one truncated slug, one good record ---------
BARE = "https://gbhackers.com"
TRUNCATED = "https://bleepingcomputer.com/news/security/brevo-"
GOOD = ("https://www.securityweek.com/14000-trezor-customers-impacted-by-data-breach-at-shipmonk/")

FIXTURES = {
    "fixture-bare": record("fixture-bare", [BARE, GOOD]),
    "fixture-truncated": record("fixture-truncated", [TRUNCATED]),
    "fixture-good": record("fixture-good", [GOOD]),
}


def test_reference_state():
    print("reference_state classification")
    check("bare domain", cti.reference_state(BARE), "bare")
    check("bare domain with trailing slash", cti.reference_state("https://www.gbhackers.com/"), "bare")
    check("bare domain with query", cti.reference_state("https://example.com/?ref=rss"), "bare")
    check("truncated slug", cti.reference_state(TRUNCATED), "truncated")
    check("truncated at site root", cti.reference_state("https://example.com/x-"), "truncated")
    check("canonical article path", cti.reference_state(GOOD), "ok")
    check("trailing slash is not truncation",
          cti.reference_state("https://threatfox.abuse.ch/ioc/1973657/"), "ok")
    check("query path", cti.reference_state("https://example.com/a/b?c=d"), "ok")
    check("empty string", cti.reference_state(""), "invalid")
    check("non-string", cti.reference_state(None), "invalid")


def test_validate_records():
    print("validate_records lint (the publish gate)")
    errs = cti.validate_records(FIXTURES)
    bare_errs = [e for e in errs if "fixture-bare" in e]
    trunc_errs = [e for e in errs if "fixture-truncated" in e]
    good_errs = [e for e in errs if "fixture-good" in e]
    check("bare-domain record is reported", len(bare_errs), 1, str(bare_errs))
    check("bare-domain error names the URL", BARE in (bare_errs[0] if bare_errs else ""), True)
    check("bare-domain error says no article path",
          "no article path" in (bare_errs[0] if bare_errs else ""), True)
    check("bare-domain record's good reference is not reported",
          GOOD in (bare_errs[0] if bare_errs else ""), False)
    check("truncated-slug record is reported", len(trunc_errs), 1, str(trunc_errs))
    check("truncated-slug error names the URL",
          TRUNCATED in (trunc_errs[0] if trunc_errs else ""), True)
    check("good record reports nothing", good_errs, [])
    check("empty references list is legal",
          [e for e in cti.validate_records({"none": record("none", [])})], [])


def _write(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2)
        f.write("\n")


def _story(sid, events, merged_into=None):
    st = {"id": sid, "title": f"Title {sid}", "events": events}
    if merged_into:
        st["merged_into"] = merged_into
    return st


def _ev(eid, url, label=None):
    return {"id": eid, "title": f"Title {eid}", "url": url, "source": "example.com"}


def test_repair_rules():
    print("repair_cti_refs rules (drop / fallback / no-fallback)")
    with tempfile.TemporaryDirectory() as tmp:
        cti_dir = os.path.join(tmp, "cti")
        stories_dir = os.path.join(tmp, "stories")
        events_dir = os.path.join(tmp, "events")

        # 1. keeps a resolvable reference -> drop the bare one
        _write(os.path.join(cti_dir, "rec-drop.json"), record("rec-drop", [BARE, GOOD]))
        _write(os.path.join(stories_dir, "rec-drop.json"), _story("rec-drop", []))
        # 2. nothing survives -> the story's own primary source
        _write(os.path.join(cti_dir, "rec-fallback.json"),
               record("rec-fallback", [BARE, "https://cyberpress.org"]))
        _write(os.path.join(stories_dir, "rec-fallback.json"),
               _story("rec-fallback", [{"event_id": "e2", "label": "update"},
                                       {"event_id": "e1", "label": "original"}]))
        _write(os.path.join(events_dir, "e1.json"), _ev("e1", "https://example.com/primary-article"))
        _write(os.path.join(events_dir, "e2.json"), _ev("e2", "https://example.com/rereport"))
        # 3. merged away -> the canonical story's events (the merge moved them)
        _write(os.path.join(cti_dir, "rec-merged.json"), record("rec-merged", [BARE]))
        _write(os.path.join(stories_dir, "rec-merged.json"),
               _story("rec-merged", [], merged_into="rec-canon"))
        _write(os.path.join(stories_dir, "rec-canon.json"),
               _story("rec-canon", [{"event_id": "e3", "label": "original"}]))
        _write(os.path.join(events_dir, "e3.json"), _ev("e3", "https://example.com/canonical-article"))
        # 4. nothing to cite -> empty list, reported (never an invented URL)
        _write(os.path.join(cti_dir, "rec-none.json"), record("rec-none", [BARE]))
        _write(os.path.join(stories_dir, "rec-none.json"), _story("rec-none", []))
        # 5. clean record is left alone
        _write(os.path.join(cti_dir, "rec-clean.json"), record("rec-clean", [GOOD]))
        _write(os.path.join(stories_dir, "rec-clean.json"), _story("rec-clean", []))

        plans = repair_cti_refs.plan(cti_dir, stories_dir, events_dir)
        found = {p["story_id"]: p for p in plans}
        check("clean record is not in the plan", "rec-clean" in found, False)
        check("drop keeps the resolvable ref",
              found["rec-drop"]["new"], [GOOD])
        check("drop reason", found["rec-drop"]["reason"], "drop")
        check("fallback cites the original event first",
              found["rec-fallback"]["new"], ["https://example.com/primary-article"])
        check("fallback reason", found["rec-fallback"]["reason"], "fallback")
        check("merged record falls back to the canonical story's source",
              found["rec-merged"]["new"], ["https://example.com/canonical-article"])
        check("no-fallback empties the list", found["rec-none"]["new"], [])
        check("no-fallback reason", found["rec-none"]["reason"], "no-fallback")
        check("no-fallback still reports the dropped entries",
              found["rec-none"]["dropped"], [BARE])

        # repair writes only the references block and is idempotent
        path = os.path.join(cti_dir, "rec-fallback.json")
        before = open(path, encoding="utf-8").read()
        # make the fallback record carry the key order/indent of a real record
        written = repair_cti_refs.apply(plans)
        check("every planned record was rewritten", written, 4)
        after = open(path, encoding="utf-8").read()
        check("text before the references block is untouched",
              after.split('"references"')[0], before.split('"references"')[0])
        check("text after the references block is untouched",
              after.rsplit("]", 1)[-1], before.rsplit("]", 1)[-1])
        check("no other key changed",
              {k: v for k, v in json.loads(after).items() if k != "references"},
              {k: v for k, v in json.loads(before).items() if k != "references"})
        check("repaired record parses with the fallback URL",
              json.load(open(path, encoding="utf-8"))["references"],
              ["https://example.com/primary-article"])
        check("second pass plans nothing (idempotent)",
              repair_cti_refs.plan(cti_dir, stories_dir, events_dir), [])


def main():
    test_reference_state()
    test_validate_records()
    test_repair_rules()
    print()
    if failures:
        print(f"FAIL: {len(failures)} check(s) failed: {', '.join(failures)}")
        return 1
    print("PASS: CTI reference contract holds")
    return 0


if __name__ == "__main__":
    sys.exit(main())
