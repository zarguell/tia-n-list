#!/usr/bin/env python3
"""Triage gate contract suite — schema-drift tolerance + no-duplicate-twin apply.

The 2026-08-17..24 incident: the hourly model wrote decision files in drifted
shapes (top-level "events" or "keep"/"drop", per-event "story_id", string
exploitation values). triage.apply() silently discarded them or minted "-2"
twin stories because keeps with no recognized "story" created a NEW story
while the mechanical story kept the event. This suite pins:

  1. _normalize_decisions recovers every drift variant seen in the wild.
  2. apply() never leaves one event in two active stories.
  3. apply() reuses the mechanical sole-holder story instead of minting -2.
  4. emptied shells redirect (merged_into) instead of ghosting.
  5. keeps naming an unknown (LLM-invented) story id mint ONCE and further
     keeps naming the same id consolidate into that story (2026-09-16:
     four Oracle CPU keeps fragmented into four 1-event stories).
  6. collect() surfaces CVE-sharing and title-overlap stories as candidates
     even when they fell out of the recency top-40 (the Oracle fragments
     were invisible to the LLM because candidates are recency-ranked).

Run: python3 engine/test_triage.py   (exit 0 = pass)
Wired into CI (site-deploy.yml).
"""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

failures = []


def check(name, got, want):
    ok = got == want
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}: got {got!r} want {want!r}")
    if not ok:
        failures.append(name)


_stubs = []


def _stub(mod, name, value):
    """Install a temporary module attribute override, remembering the original.

    Module attributes are process-global, so an override left in place leaks
    into every later test module pytest collects in the same process
    (2026-10-17: engine/test_rereport.py died on test_triage's 3-arg
    score.hot_score lambda — "<lambda>() got an unexpected keyword argument
    'now'"). Every stubbing block MUST call _restore_stubs() in its finally.
    """
    _stubs.append((mod, name, getattr(mod, name)))
    setattr(mod, name, value)


def _restore_stubs():
    while _stubs:
        mod, name, orig = _stubs.pop()
        setattr(mod, name, orig)


import triage  # noqa: E402

# ── 1. normalize: documented schema + drift variants ─────────────────────────
dec, merges, ign = triage._normalize_decisions({
    "decisions": [{"event_id": "e1", "action": "keep", "story": "s1",
                   "exploitation": {"CVE-2026-1": {"status": "exploited", "evidence": "x"}}}],
    "merges": [{"from": "a", "into": "b"}]})
check("canonical schema parsed", (len(dec), len(merges), ign), (1, 1, 0))
check("exploitation object kept", dec[0]["exploitation"]["CVE-2026-1"]["status"], "exploited")

dec, merges, ign = triage._normalize_decisions({
    "events": [{"id": "e2", "action": "keep", "story_id": "s2",
                "rationale": "r", "exploitation": {"CVE-2026-2": "suspected"}}]})
check("events/story_id drift parsed", (len(dec), ign), (1, 0))
check("story_id -> story", dec[0]["story"], "s2")
check("string exploitation normalized", dec[0]["exploitation"]["CVE-2026-2"]["status"], "suspected")

dec, merges, ign = triage._normalize_decisions(
    {"keep": [{"id": "e3", "story": "s3"}], "drop": [{"id": "e4"}]})
check("keep/drop lists parsed", ([d["action"] for d in dec], ign), (["keep", "drop"], 0))

dec, merges, ign = triage._normalize_decisions(
    {"decisions": [{"title": "no id"}, {"event_id": "e5", "action": "maybe"}]})
check("junk entries counted, not applied", (len(dec), ign), (0, 2))

# ── 1b. story refs: agents write the FILE they read, not the bare id ────────
# 2026-09-11: nine keep decisions carried a ".json" suffix, triage saw
# "unknown story", minted nine "-2" twins, and the duplicates broke the digest
# backlink lint -> publish aborted every hour while they stayed uncommitted.
for raw, want in (("foo.json", "foo"),
                  ("engine/data/stories/bar.json", "bar"),
                  ("  baz.json  ", "baz"),
                  ('"qux.json"', "qux"),
                  ("plain", "plain"),
                  ("NEW", "NEW")):
    check(f"story ref {raw!r} -> {want!r}", triage._clean_story_ref(raw), want)
check("non-string story ref untouched", triage._clean_story_ref(None), None)

_nd, _nm, _ = triage._normalize_decisions({
    "decisions": [{"event_id": "e6", "action": "keep", "story": "foo.json"},
                  {"event_id": "e7", "action": "keep", "story_id": "bar.json"}],
    "merges": [{"from": "dup.json", "into": "engine/data/stories/mech.json"}]})
check("decision story refs de-suffixed", [d["story"] for d in _nd], ["foo", "bar"])
check("merge refs de-suffixed", _nm[0], {"from": "dup", "into": "mech"})

