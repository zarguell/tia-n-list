#!/usr/bin/env python3
"""Post-hoc CISA KEV add re-rank contract (2026-12-19 audit Rec 2,
owner decision 2d0d114eb82f).

A KEV addition that lands AFTER an already-covered story was first seen is a
new development even when no event text announces it. The bonus is additive
to the pre-gate score, decays linearly to 0 by day 7, is hard-capped at +0.7,
and never applies to a KEV-at-disclosure add. Run from the repo/worktree
root: ~/.local/venvs/tia-engine/bin/python engine/test_kev_add_bonus.py
"""
import json
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import score  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
NOW = datetime(2026, 12, 19, 0, 0, tzinfo=timezone.utc)
CAP = score.POST_HOC_KEV_BONUS_CAP
failures = []


def check(name, got, want):
    ok = got == want
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}: got {got!r} want {want!r}")
    if not ok:
        failures.append(name)


def ev(eid, published):
    return {"event_id": eid, "published_at": published.isoformat().replace(
        "+00:00", "Z"), "title": "Coverage of the flaw",
        "url": f"https://example.com/{eid}", "content_md": "A flaw was found.",
        "source": "example.com"}


def fx(first_seen, added=None, kev=True, now=NOW):
    score._cve_store = {
        "CVE-2026-50001": {"cvss": 8.8, "kev": kev,
                           "kev_date_added": added, "epss": 0.0}}
    event = ev("e1", now - timedelta(hours=1))
    story = {"id": "kev-fixture", "title": "Vendor flaw actively exploited",
             "first_seen": first_seen, "last_seen": event["published_at"],
             "cves": ["CVE-2026-50001"], "sources": ["example.com"],
             "n_sources": 1,
             "events": [{"event_id": "e1", "label": "original"}],
             "reddit_signal": {"posts": 0, "best_score": 0}}
    return score.hot_score(story, {"e1": event}, [], now=now,
                           demote_streaks={})


print("1. post-hoc add inside the window gains exactly the cap")
r = fx("2026-12-17T12:00:00Z", "2026-12-19")
check("kev_add_bonus at day 0 is the full cap", r["kev_add_bonus"], CAP)
check("cap is 0.7", CAP, 0.7)
without = fx("2026-12-17T12:00:00Z", None)
check("no date -> no bonus", without["kev_add_bonus"], 0.0)
check("bonus is additive to the pre-gate score",
      r["score"], round(without["score"] + CAP, 1))
check("breakdown key exists in the template defaults",
      score.SB_DEFAULTS["kev_add_bonus"], 0.0)

print("2. KEV-at-disclosure (add on/before first_seen) gains 0")
check("same UTC date as first_seen",
      fx("2026-12-19T09:00:00Z", "2026-12-19")["kev_add_bonus"], 0.0)
check("date before first_seen",
      fx("2026-12-18T23:00:00Z", "2026-12-17")["kev_add_bonus"], 0.0)

print("3. a story with no KEV CVEs gains 0")
check("kev false with no add date",
      fx("2026-12-17T12:00:00Z", None, kev=False)["kev_add_bonus"], 0.0)

print("4. an add 7+ days old gains 0")
check("day 8 add", fx("2026-12-01T12:00:00Z", "2026-12-11")[
    "kev_add_bonus"], 0.0)
check("day 7 boundary", fx("2026-12-01T12:00:00Z", "2026-12-12")[
    "kev_add_bonus"], 0.0)

print("5. bonus never exceeds +0.7 and decays linearly")
for days in range(0, 9):
    added = (NOW - timedelta(days=days)).strftime("%Y-%m-%d")
    got = fx("2026-12-01T12:00:00Z", added)["kev_add_bonus"]
    check(f"age {days}d <= cap", got <= CAP, True)
    want = round(max(0.0, CAP * (1.0 - days
                                  / score.POST_HOC_KEV_WINDOW_DAYS)), 2)
    check(f"age {days}d decays linearly", got, want)

print("6. real Acronis story + real events at 2026-12-19T13:00Z")
story_path = os.path.join(ROOT, "engine", "data", "stories",
                          "acronis-zero-days-exploited-cve-2026-152070-"
                          "and-cve-2026-152079.json")
story = json.load(open(story_path))
events = {}
for ref in story["events"]:
    eid = ref["event_id"]
    meta_path = os.path.join(ROOT, "engine", "data", "events", eid + ".json")
    md_path = os.path.join(ROOT, "engine", "data", "events", eid + ".md")
    if not os.path.exists(meta_path):
        continue
    meta = json.load(open(meta_path))
    meta["content_md"] = open(md_path).read() if os.path.exists(md_path) else ""
    events[eid] = meta
score._cve_store = None
real = score.hot_score(story, events, [],
                       now=datetime(2026, 12, 19, 13, 0,
                                    tzinfo=timezone.utc),
                       demote_streaks={})
check("Acronis fixture keeps its real events",
      len([r for r in story["events"] if r["event_id"] in events]) > 60, True)
check("Acronis post-hoc KEV bonus is positive",
      real["kev_add_bonus"] > 0, True)
check("Acronis bonus never exceeds the cap",
      real["kev_add_bonus"] <= CAP, True)
check("Acronis clears the 3.3 gate with the bonus",
      real["score"] >= 3.3, True)

print()
if failures:
    print(f"FAIL: {len(failures)} checks failed: {failures}")
    sys.exit(1)
print("ALL PASS")
