#!/usr/bin/env python3
"""One-time deterministic dedup repair for the story store.

Repairs damage left by the triage schema drift (Aug 17-24, 2026), when keeps
were misparsed as "create NEW story" and events were double-referenced:

  1. Same-slug-base active stories (foo / foo-2 / foo-3) whose titles match
     (jaccard >= 0.4) or that share an event -> merged into one canonical
     story (most events, then most sources, then earliest first_seen).
  2. Active stories sharing an event with similar titles (jaccard >= 0.30)
     -> merged the same way (e.g. two outlets' story on one incident).
  3. Remaining events referenced by several active stories -> kept in the
     story whose title is most similar to the event's, stripped elsewhere
     (an event belongs to exactly one story).

Emptied shells keep their json with "merged_into" so old URLs redirect.
Scores and the needs-analysis queue are rebuilt afterwards (same as
triage apply). Run with --dry-run to preview.

Usage: python3 repair_dedupe.py [--dry-run]
"""
import glob
import json
import os
import re
import sys
from datetime import datetime, timezone

from build_registry import domain_of
from score import SB_DEFAULTS as _SB_DEFAULTS, backfill_score_breakdown
from merge import (GENERIC, DATE_STOP, _norm_tokens, _series_codes,
                   title_jaccard as jac, distinct_series_codes,
                   distinct_advisory_ids, title_discriminators)
from store import load_events, write_json

ENGINE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ENGINE, "data")
STORIES = os.path.join(DATA, "stories")
EVENTS = os.path.join(DATA, "events")
ANALYSIS = os.path.join(DATA, "analysis")
NEEDS = os.path.join(DATA, "needs-analysis.json")
HOT_THRESHOLD = 3.3


def load_stories():
    out = {}
    for f in glob.glob(os.path.join(STORIES, "*.json")):
        s = json.load(open(f))
        out[s["id"]] = s
    return out


# Title-verb filler moved to merge.FILLER (shared with audit's duplicate
# suspects); jac/distinct_codes re-exported from merge for compatibility.
distinct_codes = distinct_series_codes


def canon(group):
    return sorted(group, key=lambda s: (-len(s["events"]),
                                        -len(s.get("sources", [])),
                                        s.get("first_seen", ""),
                                        s["id"]))[0]


def merge_story(stories, frm, into, log):
    if frm == into or stories[frm].get("merged_into"):
        return
    tgt = stories[into]
    for ref in stories[frm].get("events", []):
        if any(r["event_id"] == ref["event_id"] for r in tgt["events"]):
            continue
        tgt["events"].append(ref)
    tgt["sources"] = list(dict.fromkeys(tgt.get("sources", []) + stories[frm].get("sources", [])))
    tgt["n_sources"] = len(tgt["sources"])
    tgt["cves"] = sorted(set(tgt.get("cves", [])) | set(stories[frm].get("cves", [])))
    tgt["first_seen"] = min(tgt.get("first_seen", "9999"), stories[frm].get("first_seen", "9999"))
    tgt["last_seen"] = max(tgt.get("last_seen", ""), stories[frm].get("last_seen", ""))
    stories[frm]["merged_into"] = into
    stories[frm]["events"] = []
    stories[frm]["n_sources"] = 0
    # The loser is now a redirect shell with no events of its own. Keeping its
    # pre-merge score/breakdown left a hot empty story for every consumer that
    # reads score without first checking merged_into (2026-11-16 audit Issue 5,
    # decision 92a620349a94). Zero both at the point of merge; the canonical's
    # own score and breakdown are untouched.
    stories[frm]["score"] = 0.0
    stories[frm]["score_breakdown"] = {}
    log.append(f"merge {frm} -> {into}")


def strip_double_refs(stories, events, log):
    for _ in range(5):                      # to fixpoint
        changed = False
        owners = {}
        for sid, s in stories.items():
            if s.get("merged_into"):
                continue
            for r in s.get("events", []):
                owners.setdefault(r["event_id"], set()).add(sid)
        for eid, sids in owners.items():
            if len(sids) < 2:
                continue
            ev = events.get(eid)
            ev_title = ev.get("title", "") if ev else ""
            ranked = sorted(sids, key=lambda sid: (-jac(stories[sid].get("title", ""), ev_title),
                                                   -len(stories[sid]["events"]), sid))
            keeper = ranked[0]
            for sid in ranked[1:]:
                stories[sid]["events"] = [r for r in stories[sid]["events"] if r["event_id"] != eid]
                changed = True
                if not stories[sid]["events"] and not stories[sid].get("merged_into"):
                    stories[sid]["merged_into"] = keeper
                    log.append(f"shell {sid} -> {keeper}")
        if not changed:
            break