# ── 2-4. end-to-end apply on a sandbox store ─────────────────────────────────
tmp = tempfile.mkdtemp()
try:
    for var, sub in [("EVENTS", "events"), ("STORIES", "stories"),
                     ("ANALYSIS", "analysis"), ("TRIAGE", "triage")]:
        d = os.path.join(tmp, sub)
        os.makedirs(d)
        setattr(triage, var, d)
    setattr(triage, "STATE", os.path.join(tmp, "triage", "state.json"))
    setattr(triage, "NEEDS", os.path.join(tmp, "needs-analysis.json"))
    setattr(triage, "DATA", tmp)

    # mechanical state: story "mech" holds ONLY e1 (merge.py's fresh mint);
    # story "dup" holds e2, same slug-base twin pattern
    for eid in ("e1", "e2"):
        json.dump({"id": eid, "title": f"T {eid}", "source": "x", "url": "",
                   "published_at": "2026-08-24T10:00:00Z", "cves": [], "kind": "original"},
                  open(os.path.join(tmp, "events", f"{eid}.json"), "w"))
    for sid, evs in [("mech", ["e1"]), ("existing", ["e9"]), ("dup", ["e2"])]:
        json.dump({"id": sid, "title": f"Story {sid}", "first_seen": "2026-08-20T00:00:00Z",
                   "last_seen": "2026-08-24T10:00:00Z", "sources": ["x"], "n_sources": 1,
                   "cves": [], "score": 5.0, "reddit_signal": {"posts": 0, "best_score": 0},
                   "events": [{"event_id": e, "label": "original"} for e in evs]},
                  open(os.path.join(tmp, "stories", f"{sid}.json"), "w"))
    json.dump({"id": "e9", "title": "T e9", "source": "x", "url": "",
               "published_at": "2026-08-20T00:00:00Z", "cves": [], "kind": "original"},
              open(os.path.join(tmp, "events", "e9.json"), "w"))

    # contamination probe: mech also absorbed a stale event e_stale (newer
    # timestamp + CVE) that a later strip must roll back out of derived fields
    json.dump({"id": "e_stale", "title": "T stale", "source": "y", "url": "",
               "published_at": "2026-08-24T23:00:00Z", "cves": ["CVE-2026-99999"],
               "kind": "update"}, open(os.path.join(tmp, "events", "e_stale.json"), "w"))
    mech = json.load(open(os.path.join(tmp, "stories", "mech.json")))
    mech["events"].append({"event_id": "e_stale", "label": "update"})
    mech["cves"] = ["CVE-2026-99999"]
    mech["last_seen"] = "2026-08-24T23:00:00Z"
    json.dump(mech, open(os.path.join(tmp, "stories", "mech.json"), "w"))

    # CTI records for both sides of the story merge ("dup" -> "existing"):
    # the loser's record must be absorbed into the canonical and archived
    # (2026-10-21 audit Rec 2 / owner decision 0c60f8480897)
    cti = os.path.join(tmp, "cti")
    os.makedirs(cti)
    for sid, refs in [("existing", ["https://a.example/1"]),
                      ("dup", ["https://a.example/1", "https://b.example/2"])]:
        json.dump({"story_id": sid, "title": f"Case {sid}", "actors": [],
                   "malware": [], "campaigns": [], "cves": [],
                   "victim_sectors": [], "geography": [], "attack": [],
                   "references": refs, "updated_at": "2026-10-21T00:00:00Z",
                   "detections": {"sigma": False, "yara": False}},
                  open(os.path.join(cti, f"{sid}.json"), "w"))

    # drifted decisions: top-level "events", "story_id", one NEW for an event
    # merge.py already placed, one merge for the twin
    decfile = os.path.join(tmp, "decisions.json")
    json.dump({"events": [
        {"id": "e_stale", "action": "keep", "story_id": "existing"},
        {"id": "e1", "action": "keep", "story_id": "existing"},
        {"id": "e2", "action": "keep", "story_id": "NEW",
         "story_title": "Clean Title"}],
        "merges": [{"from": "dup", "into": "mech"}]}, open(decfile, "w"))

    # stub the heavy store/score rescore tail with real-module equivalents
    import store as store_mod
    import score as score_mod
    _stub(store_mod, "load_events", lambda: {
        e["id"]: e for e in (json.load(open(os.path.join(tmp, "events", f"{e}.json")))
                             for e in ("e1", "e2", "e9"))})
    _stub(score_mod, "hot_score", lambda s, ev, rd: {"score": 5.0})

    triage.apply(decfile)

    st = {sid: json.load(open(os.path.join(tmp, "stories", f"{sid}.json")))
          for sid in ("mech", "existing", "dup")}
    check("e1 reassigned to existing (e2 joins via later merge)",
          [r["event_id"] for r in st["existing"]["events"]],
          ["e9", "e_stale", "e1", "e2"])
    check("stale derived fields rolled back on strip",
          (st["mech"]["last_seen"], st["mech"]["cves"]),
          ("2026-08-24T10:00:00Z", []))
    check("e1 stripped from mechanical story", st["mech"]["events"], [])
    check("emptied mech redirects", st["mech"].get("merged_into"), "existing")
    check("no -2 twin minted", sorted(os.listdir(os.path.join(tmp, "stories"))),
          ["dup.json", "existing.json", "mech.json"])
    # merge targeted mech, which had just become a shell -> resolved to existing
    check("merge into shell resolves through redirect", st["dup"].get("merged_into"), "existing")
    check("e2 landed on the live canonical story",
          sorted(r["event_id"] for r in st["existing"]["events"]),
          ["e1", "e2", "e9", "e_stale"])
    canon_cti = json.load(open(os.path.join(cti, "existing.json")))
    check("merged CTI record absorbed the loser's references",
          canon_cti["references"],
          ["https://a.example/1", "https://b.example/2"])
    check("loser CTI record archived out of cti/*.json",
          sorted(f for f in os.listdir(cti) if f.endswith(".json")),
          ["existing.json"])
    check("archived loser CTI record is preserved, not deleted",
          json.load(open(os.path.join(cti, ".archive", "dup.json")))["story_id"],
          "dup")
finally:
    _restore_stubs()
    shutil.rmtree(tmp)

