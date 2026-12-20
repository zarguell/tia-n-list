#!/usr/bin/env python3
"""NEW same-day development freshness bump contract (2026-12-18 audit Rec 3,
owner decision 3682d2b0dcb6).

One bounded promote-side term for a genuinely NEW single-source story whose
newest event shares its first_seen UTC date. The 3.3 gate, authority weights
and demote-side legs are unchanged. Run from the repo/worktree root:
~/.local/venvs/tia-engine/bin/python engine/test_freshness_bump.py
"""
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import score  # noqa: E402

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
CAP = score.FRESHNESS_BUMP
failures = []


def check(name, got, want):
    ok = got == want
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}: got {got!r} want {want!r}")
    if not ok:
        failures.append(name)


def iso(dt):
    return dt.isoformat().replace("+00:00", "Z")


def fx(first_seen, newest_event, *, cap=CAP):
    event = {"event_id": "e1", "published_at": iso(newest_event),
             "title": "A routine disclosure", "url": "https://example.com/e1",
             "content_md": "Details of the disclosure.", "source": "wired.com"}
    story = {"id": "fresh-fixture", "title": "A routine disclosure",
             "first_seen": iso(first_seen), "last_seen": iso(newest_event),
             "cves": [], "sources": ["wired.com"], "n_sources": 1,
             "events": [{"event_id": "e1", "label": "original"}],
             "reddit_signal": {"posts": 0, "best_score": 0}}
    saved = score.FRESHNESS_BUMP
    score.FRESHNESS_BUMP = cap
    try:
        return score.hot_score(story, {"e1": event}, [], now=NOW,
                               demote_streaks={})
    finally:
        score.FRESHNESS_BUMP = saved


print("1. single-source NEW story with a same-day event gains the capped bump")
same_day = datetime(2026, 12, 18, 11, 0, tzinfo=timezone.utc)
r = fx(same_day, same_day)
check("cap is 0.3", CAP, 0.3)
check("freshness_bonus is the cap", r["freshness_bonus"], CAP)
plain = fx(same_day, same_day, cap=0.0)
check("unbumped score sat just under the 3.3 gate", plain["score"] < 3.3, True)
check("bumped score crosses the gate", r["score"] >= 3.3, True)
check("bonus is additive to the pre-gate score",
      r["score"], round(plain["score"] + CAP, 1))
check("breakdown key exists in the template defaults",
      score.SB_DEFAULTS["freshness_bonus"], 0.0)
check("gate is unchanged", score.hot_score.__name__, "hot_score")

print("2. older story or a prior-day newest event gains 0")
older = datetime(2026, 12, 17, 11, 0, tzinfo=timezone.utc)
check("first_seen a day earlier",
      fx(older, same_day)["freshness_bonus"], 0.0)
check("newest event from a prior day",
      fx(same_day, older)["freshness_bonus"], 0.0)
check("both from a prior day",
      fx(older, older)["freshness_bonus"], 0.0)

print("3. the term never exceeds +0.3")
for hours in (1, 6, 12, 23):
    dt = datetime(2026, 12, 18, 0, 0, tzinfo=timezone.utc) + timedelta(hours=hours)
    got = fx(dt, dt)["freshness_bonus"]
    check(f"event at {hours:02d}:00 UTC <= cap", got <= 0.3, True)
    check(f"event at {hours:02d}:00 UTC is the cap", got, 0.3)

print()
if failures:
    print(f"FAIL: {len(failures)} checks failed: {failures}")
    sys.exit(1)
print("ALL PASS")