def redirect_target(stories, sid):
    """Follow merged_into to the live canonical story; cycle-safe."""
    seen = set()
    while sid in stories and stories[sid].get("merged_into") and sid not in seen:
        seen.add(sid)
        sid = stories[sid]["merged_into"]
    return sid if sid in stories and not stories[sid].get("merged_into") else None


def break_cycles(stories, log):
    """Historic mutual merges left A->B->A pointer cycles. In each cycle the
    member with the fewest events (then lexicographic id) becomes the shell
    pointing at the cycle's other live member."""
    visited = set()
    for sid in stories:
        if sid in visited:
            continue
        chain, cur = [], sid
        while cur in stories and stories[cur].get("merged_into") and cur not in chain:
            chain.append(cur)
            cur = stories[cur]["merged_into"]
        visited.update(chain)
        if cur not in chain or cur not in stories or not stories[cur].get("merged_into"):
            continue                          # no cycle reachable from sid
        cyc = chain[chain.index(cur):] + [cur]
        members = sorted(set(cyc), key=lambda x: (len(stories[x].get("events", [])), x))
        shell, keep = members[0], members[1]
        stories[shell]["merged_into"] = keep
        stories[keep]["merged_into"] = None   # keep becomes the live canonical
        visited.update(members)
        log.append(f"cycle broken: {shell} -> {keep} (live)")


def heal_orphan_shells(stories, events, log):
    """0a.1 Redirect shells whose merged_into chain never reaches a live story.

    The 2026-09-11 `.json`-suffixed story refs made triage mint `<slug>-2`
    twins, move the shell's events into them, then the twins were dropped while
    the tracked shell kept the dangling pointer. We recover: a stranded
    (unreferenced, non-excluded) event whose title matches the shell is put
    back, then the pointer is cleared so the shell is live again. A shell with
    no recoverable event simply becomes an eventless story."""
    referenced = {r["event_id"] for s in stories.values()
                  for r in s.get("events", [])}
    stranded = {eid: ev for eid, ev in events.items()
                if eid not in referenced and not ev.get("excluded")}
    for sid, s in stories.items():
        if not s.get("merged_into") or redirect_target(stories, sid) is not None:
            continue
        recovered = 0
        for eid in list(stranded):
            if jac(s.get("title", ""), stranded[eid].get("title", "")) >= 0.5:
                s.setdefault("events", []).append(
                    {"event_id": eid, "label": "original"})
                del stranded[eid]
                recovered += 1
        s.pop("merged_into", None)
        log.append(f"orphan shell {sid} -> live (recovered {recovered} events)")


def recompute_derived_fields(stories, events, only=None):
    """(0c) derived-fields sweep: absorb unions last_seen/cves/sources in, but
    the drift incident stripped events without rolling them back — dead
    stories stayed "hot" on timestamps (and CVEs) of events they no longer
    hold. Recompute from current events for every live story — or, when `only`
    is a set of story ids (the score-0 sweep passes just its winners), that
    subset only. Returns the count of stories whose derived fields changed."""
    recomputed = 0
    for sid, s in stories.items():
        if only is not None and sid not in only:
            continue
        if s.get("merged_into") or not s.get("events"):
            continue
        last, cves, sources = "", set(), []
        for r in s["events"]:
            e = events.get(r["event_id"])
            if not e:
                continue
            last = max(last, e.get("published_at", "") or "")
            cves |= set(e.get("cves") or [])
            d = domain_of(e["url"]) if e.get("url") else ""
            if d and d not in sources:
                sources.append(d)
        if (s.get("last_seen") != (last or s.get("last_seen", ""))
                or set(s.get("cves", [])) != cves or s.get("sources") != sources):
            s["last_seen"] = last or s.get("last_seen", "")
            s["cves"] = sorted(cves)
            s["sources"] = sources
            s["n_sources"] = len(sources)
            recomputed += 1
    return recomputed