# ── 5. hallucinated story ids: one mint, every keep consolidates into it ────
# 2026-09-16: the LLM kept four Oracle CPU events into a story id it invented
# (`oracle-september-2026-cpu-patches-672-cves` — not in candidates). apply()
# minted a separate story PER EVENT, the CPU coverage fragmented across four
# 1-event stories, and the story missed the daily digest. Contract: the first
# keep naming an unknown id mints ONCE (honouring story_title); every further
# keep naming the same id absorbs into that same story.
tmp = tempfile.mkdtemp()
try:
    for var, sub in [("EVENTS", "events"), ("STORIES", "stories"),
                     ("ANALYSIS", "analysis"), ("TRIAGE", "triage")]:
        d = os.path.join(tmp, sub)
        os.makedirs(d)
        setattr(triage, var, d)
    setattr(triage, "STATE", os.path.join(tmp, "triage", "state.json"))
    setattr(triage, "NEEDS", os.path.join(tmp, "needs-analysis.json"))
    setattr(triage, "DATA", tmp)

    GHOST = "oracle-september-2026-cpu-patches-672-cves"
    for eid in ("o1", "o2", "o3"):
        json.dump({"id": eid, "title": f"Oracle CPU coverage {eid}",
                   "source": "x", "url": f"https://x.test/{eid}",
                   "published_at": "2026-09-15T21:00:00Z", "cves": [],
                   "kind": "original"},
                  open(os.path.join(tmp, "events", f"{eid}.json"), "w"))
    decfile = os.path.join(tmp, "decisions.json")
    json.dump({"decisions": [
        {"event_id": "o1", "action": "keep", "story": GHOST,
         "story_title": "Oracle September 2026 CPU patches 672 CVEs"},
        {"event_id": "o2", "action": "keep", "story": GHOST},
        {"event_id": "o3", "action": "keep", "story": GHOST}],
        "merges": []}, open(decfile, "w"))

    import store as store_mod
    import score as score_mod
    _stub(store_mod, "load_events", lambda: {
        e["id"]: e for e in (json.load(open(os.path.join(tmp, "events", f"{e}.json")))
                             for e in ("o1", "o2", "o3"))})
    _stub(score_mod, "hot_score", lambda s, ev, rd: {"score": 5.0})

    triage.apply(decfile)

    files = sorted(os.listdir(os.path.join(tmp, "stories")))
    check("exactly ONE story minted for the hallucinated id", len(files), 1)
    minted = json.load(open(os.path.join(tmp, "stories", files[0])))
    check("minted title from the decision's story_title",
          minted["title"], "Oracle September 2026 CPU patches 672 CVEs")
    check("all three events landed in the one minted story",
          sorted(r["event_id"] for r in minted["events"]), ["o1", "o2", "o3"])
finally:
    _restore_stubs()
    shutil.rmtree(tmp)

# ── 6. collect(): affinity candidates beat the recency top-40 ───────────────
# 2026-09-16: candidates were the 40 most-recently-seen live stories, so a
# fragment that went quiet overnight was never shown to the LLM — coverage of
# the same story kept minting NEW fragments. Contract: stories sharing a CVE
# with an incoming event, or overlapping its title (>= 0.25 jaccard), appear
# as candidates even when recency excluded them.
from datetime import datetime, timezone as _tz  # noqa: E402
tmp = tempfile.mkdtemp()
try:
    for var, sub in [("EVENTS", "events"), ("STORIES", "stories"),
                     ("ANALYSIS", "analysis"), ("TRIAGE", "triage")]:
        d = os.path.join(tmp, sub)
        os.makedirs(d)
        setattr(triage, var, d)
    setattr(triage, "STATE", os.path.join(tmp, "triage", "state.json"))
    setattr(triage, "NEEDS", os.path.join(tmp, "needs-analysis.json"))
    setattr(triage, "DATA", tmp)
    NOW = datetime(2026, 9, 16, 12, 0, tzinfo=_tz.utc)
    triage.NOW = NOW

    def wstory(sid, title, last_seen, cves=None):
        json.dump({"id": sid, "title": title, "first_seen": last_seen,
                   "last_seen": last_seen, "cves": cves or [], "score": 0.0,
                   "sources": ["x"], "n_sources": 1,
                   "reddit_signal": {"posts": 0, "best_score": 0},
                   "events": [{"event_id": sid + "-e", "label": "original"}]},
                  open(os.path.join(tmp, "stories", f"{sid}.json"), "w"))

    # 40 decoys, all fresher than the two targets: recency top-40 = decoys only
    for i in range(40):
        wstory(f"decoy{i:02d}", f"Unrelated story number {i} about other things",
               "2026-09-16T11:00:00Z")
    # quiet targets: > 3d old, score 0 — invisible to the recency/threshold fill
    wstory("oracle-cpu-fragment", "Oracle September 2026 CPU addresses 672 CVEs",
           "2026-09-11T21:00:00Z", cves=["CVE-2026-87286"])
    wstory("zeta-ransomware-spree", "Zeta Corp ransomware spree widens",
           "2026-09-12T09:00:00Z")

    events = {
        "new-cve-event": {"id": "new-cve-event", "title": "Oracle CPU coverage",
                          "url": "https://x.test/a", "source": "x",
                          "published_at": "2026-09-16T10:00:00Z",
                          "cves": ["CVE-2026-87286"], "excluded": False},
        "new-zeta-event": {"id": "new-zeta-event",
                           "title": "Zeta Corp ransomware hits fourth hospital",
                           "url": "https://x.test/b", "source": "x",
                           "published_at": "2026-09-16T10:30:00Z",
                           "cves": [], "excluded": False},
    }
    import store as store_mod
    _stub(store_mod, "load_events", lambda: events)
    triage.collect()

    ctx_path = os.path.join(tmp, "triage", f"context-{triage.RUN_TAG}.json")
    ctx = json.load(open(ctx_path))
    ids = [c["id"] for c in ctx["candidate_stories"]]
    check("CVE-sharing story surfaced as candidate",
          "oracle-cpu-fragment" in ids, True)
    check("title-overlap story surfaced as candidate", "zeta-ransomware-spree" in ids, True)
    check("recency fill still present", sum(1 for i in ids if i.startswith("decoy")) == 40, True)
    check("new events in context",
          sorted(e["id"] for e in ctx["new_events"]),
          ["new-cve-event", "new-zeta-event"])
