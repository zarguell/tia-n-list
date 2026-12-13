#!/usr/bin/env python3
"""cti_pass queue-refresh contract suite (2026-10-17 decisions batch).

Queue-staleness bug (10-15 Rec 1 / 10-14 Rec 2): PHASE1 writes
data/cti-queue.json BEFORE PHASE2 authors records, and PHASE3 committed
that pre-PHASE2 state — the committed "uncovered" count overstated real
work by the batch PHASE2 just wrote (33 committed vs 23 genuine on 10-16)
and could spuriously trip the audit's >20 re-run trigger.

Fix contract pinned here: PHASE1 -> write CTI records -> re-run the queue
step (write_queue(), i.e. `cti_pass.py --refresh-queue`) MUST drop the
covered ids while keeping genuinely uncovered ones, and the refresh MUST
NOT touch the IOC candidates file (PHASE2's input). Below-bar stories
(single-source, under-scored) never queue.

Run: python3 engine/test_cti_pass.py   (exit 0 = pass)
"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cti  # noqa: E402
import cti_pass as cp  # noqa: E402

FAILS = []


def check(name, cond):
    print(("  ok  " if cond else "  FAIL") + f" {name}")
    if not cond:
        FAILS.append(name)


def mkstory(sdir, sid, n_sources=2, score=5.0):
    with open(os.path.join(sdir, sid + ".json"), "w") as fh:
        json.dump({"id": sid, "title": f"Title {sid}", "score": score,
                   "n_sources": n_sources, "events": []}, fh)


root = tempfile.mkdtemp()
sdir = os.path.join(root, "stories")
cdir = os.path.join(root, "cti")
os.makedirs(sdir)
os.makedirs(cdir)
qpath = os.path.join(root, "cti-queue.json")
# PHASE2's input — the refresh step must leave it byte-identical.
ioc_sentinel = os.path.join(root, "iocs-candidates.json")
with open(ioc_sentinel, "w") as fh:
    json.dump({"generated": "2026-10-17", "candidates": [{"value": "evil.example"}]}, fh)
before = open(ioc_sentinel, "rb").read()

mkstory(sdir, "case-a", n_sources=2, score=5.0)   # queued, then covered
mkstory(sdir, "case-b", n_sources=3, score=8.0)   # queued, stays uncovered
mkstory(sdir, "single-source", n_sources=1, score=9.0)  # below source bar
mkstory(sdir, "low-score", n_sources=4, score=0.5)      # below score bar

# PHASE1: queue step on a store with no records.
q1 = cp.write_queue(stories_dir=sdir, cti_dir=cdir, queue_path=qpath)
check("PHASE1 queues the two eligible cases",
      sorted(e["id"] for e in q1) == ["case-a", "case-b"])
check("PHASE1 queue file matches the returned queue",
      json.load(open(qpath))["stories"] == q1)
check("below-bar stories never queue",
      all(e["id"] not in ("single-source", "low-score") for e in q1))

# PHASE2: author a record for case-a (record basename == story id).
with open(os.path.join(cdir, "case-a.json"), "w") as fh:
    json.dump({"story_id": "case-a", "title": "Title case-a"}, fh)
check("covered_ids sees the just-written record", cp.covered_ids(cdir) == {"case-a"})

# PHASE3: re-run ONLY the queue step.
q2 = cp.write_queue(stories_dir=sdir, cti_dir=cdir, queue_path=qpath)
check("refresh drops the just-covered id",
      sorted(e["id"] for e in q2) == ["case-b"])
check("refreshed queue file excludes the covered id",
      [e["id"] for e in json.load(open(qpath))["stories"]] == ["case-b"])
check("refresh leaves the IOC candidates file untouched",
      open(ioc_sentinel, "rb").read() == before)

# compute_queue is pure: same inputs, same outputs, no I/O.
cards = cp.load_story_cards(stories_dir=sdir)
check("compute_queue pure recompute agrees",
      cp.compute_queue(cards, {"case-a"}) == q2)

# 2026-11-12 audit Issue 2 / Rec 4: a record whose only references are
# rewrite-mill hosts must be flagged IN THE QUEUE, not silently accepted.
flag_root = tempfile.mkdtemp()
flag_stories = os.path.join(flag_root, "stories")
flag_cti = os.path.join(flag_root, "cti")
os.makedirs(flag_stories)
os.makedirs(flag_cti)
mkstory(flag_stories, "flagged-story")
with open(os.path.join(flag_cti, "flagged-story.json"), "w") as fh:
    json.dump({"story_id": "flagged-story", "title": "Title flagged-story",
               "references": ["https://secquill.com/articles/rewrite-of-a-primary-report/"]}, fh)
flag_q = cp.write_queue(stories_dir=flag_stories, cti_dir=flag_cti,
                        queue_path=os.path.join(flag_root, "cti-queue.json"))
payload = json.load(open(os.path.join(flag_root, "cti-queue.json")))
check("flagged record does not displace eligible queue entries",
      [e["id"] for e in flag_q] == [])
check("queue surfaces the rewrite-mill reference flag",
      [f["id"] for f in payload.get("reference_flags", [])] == ["flagged-story"])
check("queue flag names the rewrite-mill host",
      "secquill.com" in payload["reference_flags"][0]["reason"])

# 2026-11-19 audit Issue 3 / Rec 7 (prevention half): the published Overlord
# RAT record carried T1542 Pre-OS Boot while none of its ten source events
# mentioned boot/UEFI/MBR/firmware. Pin that pre-fix shape as the FAILING
# fixture; a real bootkit record is the PASSING one. The gate is staged: warn
# reports the whole corpus, hard fails only records updated on/after cutoff.
OVERLORD_PRE_FIX = {
    "story_id": "north-korea-linked-hackers-hide-overlord-rat-server-addresses-in",
    "title": "North Korea-Linked Hackers Hide Overlord RAT Server Addresses in Solana Blockchain Transactions",
    "actors": ["UAT-12643", "UNK_DeadDrop"],
    "malware": ["Overlord RAT", "Good Game stealer", "cryptocurrency clipboard hijacker"],
    "campaigns": ["UAT-12643 Solana-memo dead-drop C2 campaign"],
    "cves": [],
    "victim_sectors": ["financial", "cryptocurrency", "telecommunications"],
    "geography": ["Europe"],
    "attack": [
        {"id": "T1102", "tactic": "command-and-control", "name": "Web Service"},
        {"id": "T1071", "tactic": "command-and-control", "name": "Application Layer Protocol"},
        {"id": "T1115", "tactic": "collection", "name": "Clipboard Data"},
        {"id": "T1542", "tactic": "stealth", "name": "Pre-OS Boot"},
        {"id": "T1547", "tactic": "persistence", "name": "Boot or Logon Autostart Execution"},
    ],
    "references": [
        "https://gbhackers.com/solana-blockchain-transactions/",
        "https://malware.news/t/uat-12643-suspected-north-korea-aligned-actor-blends-blockchain-resilience-with-targeted-infostealing/127417",
        "https://www.proofpoint.com/us/blog/threat-insight/dont-fear-repo-unkdeaddrop-phishing-campaign-targets-developers-steal",
        "https://www.chainalysis.com/blog/etherhiding-blockchain-dead-drops/",
        "https://alcybr.com/blog/talos-finds-uat-12643-hiding-c2-addresses-in-solana-transactions",
    ],
    "updated_at": "2026-11-19T12:51:47Z",
    "detections": {"sigma": True, "yara": True},
}
BOOTKIT_GROUNDED = {
    "story_id": "blackx-uefi-bootkit-bypasses-secure-boot",
    "title": "BlackX UEFI bootkit bypasses Secure Boot",
    "actors": [],
    "malware": ["BlackX"],
    "campaigns": [],
    "cves": [],
    "victim_sectors": [],
    "geography": [],
    "attack": [{"id": "T1542", "tactic": "stealth", "name": "Pre-OS Boot"}],
    "references": ["https://eclypsium.com/blog/blackx-uefi-bootkit/"],
    "updated_at": "2026-11-20T09:00:00Z",
    "detections": {"sigma": False, "yara": True},
}

ground_root = tempfile.mkdtemp()
ground_stories = os.path.join(ground_root, "stories")
ground_events = os.path.join(ground_root, "events")
os.makedirs(ground_stories)
os.makedirs(ground_events)
OVERLORD_EVENTS = [
    ("rss:overlord-solana", "North Korea-Linked Hackers Hide Overlord RAT Server Addresses in Solana Blockchain Transactions",
     "A Windows remote access trojan uses Solana transaction memos to conceal its HTTPS command-and-control addresses. Talos tracks the operators as UAT-12643."),
    ("desk:overlord-deaddrop", "UNK_DeadDrop phishing campaign targets developers",
     "Proofpoint describes phishing emails with developer job lures that led to malicious GitHub repositories and a cross-platform stealer."),
    ("desk:overlord-chainalysis", "EtherHiding and blockchain dead drops",
     "Chainalysis reports that dead drops store payloads and C2 addresses in on-chain transactions; the Overlord clipboard component was also observed."),
]
with open(os.path.join(ground_stories, OVERLORD_PRE_FIX["story_id"] + ".json"), "w") as fh:
    json.dump({"id": OVERLORD_PRE_FIX["story_id"],
               "events": [{"event_id": eid} for eid, _t, _b in OVERLORD_EVENTS]}, fh)
for eid, title, body in OVERLORD_EVENTS:
    with open(os.path.join(ground_events, eid + ".json"), "w") as fh:
        json.dump({"id": eid, "title": title}, fh)
    with open(os.path.join(ground_events, eid + ".md"), "w") as fh:
        fh.write(body + "\n")
boot_id = BOOTKIT_GROUNDED["story_id"]
with open(os.path.join(ground_stories, boot_id + ".json"), "w") as fh:
    json.dump({"id": boot_id, "events": [{"event_id": "rss:bootkit"}]}, fh)
with open(os.path.join(ground_events, "rss:bootkit.json"), "w") as fh:
    json.dump({"id": "rss:bootkit", "title": "BlackX UEFI bootkit bypasses Secure Boot"}, fh)
with open(os.path.join(ground_events, "rss:bootkit.md"), "w") as fh:
    fh.write("A UEFI bootkit infects the boot image before Windows loads and "
             "bypasses Secure Boot.\n")

ground_records = {OVERLORD_PRE_FIX["story_id"]: OVERLORD_PRE_FIX,
                  boot_id: BOOTKIT_GROUNDED}
logs = []
warn_errs = cti.validate_records(ground_records, stories_dir=ground_stories,
                                 events_dir=ground_events, stage="warn",
                                 hard_after="2026-11-19", log=logs.append)
check("warn stage never fails a record", warn_errs == [])
check("warn stage surfaces the Overlord T1542 case",
      any("T1542 Pre-OS Boot" in line and OVERLORD_PRE_FIX["story_id"] in line
          for line in logs))
check("warn stage does not accuse a grounded bootkit record",
      not any(boot_id + ":" in line for line in logs))
hard_errs = cti.validate_records(ground_records, stories_dir=ground_stories,
                                 events_dir=ground_events, stage="hard",
                                 hard_after="2026-11-19", log=lambda _m: None)
check("hard stage fails a new record with ungrounded techniques",
      len([e for e in hard_errs if OVERLORD_PRE_FIX["story_id"] in e]) == 1)
check("hard stage keeps a legitimately grounded bootkit record",
      not [e for e in hard_errs if boot_id in e])
legacy = json.loads(json.dumps(OVERLORD_PRE_FIX))
legacy["updated_at"] = "2026-11-18T12:00:00Z"
legacy_errs = cti.validate_records({OVERLORD_PRE_FIX["story_id"]: legacy},
                                   stories_dir=ground_stories,
                                   events_dir=ground_events, stage="hard",
                                   hard_after="2026-11-19",
                                   log=lambda _m: None)
check("pre-cutoff records stay a warn-only backlog", legacy_errs == [])

if FAILS:
    print(f"{len(FAILS)} FAILURES: {FAILS}")
    sys.exit(1)
print("all cti-pass queue-refresh contract checks passed")