def main():
    dry = "--dry-run" in sys.argv
    stories = load_stories()
    events = load_events()
    log = []

    # 0a. merged_into pointer cycles first: redirects must terminate
    break_cycles(stories, log)

    # 0a.1 dangling redirect shells (the `.json`-suffixed-twin aftermath): the
    # twin was written, the shell redirected to it, then the twin was removed
    # while the pointer stuck around. Re-home any stranded event that belongs
    # to the shell and make it live again, so old URLs resolve and no event is
    # left unrendered; a shell with no recoverable event becomes an ordinary
    # (eventless) story the audit reports as a ghost.
    heal_orphan_shells(stories, events, log)

    # 0b. shells that still hold events (a mechanical merge once deposited
    # into a merged-away story): move them to the redirect target
    for s in stories.values():
        tgt = redirect_target(stories, s.get("merged_into")) if s.get("merged_into") else None
        if not tgt or not s.get("events"):
            continue
        moved_n = 0
        for ref in s["events"]:
            if not any(r["event_id"] == ref["event_id"] for r in stories[tgt]["events"]):
                stories[tgt]["events"].append(ref)
                moved_n += 1
        s["events"] = []
        s["n_sources"] = 0
        log.append(f"shell {s['id']} -> {tgt} (recovered {moved_n} event refs)")

    # 1. same-slug-base duplicate groups
    by_base = {}
    for s in stories.values():
        if not s.get("merged_into") and s.get("events"):
            by_base.setdefault(re.sub(r"-\d+$", "", s["id"]), []).append(s)
    for base, group in by_base.items():
        if len(group) < 2:
            continue
        ids = [s["id"] for s in group]
        c = canon(group)
        for s in group:
            shares = bool({r["event_id"] for r in s["events"]} &
                          {r["event_id"] for r in c["events"]})
            same_advisory = (distinct_codes(s["title"], c["title"])
                             or distinct_advisory_ids(s["id"], c["id"]))
            if s is not c and not same_advisory and (jac(s["title"], c["title"]) >= 0.4 or shares):
                merge_story(stories, s["id"], c["id"], log)

    # 2. shared-event + similar-title pairs
    for _ in range(5):
        owners = {}
        for sid, s in stories.items():
            if s.get("merged_into"):
                continue
            for r in s.get("events", []):
                owners.setdefault(r["event_id"], set()).add(sid)
        pairs = set()
        for sids in owners.values():
            if len(sids) > 1:
                sids = sorted(sids)
                for i in range(len(sids)):
                    for j in range(i + 1, len(sids)):
                        pairs.add((sids[i], sids[j]))
        changed = False
        for a, b in pairs:
            if stories[a].get("merged_into") or stories[b].get("merged_into"):
                continue
            ta, tb = stories[a]["title"], stories[b]["title"]
            # >= 2 shared discriminators (not filler verbs) + similarity floor:
            # a shared roundup event alone is NOT evidence of same story
            if len(title_discriminators(ta) & title_discriminators(tb)) >= 2 and jac(ta, tb) >= 0.30 \
                    and not distinct_codes(ta, tb):
                c = canon([stories[a], stories[b]])
                other = b if c["id"] == a else a
                merge_story(stories, other, c["id"], log)
                changed = True
        if not changed:
            break

    # 3. remaining double-referenced events -> single owner
    strip_double_refs(stories, events, log)

    # 0c. derived-fields sweep (see recompute_derived_fields): full-store pass
    # on the repair path; the score-0 sweep calls the same function scoped to
    # its winners.
    recomputed = recompute_derived_fields(stories, events)
    if recomputed:
        log.append(f"derived fields recomputed on {recomputed} stories "
                   f"(stale last_seen/cves/sources rolled back)")

    print(f"repair: {len(log)} actions")
    for line in log:
        print(" ", line)
    if dry:
        print("dry-run: nothing written")
        return

    import score as score_mod
    from store import load_social_posts
    reddit_posts = load_social_posts()
    queue = []
    for s in stories.values():
        write_json(os.path.join(STORIES, s["id"] + ".json"), s)
        if s.get("merged_into"):
            continue
        try:
            sc = score_mod.hot_score(s, events, reddit_posts)
            s["score"] = sc["score"]
            s["score_breakdown"] = {k: v for k, v in sc.items() if k != "score"}
        except Exception as e:
            # A scoring failure for ONE story must not wipe a valid breakdown
            # or write an empty one (that crashes the SSG render and blocks
            # the publish). Preserve the existing breakdown/score if present;
            # otherwise fall back to a safe zero breakdown with every key.
            print(f"  WARN: score {s['id']}: {e}")
            s.setdefault("score_breakdown", dict(_SB_DEFAULTS))
            s.setdefault("score", 0.0)
        # Crash-safety: guarantee every template key exists, so a stale or
        # missing-key breakdown can never take down the build.
        backfill_score_breakdown(s)
        s.setdefault("score", 0.0)
        write_json(os.path.join(STORIES, s["id"] + ".json"), s)
        if s["score"] >= HOT_THRESHOLD:
            ap = os.path.join(ANALYSIS, s["id"] + ".md")
            marker = (s.get("analysis") or {}).get("updated_at", "")
            if not os.path.exists(ap):
                queue.append(s["id"])
                continue
            newest = max((events.get(r["event_id"], {}).get("published_at", "")
                          for r in s.get("events", [])), default="")
            if newest and newest > marker:
                queue.append(s["id"])
    write_json(NEEDS, {"updated_at": datetime.now(timezone.utc).isoformat(),
                       "stories": queue})
    print(f"repair: rescored, needs-analysis {len(queue)}")


if __name__ == "__main__":
    main()