finally:
    _restore_stubs()
    shutil.rmtree(tmp)

# ── 7. empty input is NOT a schema mismatch (2026-09-26/27 audits) ──────────
# Hourly runs with 0 new events write {"decisions": [], "merges": []}.
# apply() used to print the "schema mismatch?" WARN for them too, and
# audit.py counts that phrase as triage_drift — an invariant FAIL manufactured
# by the emitter (log note: "ignored=0 confirms the schema is exact").
# Contract: warn only when the schema really was not recognized or entries
# failed to parse; an explicitly-empty file stays silent.
tmp = tempfile.mkdtemp()
try:
    for var, sub in [("EVENTS", "events"), ("STORIES", "stories"),
                     ("ANALYSIS", "analysis"), ("TRIAGE", "triage")]:
        d = os.path.join(tmp, sub)
        os.makedirs(d)
        setattr(triage, var, d)
    setattr(triage, "STATE", os.path.join(tmp, "triage", "state.json"))
    setattr(triage, "NEEDS", os.path.join(tmp, "needs-analysis.json"))
    setattr(triage, "DATA", tmp)

    import store as store_mod
    import score as score_mod
    _stub(store_mod, "load_events", lambda: {})
    _stub(score_mod, "hot_score", lambda s, ev, rd: {"score": 0.0})

    decfile = os.path.join(tmp, "decisions.json")
    json.dump({"decisions": [], "merges": []}, open(decfile, "w"))
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        triage.apply(decfile)
    check("empty input: no schema-mismatch WARN",
          "no keep/drop decisions recognized" not in buf.getvalue(), True)

    json.dump({"decisions": [{"nonsense": 1}]}, open(decfile, "w"))
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        triage.apply(decfile)
    check("unparseable entries still WARN",
          "no keep/drop decisions recognized" in buf.getvalue(), True)

    json.dump({"unexpected": "shape"}, open(decfile, "w"))
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        triage.apply(decfile)
    check("real schema mismatch still WARNs",
          "no keep/drop decisions recognized" in buf.getvalue(), True)
finally:
    _restore_stubs()
    shutil.rmtree(tmp)

# 8. write-time double-reference guard (2026-10-17 owner decision fa382e852c97)
# merge.py and desk_queue.py REJECT a double-referenced event id via
# merge.event_owner; triage keeps are editorial placements, so apply()
# auto-reassigns (strip + redirect) and must WARN the wrest. Seed the
# double-reference: event w1 already lives in owner-a, the keep places it
# in owner-b. Contract: WARN names both sides, and afterward exactly one
# active story references w1 (repair_dedupe stays historical cleanup only).
tmp = tempfile.mkdtemp()
try:
    for var, sub in [("EVENTS", "events"), ("STORIES", "stories"),
                     ("ANALYSIS", "analysis"), ("TRIAGE", "triage")]:
        d = os.path.join(tmp, sub)
        os.makedirs(d)
        setattr(triage, var, d)
    setattr(triage, "STATE", os.path.join(tmp, "triage", "state.json"))
    setattr(triage, "NEEDS", os.path.join(tmp, "needs-analysis.json"))
    setattr(triage, "DATA", tmp)

    json.dump({"id": "w1", "title": "Wrested event", "source": "x",
               "url": "https://x.test/w1",
               "published_at": "2026-10-16T10:00:00Z", "cves": [],
               "kind": "original"},
              open(os.path.join(tmp, "events", "w1.json"), "w"))
    for sid, evs in [("owner-a", ["w1"]), ("owner-b", [])]:
        json.dump({"id": sid, "title": f"Story {sid}",
                   "first_seen": "2026-10-16T10:00:00Z",
                   "last_seen": "2026-10-16T10:00:00Z",
                   "sources": ["x"], "n_sources": 1, "cves": [],
                   "score": 5.0, "reddit_signal": {"posts": 0, "best_score": 0},
                   "events": [{"event_id": e, "label": "original"} for e in evs]},
                  open(os.path.join(tmp, "stories", f"{sid}.json"), "w"))

    import store as store_mod
    store_mod.load_events = lambda: {"w1": json.load(
        open(os.path.join(tmp, "events", "w1.json")))}
    import score as score_mod
    score_mod.hot_score = lambda s, ev, rd: {"score": 5.0}

    decfile = os.path.join(tmp, "decisions.json")
    json.dump({"decisions": [{"event_id": "w1", "action": "keep",
                                "story": "owner-b"}],
               "merges": []}, open(decfile, "w"))
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        triage.apply(decfile)
    check("wrest WARN names the event and both stories",
          ("w1" in buf.getvalue() and "owner-a" in buf.getvalue()
           and "owner-b" in buf.getvalue()), True)
    sta = json.load(open(os.path.join(tmp, "stories", "owner-a.json")))
    stb = json.load(open(os.path.join(tmp, "stories", "owner-b.json")))
    owners = [sid for sid, s in (("owner-a", sta), ("owner-b", stb))
              if not s.get("merged_into")
              and any(r["event_id"] == "w1" for r in s.get("events", []))]
    check("exactly one active story references the event after apply",
          owners, ["owner-b"])
    check("emptied owner redirects to the new canonical story",
          sta.get("merged_into"), "owner-b")
finally:
    shutil.rmtree(tmp)

# ── 8. keeps naming a merged-away slug land on the live canonical ──────────
# 2026-11-03: two keeps (Oracle EBS CVE-2026-101767, Teams help-desk to AD CS)
# named shell slugs, apply() absorbed the events INTO the redirect shells, and
# audit.py's dedup_invariants went red with `in-shell: 2` - the events rendered
# nowhere while their shells got rescored to 4.1. Contract: a keep that names a
# shell id resolves through the merged_into chain (multi-hop) to the live
# canonical; the shells stay empty.
tmp = tempfile.mkdtemp()
try:
    for var, sub in [("EVENTS", "events"), ("STORIES", "stories"),
                     ("ANALYSIS", "analysis"), ("TRIAGE", "triage")]:
        d = os.path.join(tmp, sub)
        os.makedirs(d)
        setattr(triage, var, d)
    setattr(triage, "STATE", os.path.join(tmp, "triage", "state.json"))
    setattr(triage, "NEEDS", os.path.join(tmp, "needs-analysis.json"))
    setattr(triage, "DATA", tmp)

    for eid in ("c9", "s1"):
        json.dump({"id": eid, "title": f"Event {eid}", "source": "x",
                   "url": f"https://x.test/{eid}",
                   "published_at": "2026-11-03T10:00:00Z", "cves": [],
                   "kind": "original"},
                  open(os.path.join(tmp, "events", f"{eid}.json"), "w"))
    for sid, evs, ptr in [("canon", ["c9"], None),
                          ("shell-mid", [], "canon"),
                          ("shell-old", [], "shell-mid")]:
        s = {"id": sid, "title": f"Story {sid}",
             "first_seen": "2026-11-03T10:00:00Z",
             "last_seen": "2026-11-03T10:00:00Z", "sources": ["x"],
             "n_sources": 1, "cves": [], "score": 4.1,
             "reddit_signal": {"posts": 0, "best_score": 0},
             "events": [{"event_id": e, "label": "original"} for e in evs]}
        if ptr:
            s["merged_into"] = ptr
        json.dump(s, open(os.path.join(tmp, "stories", f"{sid}.json"), "w"))

    import store as store_mod
    import score as score_mod
    _stub(store_mod, "load_events", lambda: {
        e: json.load(open(os.path.join(tmp, "events", f"{e}.json")))
        for e in ("c9", "s1")})
    _stub(score_mod, "hot_score", lambda s, ev, rd: {"score": 4.0})

    decfile = os.path.join(tmp, "decisions.json")
    json.dump({"decisions": [{"event_id": "s1", "action": "keep",
                                "story": "shell-old"}],
               "merges": []}, open(decfile, "w"))
    with contextlib.redirect_stdout(io.StringIO()):
        triage.apply(decfile)

    st = {sid: json.load(open(os.path.join(tmp, "stories", f"{sid}.json")))
          for sid in ("canon", "shell-mid", "shell-old")}
    check("keep naming a shell lands on the live canonical (2 hops)",
          [r["event_id"] for r in st["canon"]["events"]], ["c9", "s1"])
    check("event not left inside the named shell", st["shell-old"]["events"], [])
    check("event not left inside the intermediate shell",
          st["shell-mid"]["events"], [])
    check("no twin story minted for the shell keep",
          sorted(os.listdir(os.path.join(tmp, "stories"))),
          ["canon.json", "shell-mid.json", "shell-old.json"])
finally:
    _restore_stubs()
    shutil.rmtree(tmp)

# 9. write-time shell invariant (2026-10-26 audit Issue 2)
# The audit opened with `dedup_invariants: in-shell: 2` and repaired the DATA
# with repair_dedupe.py; nothing at write time stopped a story with
# `merged_into` from carrying events, so the invariant only surfaced at the
# next audit. Contract: apply() leaves EVERY redirect shell with 0 events -
# both a story merge and a keep reassignment (which empties the old holder),
# plus a legacy shell that already held events when the run started (those
# move to the live canonical through the redirect chain, never get dropped
# while a live target exists).
tmp = tempfile.mkdtemp()
try:
    for var, sub in [("EVENTS", "events"), ("STORIES", "stories"),
                     ("ANALYSIS", "analysis"), ("TRIAGE", "triage")]:
        d = os.path.join(tmp, sub)
        os.makedirs(d)
        setattr(triage, var, d)
    setattr(triage, "STATE", os.path.join(tmp, "triage", "state.json"))
    setattr(triage, "NEEDS", os.path.join(tmp, "needs-analysis.json"))
    setattr(triage, "DATA", tmp)

    for eid in ("k1", "m1", "x1"):
        json.dump({"id": eid, "title": f"Event {eid}", "source": "x",
                   "url": f"https://x.test/{eid}",
                   "published_at": "2026-10-26T10:00:00Z", "cves": [],
                   "kind": "original"},
                  open(os.path.join(tmp, "events", f"{eid}.json"), "w"))
    seeds = [("keep-a", ["k1"], None), ("keep-b", [], None),
             ("merge-frag", ["m1"], None), ("merge-canon", [], None),
             ("legacy-live", [], None), ("legacy-shell", ["x1"], "legacy-live")]
    for sid, evs, ptr in seeds:
        s = {"id": sid, "title": f"Story {sid}",
             "first_seen": "2026-10-26T10:00:00Z",
             "last_seen": "2026-10-26T10:00:00Z", "sources": ["x"],
             "n_sources": 1, "cves": [], "score": 4.0,
             "reddit_signal": {"posts": 0, "best_score": 0},
             "events": [{"event_id": e, "label": "original"} for e in evs]}
        if ptr:
            s["merged_into"] = ptr
        json.dump(s, open(os.path.join(tmp, "stories", f"{sid}.json"), "w"))

    import store as store_mod
    import score as score_mod
    _stub(store_mod, "load_events", lambda: {
        e: json.load(open(os.path.join(tmp, "events", f"{e}.json")))
        for e in ("k1", "m1", "x1")})
    _stub(score_mod, "hot_score", lambda s, ev, rd: {"score": 4.0})

    decfile = os.path.join(tmp, "decisions.json")
    json.dump({"decisions": [{"event_id": "k1", "action": "keep",
                                "story": "keep-b"}],
               "merges": [{"from": "merge-frag", "into": "merge-canon"}]},
              open(decfile, "w"))
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        triage.apply(decfile)

    st = {sid: json.load(open(os.path.join(tmp, "stories", f"{sid}.json")))
          for sid, _e, _p in seeds}
    shells = {sid: s for sid, s in st.items() if s.get("merged_into")}
    check("keep reassignment leaves every merged_into shell with 0 events",
          {sid: s["events"] for sid, s in shells.items()},
          {"keep-a": [], "merge-frag": [], "legacy-shell": []})
    check("story merge leaves the fragment shell with 0 events",
          (st["merge-frag"].get("merged_into"), st["merge-frag"]["events"]),
          ("merge-canon", []))
    # 2026-11-16 audit Issue 5 / decision 92a620349a94: an emptied shell must
    # not keep the score it earned before the merge. Both triage shell-creation
    # paths (keep reassignment and explicit merge) and the invariant backstop
    # have to zero it, while the live targets keep their own rescored value.
    check("keep reassignment zeroes the loser's score and breakdown",
          (st["keep-a"].get("score"), st["keep-a"].get("score_breakdown")),
          (0.0, {}))
    check("story merge zeroes the fragment's score and breakdown",
          (st["merge-frag"].get("score"), st["merge-frag"].get("score_breakdown")),
          (0.0, {}))
    check("invariant-repaired legacy shell is cold too",
          (st["legacy-shell"].get("score"),
           st["legacy-shell"].get("score_breakdown")), (0.0, {}))
    check("live targets keep their own score",
          (st["keep-b"]["score"], st["merge-canon"]["score"]), (4.0, 4.0))
    check("no story carrying merged_into holds any event",
          [sid for sid, s in st.items()
           if s.get("merged_into") and s.get("events")], [])
    check("legacy shell's stranded event moved to the live canonical",
          [r["event_id"] for r in st["legacy-live"]["events"]], ["x1"])
    check("keep landing in the target story",
          [r["event_id"] for r in st["keep-b"]["events"]], ["k1"])
    check("shell invariant repair is logged",
          "shell invariant" in buf.getvalue(), True)
finally:
    _restore_stubs()
    shutil.rmtree(tmp)


# ── mint path: a clean all-lowercase headline is sentence-cased once ────────
# 2026-11-06 audit Issue 4 / owner decision e34a2e86cded. The slug is
# lowercase by construction; only the display title gains the first capital.
print("== minted title sentence-casing ==")
_mint_stories = {}
_mint_slug = triage._new_story(
    _mint_stories,
    "openssh on musl linux has been letting people into password-less accounts",
    {"published_at": "2026-11-06T10:00:00Z", "url": "https://x.test/a"},
    "mf:1")
check("minted story title is sentence-cased",
      _mint_stories[_mint_slug]["title"],
      "Openssh on musl linux has been letting people into password-less accounts")
check("slug stays lowercase",
      _mint_slug,
      "openssh-on-musl-linux-has-been-letting-people-into-password-less")
_brand_slug = triage._new_story(
    _mint_stories, "macOS patch notes",
    {"published_at": "2026-11-06T10:00:00Z"}, "mf:2")
check("a minted brand title is never rewritten",
      _mint_stories[_brand_slug]["title"], "macOS patch notes")


# ── aggregator link-share stubs + junk mint slugs (2026-11-18 audit Issue 6
# / Rec 5, decision 46dfe0c02a13). An `Article link:`-only post must amplify
# the source story, never mint one; a numeric-lead buyer's-guide slug is
# refused, while a real numeric headline still mints.
print("== link-share stub and mint-slug guard ==")
_ELEVEN_TITLE = ("11 Cloud Email Security (Microsoft 365 & Google): "
                 "The 2026 Buyer\u2019s Verdict Guide")
_SHARE_URL = "https://gbhackers.com/cloud-email-security-buyers-guide/"
check("11 buyer-guide mint is refused",
      triage._new_story({}, _ELEVEN_TITLE,
                        {"published_at": "2026-11-18T08:28:57Z", "url": _SHARE_URL},
                        "rss:11"), None)
_real_mint = triage._new_story({}, "13 Malicious NuGet Packages Turn Fake Net "
                               "Job Assessments Into Malware",
                               {"published_at": "2026-11-18T09:00:00Z",
                                "url": "https://x.example/nuget"}, "rss:13")
check("a real numeric headline still mints",
      (_real_mint or "").startswith("13-malicious-nuget-packages"), True)
_share_body = (f"{_ELEVEN_TITLE}\n\nArticle link: {_SHARE_URL}\n\n"
               "via Mastodon https://mastodon.example/@user/1\n")
check("link-share stub's source URL is detected",
      triage.link_share_url({"title": _ELEVEN_TITLE, "content_md": _share_body}),
      _SHARE_URL)
check("a full article body is not a link-share stub",
      triage.link_share_url({"title": _ELEVEN_TITLE,
                             "content_md": _share_body + "The vendor shipped "
                             "a fix for the flaw on Tuesday.\n"}), "")


def _guard_store():
    tmp = tempfile.mkdtemp()
    for var, sub in [("EVENTS", "events"), ("STORIES", "stories"),
                     ("ANALYSIS", "analysis"), ("TRIAGE", "triage")]:
        d = os.path.join(tmp, sub)
        os.makedirs(d)
        setattr(triage, var, d)
    for var, name in [("STATE", "state.json"), ("NEEDS", "needs.json"),
                      ("PENDING", "pending.json")]:
        setattr(triage, var, os.path.join(tmp, "triage", name))
    setattr(triage, "DATA", tmp)
    import store as store_mod
    import score as score_mod
    _stub(store_mod, "load_events", lambda: {})
    _stub(score_mod, "hot_score", lambda s, ev, rd: {"score": 5.0})
    return tmp


def _guard_event(eid, title, url, body):
    ev = {"id": eid, "title": title, "url": url, "source": "gbhackers.com",
          "published_at": "2026-11-18T08:28:57Z", "cves": [], "kind": "pending",
          "content_md": body}
    json.dump(ev, open(os.path.join(triage.EVENTS, eid + ".json"), "w"))
    return ev


tmp = _guard_store()
try:
    _guard_event("src", "Cloud email security tools compared",
                 _SHARE_URL, "A real article about email security tooling.")
    json.dump({"id": "source-story", "title": "Cloud email security tools compared",
               "first_seen": "2026-11-18T08:00:00Z",
               "last_seen": "2026-11-18T08:00:00Z",
               "sources": ["gbhackers.com"], "n_sources": 1, "cves": [],
               "score": 5.0, "reddit_signal": {"posts": 0, "best_score": 0},
               "events": [{"event_id": "src", "label": "original"}]},
              open(os.path.join(triage.STORIES, "source-story.json"), "w"))
    _guard_event("share", _ELEVEN_TITLE, _SHARE_URL, _share_body)
    decfile = os.path.join(tmp, "decisions.json")
    json.dump({"decisions": [{"event_id": "share", "action": "keep",
                               "story": "NEW", "story_title": _ELEVEN_TITLE}]},
              open(decfile, "w"))
    triage.apply(decfile)
    check("link-share keep->NEW mints no story",
          sorted(os.listdir(triage.STORIES)), ["source-story.json"])
    src = json.load(open(os.path.join(triage.STORIES, "source-story.json")))
    check("link-share stub amplifies the source story",
          [r["event_id"] for r in src["events"]], ["src", "share"])
finally:
    _restore_stubs()
    shutil.rmtree(tmp)

tmp = _guard_store()
try:
    _guard_event("share", _ELEVEN_TITLE, _SHARE_URL, _share_body)
    decfile = os.path.join(tmp, "decisions.json")
    json.dump({"decisions": [{"event_id": "share", "action": "keep",
                               "story": "NEW", "story_title": _ELEVEN_TITLE}]},
              open(decfile, "w"))
    triage.apply(decfile)
    check("link-share stub with no source story mints nothing",
          sorted(os.listdir(triage.STORIES)), [])
finally:
    _restore_stubs()
    shutil.rmtree(tmp)

# The attach arm must consume the keep->NEW path. When the stub's OWN url is
# the aggregator post (not the linked article) and the decision supplies a
# generic title, the old control flow fell through into URL-attach/mint and
# created a twin story while wrestling the event out of its source story.
tmp = _guard_store()
try:
    _guard_event("src", "Cloud email security tools compared",
                 _SHARE_URL, "A real article about email security tooling.")
    json.dump({"id": "source-story", "title": "Cloud email security tools compared",
               "first_seen": "2026-11-18T08:00:00Z",
               "last_seen": "2026-11-18T08:00:00Z",
               "sources": ["gbhackers.com"], "n_sources": 1, "cves": [],
               "score": 5.0, "reddit_signal": {"posts": 0, "best_score": 0},
               "events": [{"event_id": "src", "label": "original"}]},
              open(os.path.join(triage.STORIES, "source-story.json"), "w"))
    _guard_event("share", _ELEVEN_TITLE,
                 "https://gbhackers.com/2026-email-security-roundup/",
                 _share_body)
    decfile = os.path.join(tmp, "decisions.json")
    json.dump({"decisions": [{"event_id": "share", "action": "keep",
                               "story": "NEW",
                               "story_title": "Email security tools compared"}]},
              open(decfile, "w"))
    triage.apply(decfile)
    check("link-share attach never falls through to a twin mint",
          sorted(os.listdir(triage.STORIES)), ["source-story.json"])
    src = json.load(open(os.path.join(triage.STORIES, "source-story.json")))
    check("link-share twin keeps its source story's reference",
          [r["event_id"] for r in src["events"]], ["src", "share"])
    stub = json.load(open(os.path.join(triage.EVENTS, "share.json")))
    check("link-share twin stays an update", stub.get("kind"), "update")
finally:
    _restore_stubs()
    shutil.rmtree(tmp)

# ── same-title / shared-anchor keep->NEW guard (2026-12-05 audit Rec 4) ───
# rd:t3_1y8n25r (GitHub browser-fuzzing paper URL) and rd:t3_1y8n2vh (Mozilla
# MFSA / CVE-2026-124952) shared the exact title "My Browser Security Research"
# but had different URLs, so _url_owner missed the link and a keep->NEW minted
# a second base slug for one disclosure. Contract: reuse the live story when
# title + a shared anchor (CVE, paper URL in the body, named artefact) agree;
# unrelated same-title incidents with different CVEs/actors still split.
print("== same-title shared-anchor mint guard ==")
_BROWSER_TITLE = "My Browser Security Research"
_PAPER_URL = "https://github.com/a-kemeklis/browser-fuzzing-2024"
_MOZ_URL = ("https://www.mozilla.org/en-US/security/advisories/"
            "mfsa2026-126/#CVE-2026-124952")


def _browser_event(eid, title, url, cves=None, body=""):
    return {"id": eid, "title": title, "url": url, "source": triage._domain(url),
            "published_at": "2026-11-29T19:24:12Z", "cves": cves or [],
            "kind": "pending", "content_md": body}


def _browser_story(sid, title, eids, cves=None):
    return {"id": sid, "title": title, "first_seen": "2026-11-29T19:24:12Z",
            "last_seen": "2026-11-29T19:25:01Z", "sources": ["github.com"],
            "n_sources": 1, "cves": cves or [], "score": 0.0,
            "reddit_signal": {"posts": 0, "best_score": 0},
            "events": [{"event_id": e, "label": "original"} for e in eids]}


# Positive: paper URL in the body + same named research artefact.
tmp = _guard_store()
try:
    e_a = _browser_event("rd:t3_1y8n25r", _BROWSER_TITLE, _PAPER_URL)
    e_b = _browser_event("rd:t3_1y8n2vh", _BROWSER_TITLE, _MOZ_URL,
                         ["CVE-2026-124952"],
                         f"Research post: {_PAPER_URL} led to the patch.")
    for e in (e_a, e_b):
        json.dump(e, open(os.path.join(triage.EVENTS, e["id"] + ".json"), "w"))
    json.dump(_browser_story("my-browser-security-research-11949",
                             _BROWSER_TITLE, ["rd:t3_1y8n25r"]),
              open(os.path.join(triage.STORIES,
                                "my-browser-security-research-11949.json"), "w"))
    decfile = os.path.join(tmp, "decisions.json")
    json.dump({"decisions": [{"event_id": "rd:t3_1y8n2vh", "action": "keep",
                               "story": "NEW", "story_title": _BROWSER_TITLE}],
               "merges": []}, open(decfile, "w"))
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        triage.apply(decfile)
    check("no second base slug minted for the same disclosure",
          sorted(os.listdir(triage.STORIES)),
          ["my-browser-security-research-11949.json"])
    carrier = json.load(open(os.path.join(
        triage.STORIES, "my-browser-security-research-11949.json")))
    check("Mozilla advisory event absorbed into the GitHub-paper story",
          [r["event_id"] for r in carrier["events"]],
          ["rd:t3_1y8n25r", "rd:t3_1y8n2vh"])
    check("anchor reuse is logged", "ANCHOR-ATTACH" in buf.getvalue(), True)
finally:
    _restore_stubs()
    shutil.rmtree(tmp)


# Positive: shared CVE alone (different URLs, no body overlap) also attaches.
tmp = _guard_store()
try:
    e_a = _browser_event("rd:t3_1y8n25r", _BROWSER_TITLE,
                         "https://github.com/other/browser-fuzzing-2024",
                         ["CVE-2026-124952"])
    e_b = _browser_event("rd:t3_1y8n2vh", _BROWSER_TITLE, _MOZ_URL,
                         ["CVE-2026-124952"])
    for e in (e_a, e_b):
        json.dump(e, open(os.path.join(triage.EVENTS, e["id"] + ".json"), "w"))
    json.dump(_browser_story("my-browser-security-research-11949",
                             _BROWSER_TITLE, ["rd:t3_1y8n25r"],
                             ["CVE-2026-124952"]),
              open(os.path.join(triage.STORIES,
                                "my-browser-security-research-11949.json"), "w"))
    decfile = os.path.join(tmp, "decisions.json")
    json.dump({"decisions": [{"event_id": "rd:t3_1y8n2vh", "action": "keep",
                               "story": "unknown-invented-id",
                               "story_title": _BROWSER_TITLE}],
               "merges": []}, open(decfile, "w"))
    with contextlib.redirect_stdout(io.StringIO()):
        triage.apply(decfile)
    carrier = json.load(open(os.path.join(
        triage.STORIES, "my-browser-security-research-11949.json")))
    check("shared CVE attaches an unknown-story keep to the live story",
          [r["event_id"] for r in carrier["events"]],
          ["rd:t3_1y8n25r", "rd:t3_1y8n2vh"])
finally:
    _restore_stubs()
    shutil.rmtree(tmp)


# Negative: same generic title, different CVEs and research artefacts -> split.
tmp = _guard_store()
try:
    e_a = _browser_event("rd:t3_1y8n25r", _BROWSER_TITLE, _PAPER_URL,
                         ["CVE-2026-124952"])
    e_b = _browser_event("rd:t3_1y8n2vh", _BROWSER_TITLE,
                         "https://github.com/other-actor/browser-security-2026",
                         ["CVE-2026-999999"],
                         "A different actor's unrelated browser research.")
    for e in (e_a, e_b):
        json.dump(e, open(os.path.join(triage.EVENTS, e["id"] + ".json"), "w"))
    json.dump(_browser_story("my-browser-security-research-11949",
                             _BROWSER_TITLE, ["rd:t3_1y8n25r"],
                             ["CVE-2026-124952"]),
              open(os.path.join(triage.STORIES,
                                "my-browser-security-research-11949.json"), "w"))
    decfile = os.path.join(tmp, "decisions.json")
    json.dump({"decisions": [{"event_id": "rd:t3_1y8n2vh", "action": "keep",
                               "story": "NEW", "story_title": _BROWSER_TITLE}],
               "merges": []}, open(decfile, "w"))
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        triage.apply(decfile)
    check("unrelated same-title incidents still split",
          sorted(os.listdir(triage.STORIES)),
          ["my-browser-security-research-11949.json",
           "my-browser-security-research.json"])
    check("no anchor reuse for unrelated incidents",
          "ANCHOR-ATTACH" in buf.getvalue(), False)
finally:
    _restore_stubs()
    shutil.rmtree(tmp)

print()
if failures:
    print(f"FAIL: {len(failures)} triage checks failed")
    sys.exit(1)
print("ALL PASS")
