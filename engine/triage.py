#!/usr/bin/env python3
"""Tia N. List — LLM triage gate for the hourly pipeline.

The deterministic merge is a fast path, but it cannot judge relevance or do
semantic grouping (Patch Tuesday roundups from different outlets failed to
merge because their titles share no tokens). The LLM triage pass adds the
judgment layer AT INGEST TIME:

  collect          -> writes data/triage/context-<date>.json: NEW events
                      (never triaged, not excluded) + candidate stories, so the
                      LLM can decide keep/drop and correct clustering.
  apply <decisions> -> applies the LLM decisions (keep/drop/merge) to the
                      store, rescoring + re-emitting needs-analysis.

Decision format (data/triage/decisions-<date>.json):
  {"decisions": [
     {"event_id": "mf:159824", "action": "keep", "story": "<existing-slug>|NEW",
      "story_title": "only when NEW", "reason": "optional",
      "exploitation": {"CVE-2026-59310": {"status": "exploited|suspected",
                                          "evidence": "1-2 sentence quote"}}},
     {"event_id": "mf:159825", "action": "drop", "reason": "press release, no substance"}],
   "merges": [{"from": "<slug>", "into": "<slug>"}]}

  ``exploitation`` is OPTIONAL, only for events that name CVEs. Statuses:
  exploited — the event reports OBSERVED in-the-wild exploitation (implants,
  victim counts, campaigns, CISA/EU KEV confirmation); suspected — public exploit
  code/PoC or likely-but-unconfirmed exploitation. Attribute only the CVEs you
  can actually tie to the claim (a bulletin's blanket "actively exploited"
  does NOT flag all 200 CVEs). Omit the field entirely when the event makes no
  exploitation claim. apply() persists it to the event json with
  source="triage" (the deterministic backfill uses source="backfill").

Merged-away stories keep their json with "merged_into" and empty events so old
URLs and digest links resolve (ssg renders them as redirects); they are
excluded from cards/feeds/home.
"""
import glob
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

from merge import (title_jaccard, norm_url, CVE_RE, absorb_cti_on_merge,
                   absorb_analysis_on_merge, sentence_case_lower_title,
                   clear_shell_score)
from ingest import reject_mint_slug
import lifecycle
from store import write_json

ENGINE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ENGINE, "data")
EVENTS = os.path.join(DATA, "events")
STORIES = os.path.join(DATA, "stories")
TRIAGE = os.path.join(DATA, "triage")
STATE = os.path.join(TRIAGE, "state.json")
PENDING = os.path.join(DATA, "social-pending.json")
RUN_TAG = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H%M")

SCHEMA_HINT = (
    'Write decisions as JSON with EXACTLY this shape:\n'
    '{\n'
    '  "decisions": [\n'
    '    {"event_id": "<id>", "action": "keep", "story": "<existing candidate story id>", "reason": "..."},\n'
    '    {"event_id": "<id>", "action": "keep", "story": "NEW", "story_title": "<clean title>", "reason": "..."},\n'
    '    {"event_id": "<id>", "action": "drop", "reason": "..."}\n'
    '  ],\n'
    '  "merges": [{"from": "<fragment story id>", "into": "<canonical story id>"}]\n'
    '}\n'
    'For events marked "low_trust" (AI-drafted aggregator reposts) a decision\n'
    'may carry an optional "provenance" object when you VERIFIED the claim at\n'
    'the named primary source: {"event_id": ..., "action": "keep", ...}\n'
    '  "provenance": {"url": "<primary source url>", "source": "<domain>", "evidence": "<one line>"}\n'
    'Only include provenance when the primary source (vendor advisory, CISA,\n'
    'the named researcher/outlet) really carries the claim — verified\n'
    'provenance lets a low-trust event mint a story and set freshness; without\n'
    'it the event can only amplify an existing story.\n'
    'STRICT KEY NAMES: the array key is "decisions" (never "events"); the story\n'
    'key is "story" (never "story_id"); "story" holds a candidate_stories id\n'
    'verbatim or the literal string "NEW". Optional per-event field\n'
    '"exploitation": {"CVE-...": {"status": "exploited|suspected", "evidence": "1-2 sentences"}}.'
)
NEEDS = os.path.join(DATA, "needs-analysis.json")
ANALYSIS = os.path.join(DATA, "analysis")
HOT_THRESHOLD = 3.3      # 0-10 scale (was 2.0 on 0-6); same analysis-queue bar as merge.py

# SSG "Why this score" backfill helper + defaults live in score.py (so a
# story missing any breakdown key can't raise jinja UndefinedError and abort
# the build).
from score import SB_DEFAULTS as _SB_DEFAULTS, backfill_score_breakdown

NOW = datetime.now(timezone.utc)
TODAY = NOW.strftime("%Y-%m-%d")


def _load_state():
    if os.path.exists(STATE):
        return json.load(open(STATE))
    return {"processed": []}


def _save_state(st):
    os.makedirs(TRIAGE, exist_ok=True)
    write_json(STATE, st)


def _load_stories():
    out = {}
    for f in glob.glob(os.path.join(STORIES, "*.json")):
        s = json.load(open(f))
        out[s["id"]] = s
    return out


def _slugify(title, taken):
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:64].rstrip("-")
    # 2026-11-18 audit Issue 6 / Rec 5: never mint an empty, all-digit or
    # numeric-lead buyer's-guide slug (the `11 Cloud Email Security ...`
    # family). "" means REFUSED — callers must not create a story.
    if reject_mint_slug(title, slug):
        return ""
    n = 2
    base = slug
    while slug in taken:
        slug = f"{base}-{n}"
        n += 1
    return slug


def collect():
    from store import load_events
    events = load_events()
    state = _load_state()
    processed = set(state["processed"])
    new = [e for eid, e in events.items()
           if eid not in processed and not e.get("excluded")
           and not eid.startswith("desk:")]   # desk backfills: pre-adjudicated
    new.sort(key=lambda e: e.get("published_at", ""), reverse=True)

    # Only the recent window needs LLM judgment — events older than 48h were
    # already clustered by the deterministic merge (acceptable for history).
    # Mark everything outside the window processed so it never resurfaces.
    cutoff = (NOW - timedelta(hours=48)).strftime("%Y-%m-%dT%H:%M:%SZ")
    recent, older = [], []
    for e in new:
        (recent if (e.get("published_at", "") >= cutoff) else older).append(e)
    recent = recent[:30]                       # cap the per-run LLM batch (30-min window)
    for e in older:
        processed.add(e["id"])
    _save_state({"processed": sorted(processed)})

    stories = _load_stories()
    # Cold tier: frozen stories are invisible to triage candidate collection
    # (one frozen_ids() call for the whole stories section) — the LLM never
    # sees them as keep targets, so the freeze stops collecting work too.
    frozen = lifecycle.frozen_ids()
    cutoff3 = (NOW - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    cands = [s for s in stories.values()
             if not s.get("merged_into") and s["id"] not in frozen
             and (s.get("last_seen", "") >= cutoff3 or s.get("score", 0) >= HOT_THRESHOLD)]
    cands.sort(key=lambda s: s.get("last_seen", ""), reverse=True)
    cands = cands[:40]

    # Duplicate suspects: active stories whose slug base collides with another
    # active story (the -2/-3 suffix pattern) or that share an event with one.
    # Surfaced regardless of age so stranded duplicates can still be merged.
    by_base, ev_owners = {}, {}
    for s in stories.values():
        if s.get("merged_into"):
            continue
        by_base.setdefault(re.sub(r"-\d+$", "", s["id"]), []).append(s["id"])
        for r in s.get("events", []):
            ev_owners.setdefault(r["event_id"], set()).add(s["id"])
    suspect_ids = set()
    for base, group in by_base.items():
        if len(group) > 1:
            suspect_ids.update(group)
    for owners in ev_owners.values():
        if len(owners) > 1:
            suspect_ids.update(owners)
    cands += [stories[sid] for sid in sorted(suspect_ids)
              if sid not in frozen
              and sid not in {c["id"] for c in cands}][:20]

    # Semantic-affinity candidates: the recency fill above structurally misses
    # a story that went quiet hours ago (2026-09-16: four Oracle CPU events
    # were kept as NEW fragments because the morning announcement story had
    # fallen out of the top-40 recency window and shared no tokens with the
    # reworded coverage). Force-include live stories that share a CVE with an
    # incoming event, plus the strongest title-overlap matches — sub-merge-
    # floor jaccard still tells the LLM "same topic, reworded". Candidates
    # only; the judgment stays with the model.
    ev_cves = set()
    for e in recent:
        ev_cves |= {c.upper() for c in (e.get("cves") or [])}
        ev_cves |= {c.upper() for c in CVE_RE.findall(e.get("title") or "")}
    have = {c["id"] for c in cands}
    extra = [s for s in stories.values()
             if not s.get("merged_into") and s["id"] not in frozen
             and s["id"] not in have and ev_cves
             and ev_cves & {c.upper() for c in s.get("cves", [])}]
    overlapped = []
    for s in stories.values():
        if s.get("merged_into") or s["id"] in have or s["id"] in frozen:
            continue
        j = max((title_jaccard(e.get("title") or "", s.get("title", ""))
                 for e in recent), default=0.0)
        if j >= 0.25:
            overlapped.append((j, s["id"]))
    extra_ids = {s["id"] for s in extra}
    extra += [stories[sid] for _j, sid in
              sorted(overlapped, key=lambda x: -x[0])[:10]
              if sid not in extra_ids]
    cands += extra[:20]

    def _event_title(refs):
        for r in refs or []:
            ev = events.get(r.get("event_id"))
            if ev:
                return ev.get("title", "")
        return ""

    os.makedirs(TRIAGE, exist_ok=True)
    ctx = {
        "date": TODAY,
        "decisions_path": f"engine/data/triage/decisions-{RUN_TAG}.json",
        "instructions": (
            "For every new event decide: (1) keep or drop — keep only stories worth "
            "covering (real security events, vulnerabilities, attacks, breaches, "
            "advisories with substance); drop press releases, vendor marketing, "
            "generic explainers, and anything duplicating an existing story. "
            "(2) If keep, assign the event to the RIGHT story: an existing candidate "
            "story id if it belongs there (this FIXES mechanical clustering — e.g. "
            "different outlets' Patch Tuesday roundups are ONE story), or NEW with a "
            "clean story_title. (3) merges: list candidate stories that are really "
            "the same story (from = fragment, into = the most complete one). "
            "(4) For every kept event that names CVEs, optionally assess exploitation: "
            "exploited = the event reports OBSERVED in-the-wild exploitation (implants, "
            "victim counts, campaigns, CISA/EU KEV confirmation); suspected = public exploit "
            "code/PoC or likely-but-unconfirmed. Attribute ONLY the CVEs you can tie to "
            "the claim — a bulletin's blanket 'actively exploited' does NOT flag all its "
            "CVEs. Omit the exploitation field when the event makes no claim.\n"
            "(5) LOW-TRUST events (\"low_trust\": true — AI-drafted aggregator reposts, "
            "late and overstated): treat as unverified leads. When the text attributes "
            "the claim to a named primary source (a researcher firm like watchTowr, a "
            "vendor advisory, CISA, a major outlet) and attribution_urls or a web "
            "search (/home/ubuntu/repos/cronman/bin/web-search.sh \"query\") locate "
            "that primary source CONFIRMING the claim, include a provenance object in "
            "the decision: {\"url\": <primary url>, \"source\": <domain>, "
            "\"evidence\": <one line>, \"verified\": true}. VERIFIED provenance lets "
            "the event mint a story (credited to the primary source) and count as a "
            "development; without it, a low-trust event can only attach to an EXISTING "
            "story, never mint. If you cannot verify, keep/drop on normal merit and "
            "omit provenance.\n\n"
            + SCHEMA_HINT),
        "new_events": [{
            "id": e["id"], "title": e.get("title", ""),
            "source": e.get("source", ""), "published_at": e.get("published_at", ""),
            "cves": e.get("cves", []),
            "low_trust": bool(e.get("low_trust")),
            "attribution_urls": e.get("attribution_urls", []),
            "snippet": (e.get("content_md") or "")[:220].replace("\n", " "),
        } for e in recent],
        "candidate_stories": [{
            "id": s["id"], "title": s.get("title", ""),
            "n_events": len(s.get("events", [])), "last_seen": s.get("last_seen", ""),
            "first_event_title": _event_title(s.get("events")),
        } for s in cands],
    }
    path = os.path.join(TRIAGE, f"context-{RUN_TAG}.json")
    write_json(path, ctx)
    print(f"triage: {len(recent)} new events (48h window, capped), {len(cands)} candidate stories -> {path}")
    print(f"triage: write decisions to {ctx['decisions_path']}")


def _read_event(eid):
    p = os.path.join(EVENTS, eid + ".json")
    return json.load(open(p)) if os.path.exists(p) else None


def _clean_story_ref(v):
    """Normalize an agent-written story reference to a bare story id.

    The id IS the slug, but agents routinely write the file they just read
    (`foo.json`) or a path (`engine/data/stories/foo.json`). Left as-is,
    `target not in stories` fires and _new_story mints a `foo-2` twin for an
    event that belongs in `foo` — 2026-09-11: nine keep decisions in one
    decisions file carried a `.json` suffix, triage minted nine twins (some
    empty shells), the duplicates broke the digest backlink lint, and the
    publish aborted for the rest of the day while the twins stayed
    uncommitted and were re-minted every hour.
    """
    if not isinstance(v, str):
        return v
    s = v.strip().strip('"').strip("'")
    s = s.rsplit("/", 1)[-1]
    if s.endswith(".json"):
        s = s[:-5]
    return s or None


def _normalize_decisions(dec):
    """Tolerant front end for LLM-written decision files. The documented
    schema is {"decisions": [...], "merges": [...]}, but models drift (seen in
    the wild: top-level "events", "keep"/"drop" lists, "story_id" instead of
    "story", exploitation values as bare strings). Accept the variants, count
    what cannot be salvaged so apply() can report it loudly instead of
    silently discarding the run's judgment."""
    out, ignored = [], 0
    raw = dec.get("decisions")
    if not isinstance(raw, list):
        raw = dec.get("events")
    if not isinstance(raw, list):
        raw = ([dict(d, action="keep") for d in dec.get("keep", []) if isinstance(d, dict)] +
               [dict(d, action="drop") for d in dec.get("drop", []) if isinstance(d, dict)])
    for d in raw if isinstance(raw, list) else []:
        if not isinstance(d, dict):
            ignored += 1
            continue
        eid = d.get("event_id") or d.get("id")
        action = d.get("action")
        if action not in ("keep", "drop"):
            if d.get("story") or d.get("story_id") or d.get("story_title"):
                action = "keep"
            elif str(d.get("drop", "")).lower() in ("true", "1"):
                action = "drop"
            else:
                ignored += 1
                continue
        if not eid:
            ignored += 1
            continue
        norm = {"event_id": eid, "action": action,
                "story": _clean_story_ref(d.get("story") or d.get("story_id")),
                "story_title": d.get("story_title"), "reason": d.get("reason") or d.get("rationale")}
        norm["provenance"] = d.get("provenance") if isinstance(d.get("provenance"), dict) else {}
        ex = {}
        if isinstance(d.get("exploitation"), dict):
            for cve, v in d["exploitation"].items():
                if isinstance(v, str):
                    v = {"status": v}
                if isinstance(v, dict):
                    ex[cve] = v
        norm["exploitation"] = ex
        out.append(norm)
    merges = dec.get("merges", []) if isinstance(dec.get("merges", []), list) else []
    merges = [dict(m, **{"from": _clean_story_ref(m.get("from")),
                         "into": _clean_story_ref(m.get("into"))})
              if isinstance(m, dict) else m for m in merges]
    return out, merges, ignored


def _recompute_derived(story):
    """Derived fields must reflect ONLY the events a story currently holds.
    Absorb unions last_seen/cves/sources in, but strips (drop/reassign/merge)
    never rolled them back — a stripped event left its timestamp and CVEs
    behind, resurrecting dead stories in the hot scores (2026-08-24 metabase
    incident: 12-day-old story scored hot on a roundup's last_seen)."""
    last, cves, sources = "", set(), []
    for r in story.get("events", []):
        e = _read_event(r["event_id"])
        if not e:
            continue
        last = max(last, e.get("published_at", "") or "")
        cves |= set(e.get("cves") or [])
        d = _domain(e.get("url"))
        if d and d not in sources:
            sources.append(d)
    if story["events"]:
        story["last_seen"] = last or story.get("last_seen", "")
        story["cves"] = sorted(cves)
        story["sources"] = sources
    story["n_sources"] = len(story.get("sources", []))


def _strip_event_refs(stories, eid, keep_sid):
    """An event lives in exactly ONE story: drop stale references the
    mechanical merge left in other stories. Returns slugs emptied by the
    strip so callers can redirect them."""
    emptied = []
    for sid, s in stories.items():
        if sid == keep_sid or s.get("merged_into"):
            continue
        if any(r["event_id"] == eid for r in s.get("events", [])):
            s["events"] = [r for r in s["events"] if r["event_id"] != eid]
            _recompute_derived(s)          # roll back last_seen/cves/sources too
            if not s["events"]:
                emptied.append(sid)
    return emptied


def _live_target(stories, sid):
    """Follow a merged_into redirect chain to the live canonical story.

    Cycle-safe. Returns None when the chain never reaches a live story
    (unknown id, dangling pointer, or a cycle) so the caller can fall back to
    the mint/URL-attach paths. A keep that names a merged-away slug must land
    on the canonical, never inside a redirect shell: on 2026-11-03 two keeps
    (the Oracle EBS CVE-2026-101767 story and a Teams help-desk piece) wrote
    their events into shells, which broke audit.py's `dedup_invariants`
    in-shell invariant and left both events unrendered."""
    seen = set()
    while sid in stories and stories[sid].get("merged_into") and sid not in seen:
        seen.add(sid)
        sid = stories[sid]["merged_into"]
    if sid in stories and not stories[sid].get("merged_into"):
        return sid
    return None


def _enforce_shell_invariants(stories):
    """Write-time invariant: a redirect shell holds ZERO events.

    Every path above marks a story away by setting ``merged_into`` and is
    expected to leave the shell empty, but nothing ASSERTED it before the
    write: the 2026-10-26 audit opened with `dedup_invariants: in-shell: 2`
    — two emptied shells still carried event references — and only a
    post-hoc data repair (repair_dedupe.py) could fix it. The invariant
    audit.py checks must hold at write time instead.

    A shell found holding events is repaired here, in the same order
    repair_dedupe uses: events move to the live canonical story through the
    redirect chain (they render nowhere inside a shell, which only renders a
    redirect), or are cleared when the chain has no live target. Either way
    the WARN names the shell so a writer that keeps producing this shape
    stays visible in the log. Returns the number of shells repaired.

    Mutation is in place; the caller persists the store.
    """
    repaired = 0
    for sid in sorted(stories):
        s = stories[sid]
        if not s.get("merged_into") or not s.get("events"):
            continue
        target = _live_target(stories, sid)
        moved = 0
        if target:
            for ref in list(s["events"]):
                ev = _read_event(ref.get("event_id", ""))
                if ev and _absorb(stories[target], ev, "update"):
                    ev["kind"] = "update"
                    _write_event(ev)
                    moved += 1
        print(f"  WARN: shell invariant: {sid} (merged_into "
              f"{s['merged_into']}) held {len(s.get('events', []))} event(s) "
              f"-> {'moved to ' + target if moved else 'cleared, no live target'}")
        s["events"] = []
        s["n_sources"] = 0
        clear_shell_score(s)
        repaired += 1
    return repaired


def _sole_holder(stories, eid):
    """The active story whose ONLY event is this one (the mechanical merge's
    fresh mint). Reusing it instead of creating a twin prevents -2 slug
    duplicates when the LLM says NEW for an event merge.py already placed."""
    for sid, s in stories.items():
        if s.get("merged_into"):
            continue
        evs = s.get("events", [])
        if len(evs) == 1 and evs[0]["event_id"] == eid:
            return sid
    return None


def _write_event(e):
    write_json(os.path.join(EVENTS, e["id"] + ".json"), e)


def _domain(url):
    m = re.match(r"https?://(?:www\.)?([^/:]+)", url or "")
    return m.group(1).lower() if m else ""


# ── aggregator link-share stubs (2026-11-18 audit Issue 6 / Rec 5) ──────────
# A link-share post is a headline plus `Article link: <url>` and nothing else
# (optionally a `via Mastodon` footer / tag line). It carries no reporting of
# its own: it must AMPLIFY the story that already carries the linked article,
# never mint a standalone story around the aggregator's rephrased headline.
LINK_SHARE_RE = re.compile(r"\barticle\s+link\s*:\s*(https?://[^\s)\]\}>]+)", re.I)
LINK_SHARE_FOOTER_RE = re.compile(
    r"(?im)^\s*(?:via\s+(?:mastodon|reddit)\b|tags?(?:\s+in\s+the\s+original\s+post)?\s*:).*$")


def _words(text):
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def link_share_url(event):
    """The linked article URL when the body is ONLY a link-share stub.

    A full write-up that happens to quote an Article link: line is NOT a stub
    (the residue after removing the link and relay footers must be the event's
    own headline), so real articles keep their normal mint path. Returns ""
    for anything else.
    """
    body = str(event.get("content_md") or event.get("content") or "")
    m = LINK_SHARE_RE.search(body)
    if not m:
        return ""
    url = m.group(1).rstrip(".,;:)")
    rest = LINK_SHARE_RE.sub("", body)
    rest = LINK_SHARE_FOOTER_RE.sub("", rest)
    rest = re.sub(r"https?://\S+", "", rest)
    rest = re.sub(r"\s+", " ", rest).strip(" \t#.,;:-–—")
    return url if not rest or _words(rest) == _words(event.get("title")) else ""


def _link_share_owner(stories, ev, url_owner):
    """Live story that already carries the stub's linked article, or None."""
    url = link_share_url(ev)
    if not url:
        return None
    return (url_owner.get(norm_url(url))
            or url_owner.get(norm_url(ev.get("url") or "")))


def _absorb(story, ev, label):
    """Merge an event into a story (dedupe, update aggregate fields)."""
    refs = [r["event_id"] for r in story["events"]]
    if ev["id"] in refs:
        return False
    story["events"].append({"event_id": ev["id"], "label": label})
    # Unverified low-trust events attach (amplify) but never credit their
    # domain as a story source — the aggregator is a messenger, not a source.
    # Verified provenance credits the PRIMARY domain instead (apply handles it).
    creditable = not (ev.get("low_trust") and not ev.get("provenance"))
    d = _domain(ev.get("url")) if creditable else ""
    if d and d not in story["sources"]:
        story["sources"].append(d)
    story["n_sources"] = len(story["sources"])
    story["cves"] = sorted(set(story.get("cves", [])) | set(ev.get("cves", [])))
    story["first_seen"] = min(story.get("first_seen", ev.get("published_at", "")),
                              ev.get("published_at", ""))
    if ev.get("published_at", "") > story.get("last_seen", ""):
        story["last_seen"] = ev["published_at"]
    return True


def _new_story(stories, title, ev, eid):
    slug = _slugify(title, set(stories))
    if not slug:                        # refused by the mint-slug guard
        return None
    stories[slug] = {
        "id": slug, "title": sentence_case_lower_title(
            re.sub(r"\s+", " ", title).strip()),
        "first_seen": ev.get("published_at", ""), "last_seen": ev.get("published_at", ""),
        "sources": [dom for dom in [_domain(ev.get("url"))] if dom],
        "n_sources": 1 if ev.get("url") else 0,
        "cves": ev.get("cves", []), "score": 0.0,
        "reddit_signal": {"posts": 0, "best_score": 0},
        "events": [{"event_id": eid, "label": "original"}],
    }
    return slug


def _pending_discard(eids):
    """Remove decided event ids from merge's social-pending replay file: a
    keep materialized the story, a drop excluded the event — either way the
    TTL replay has no say left. Never raises."""
    eids = set(eids)
    if not eids:
        return
    try:
        pending = json.load(open(PENDING))
    except (OSError, ValueError):
        return
    if not isinstance(pending, list):
        return
    kept = [p for p in pending
            if isinstance(p, dict) and p.get("id") not in eids]
    if len(kept) != len(pending):
        write_json(PENDING, kept)


def _url_owner(stories):
    """Article-URL identity -> live story id, from every referenced event.

    The deterministic mint bar (2026-10-03): a keep naming NEW must never
    materialize a story for an article the store already carries — a Mastodon
    repost of an Aug-10 SecurityWeek piece minted a fresh 'Sandworm sabotages
    second Polish energy facility' story (never covered, so the digest brief
    tagged it NEW) while the same URL had lived in the August story since day
    one. Title/CVE matching can miss reworded reposts; URL identity cannot.
    Excluded (dropped) events are referenced by no story, so they never own a
    URL here.
    """
    owner = {}
    for sid, s in stories.items():
        if s.get("merged_into"):
            continue
        for ref in s.get("events", []):
            ev = _read_event(ref.get("event_id", ""))
            nu = norm_url((ev or {}).get("url") or "")
            if nu and nu not in owner:
                owner[nu] = sid
    return owner


# ── same-title / shared-anchor identity (2026-12-05 audit Rec 4) ───────────
# URL identity alone misses two events from one disclosure that link different
# primary sources: rd:t3_1y8n25r (GitHub browser-fuzzing paper) and
# rd:t3_1y8n2vh (Mozilla MFSA / CVE-2026-124952) both had the exact title
# "My Browser Security Research" but minted two same-base slugs
# (my-browser-security-research-11949 and my-browser-security-research).
_URL_IN_TEXT_RE = re.compile(r"https?://[^\s)\]}>\"']+", re.I)
_REPO_ARTEFACT_RE = re.compile(
    r"(?:github\.com|gitlab\.com)/([^/\s]+)/([^/\s#?]+)", re.I)
_ARXIV_ARTEFACT_RE = re.compile(
    r"(?:arxiv\.org/(?:abs|pdf)/|arXiv:)(\d{4}\.\d{4,5})", re.I)
_ADVISORY_ARTEFACT_RE = re.compile(
    r"\b(?:GHSA-[a-z0-9]{4}-[a-z0-9]{4}-[a-z0-9]{4}|"
    r"MFSA\s?\d{4}-\d+|MSRC\s?\d{4}-\d+)\b", re.I)


def _event_anchors(ev):
    """CVEs, normalised URLs and named research artefacts tied to an event."""
    text = " ".join(str(ev.get(k) or "")
                     for k in ("title", "url", "content_md", "content"))
    cves = {c.upper() for c in (ev.get("cves") or [])}
    cves |= {c.upper() for c in CVE_RE.findall(text)}
    urls = set()
    for raw in [ev.get("url") or ""] + _URL_IN_TEXT_RE.findall(text):
        nu = norm_url(raw.rstrip(".,;:)]}'\""))
        if nu:
            urls.add(nu)
    artefacts = set()
    for m in _REPO_ARTEFACT_RE.finditer(text):
        artefacts.add(f"repo:{m.group(1).lower()}/{m.group(2).lower()}")
    for m in _ARXIV_ARTEFACT_RE.finditer(text):
        artefacts.add(f"arxiv:{m.group(1)}")
    for m in _ADVISORY_ARTEFACT_RE.finditer(text):
        artefacts.add(f"adv:{m.group(0).upper().replace(' ', '')}")
    return cves, urls, artefacts


def _anchor_owner(stories, ev, title):
    """Live story to reuse for a NEW keep with an exact title + shared anchor.

    Requires BOTH an exact title match with a live story AND at least one
    shared anchor with that story's events: a CVE, any URL (including a paper
    URL in the body), or a named research artefact (repo, advisory id, arXiv
    id). Unrelated same-title incidents (different CVEs / actors) share no
    anchor and still split into separate stories.
    """
    want = re.sub(r"\s+", " ", title or "").strip().lower()
    if not want:
        return None
    cves, urls, artefacts = _event_anchors(ev)
    for sid, s in stories.items():
        if s.get("merged_into"):
            continue
        if re.sub(r"\s+", " ", s.get("title") or "").strip().lower() != want:
            continue
        for ref in s.get("events", []):
            p = _read_event(ref.get("event_id", ""))
            if not p:
                continue
            pc, pu, pa = _event_anchors(p)
            if (cves & pc) or (urls & pu) or (artefacts & pa):
                return sid
    return None


def apply(decisions_path):
    if not os.path.exists(decisions_path):
        print(f"no decisions file: {decisions_path}")
        sys.exit(1)
    dec = json.load(open(decisions_path))
    state = _load_state()
    processed = set(state["processed"])
    stories = _load_stories()
    decisions, merges, ignored = _normalize_decisions(dec)
    moved = drops = denied = 0
    frozen_touched = set()   # frozen story ids that received an event this run
    # LLM-invented story ids (not in candidates): requested id -> minted slug.
    # Every keep naming the same unknown id must land in the SAME minted story
    # instead of fragmenting one per event (2026-09-16: four keeps into a
    # hallucinated `oracle-september-2026-cpu-patches-672-cves` minted four
    # fragments and the CPU story missed the digest).
    aliased = {}
    url_owner = _url_owner(stories)

    for d in decisions:
        eid = d["event_id"]
        ev = _read_event(eid)
        processed.add(eid)
        if not ev:
            continue
        if d["action"] == "drop":
            ev["excluded"] = True
            ev["exclude_reason"] = d.get("reason", "")
            _write_event(ev)
            # remove from any story that references it (shouldn't happen for new
            # events, but be safe)
            _strip_event_refs(stories, eid, None)
            drops += 1
            continue
        if d["action"] != "keep":
            continue
        ev["excluded"] = False
        # exploitation assessment (optional): per-CVE map, CVE_RE-gated,
        # statuses whitelisted, source stamped so the backfill never overrides
        ex = d.get("exploitation") or {}
        assessed = {}
        for c, f in ex.items():
            if not re.fullmatch(r"CVE-\d{4}-\d{4,7}", c):
                continue
            if f.get("status") not in ("exploited", "suspected"):
                continue
            assessed[c] = {"status": f["status"],
                           "evidence": str(f.get("evidence", ""))[:400],
                           "source": "triage"}
        if assessed:
            ev["exploitation"] = assessed
        elif "exploitation" in ev:
            del ev["exploitation"]
        # provenance stamp: only VERIFIED primary-source attributions count.
        # A verified stamp exempts a low-trust event from the mint/freshness
        # bans (it inherits the primary source's credibility) and credits
        # the primary's domain to the story's sources at attach time.
        # The decision's `verified` flag is CONSUMED here, not stored: the
        # stamp carries `verified_at`, and every consumer tests it through
        # store.provenance_verified(). Never re-add a `verified` key here —
        # testing for it is what made verified stories unrenderable.
        prov = d.get("provenance") or {}
        if ev.get("low_trust") and prov.get("verified") and prov.get("url"):
            ev["provenance"] = {
                "url": str(prov["url"])[:500],
                "source": str(prov.get("source") or _domain(str(prov["url"]))),
                "evidence": str(prov.get("evidence") or "")[:400],
                "verified_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        elif "provenance" in ev:
            del ev["provenance"]
        target = d.get("story")
        # If the mechanical merge already minted a story whose ONLY event is
        # this one, reuse it instead of creating a -2 twin (retake it, with an
        # optional cleaner title from the decision).
        sole = _sole_holder(stories, eid)
        if (not target or target == "NEW") and sole:
            target = sole
            if d.get("story_title"):
                stories[sole]["title"] = re.sub(r"\s+", " ", d["story_title"]).strip()
        # A keep naming a merged-away slug resolves to the live canonical
        # (same rule the merge path below already applies). Without this the
        # event was absorbed INTO the redirect shell, where nothing renders it
        # and audit.py's in-shell invariant fires (2026-11-03).
        if target and target != "NEW" and target in stories \
                and stories[target].get("merged_into"):
            live = _live_target(stories, target)
            print(f"  REDIRECT: keep {eid} named shell {target} -> "
                  f"{live or 'no live target (mint path)'}")
            target = live
        if not target or target == "NEW":
            share_url = link_share_url(ev)
            if share_url:
                # A bare link-share stub has no reporting of its own: attach
                # it to the story that already carries the linked article,
                # or refuse it when no source story exists. Never mint.
                owner = _link_share_owner(stories, ev, url_owner)
                if owner:
                    print(f"  LINK-SHARE-ATTACH: {eid} is a link-share stub -> "
                          f"{owner} ({share_url})")
                    _absorb(stories[owner], ev, "update")
                    ev["kind"] = "update"
                    moved += 1
                    target = owner
                else:
                    print(f"  SKIP: keep -> NEW refused for link-share stub "
                          f"{eid}: no source story carries {share_url}")
                    denied += 1
                    _write_event(ev)
                    continue
            elif ev.get("low_trust") and not ev.get("provenance"):
                # Low-trust feeds amplify, never create: a keep cannot
                # materialize a new story from one. 2026-09-27: a threadlinqs
                # repost of 5-day-old KEV adds minted a single-source story
                # the daily digest then headlined as "added to KEV today".
                # Attaching to an EXISTING story stays allowed below.
                print(f"  SKIP: keep -> NEW denied for low-trust event {eid}")
                denied += 1
                _write_event(ev)
                continue
            # A link-share stub was already attached (or refused) above:
            # it must NOT fall through into URL-attach/_new_story. The
            # stub's own URL is the aggregator post, not the linked article,
            # so that fall-through minted a twin and wrested the event out
            # of the source story that was just amplified.
            if not share_url:
                owner = url_owner.get(norm_url(ev.get("url") or ""))
                if owner:
                    # Repost of an article the store already carries: attach,
                    # never mint (URL identity beats a reworded title that
                    # out-voted the mechanical matcher). 2026-10-03 Sandworm
                    # incident class — see _url_owner.
                    print(f"  URL-ATTACH: keep -> NEW redirected to {owner} "
                          f"({eid} links an already-carried article URL)")
                    _absorb(stories[owner], ev, "update")
                    ev["kind"] = "update"
                    moved += 1
                    target = owner
                else:
                    title = d.get("story_title") or ev.get("title", "")
                    owner = _anchor_owner(stories, ev, title)
                    if owner:
                        # Same title + same disclosure anchor, different URL:
                        # reuse the live carrier instead of minting a second
                        # base slug (2026-12-05 audit Rec 4).
                        print(f"  ANCHOR-ATTACH: keep -> NEW redirected to {owner} "
                              f"({eid} shares title and disclosure anchor)")
                        _absorb(stories[owner], ev, "update")
                        ev["kind"] = "update"
                        moved += 1
                        target = owner
                    else:
                        target = _new_story(stories, title, ev, eid)
                        if not target:
                            print(f"  SKIP: keep -> NEW refused: unusable mint slug for "
                                  f"{eid} ({title[:80]!r})")
                            denied += 1
                            _write_event(ev)
                            continue
                        ev["kind"] = "original"
                        moved += 1
        elif target not in stories:
            if target in aliased:
                target = aliased[target]
                changed = _absorb(stories[target], ev, "update")
                if changed:
                    ev["kind"] = "update"
                    moved += 1
            else:
                share_url = link_share_url(ev)
                if share_url:
                    owner = _link_share_owner(stories, ev, url_owner)
                    if owner:
                        print(f"  LINK-SHARE-ATTACH: {eid} is a link-share stub "
                              f"-> {owner} ({share_url})")
                        _absorb(stories[owner], ev, "update")
                        ev["kind"] = "update"
                        moved += 1
                        aliased[target] = owner
                        _write_event(ev)
                    else:
                        print(f"  SKIP: keep -> unknown story refused for "
                              f"link-share stub {eid}: no source story")
                        denied += 1
                        _write_event(ev)
                        continue
                    continue
                if ev.get("low_trust") and not ev.get("provenance"):
                    # Same mint bar as the NEW path above: a low-trust keep
                    # naming an unknown story may not materialize it.
                    print(f"  SKIP: keep -> unknown story denied for "
                          f"low-trust event {eid}")
                    denied += 1
                    _write_event(ev)
                    continue
                owner = url_owner.get(norm_url(ev.get("url") or ""))
                if owner:
                    # Same URL-identity bar as the NEW path: an unknown story
                    # id plus an already-carried article URL attaches to the
                    # existing carrier instead of minting a twin.
                    print(f"  URL-ATTACH: keep -> unknown story redirected to "
                          f"{owner} ({eid} links an already-carried article URL)")
                    _absorb(stories[owner], ev, "update")
                    ev["kind"] = "update"
                    moved += 1
                    target = owner
                else:
                    title = d.get("story_title") or ev.get("title", "")
                    owner = _anchor_owner(stories, ev, title)
                    if owner:
                        print(f"  ANCHOR-ATTACH: keep -> unknown story "
                              f"redirected to {owner} ({eid} shares title and "
                              f"disclosure anchor)")
                        _absorb(stories[owner], ev, "update")
                        ev["kind"] = "update"
                        moved += 1
                        aliased[target] = owner
                        target = owner
                    else:
                        print(f"  WARN: keep -> unknown story {target} for {eid}; "
                              f"minting once — further keeps naming it consolidate here")
                        real = _new_story(stories, title, ev, eid)
                        if not real:
                            print(f"  SKIP: keep -> unknown story refused: unusable "
                                  f"mint slug for {eid} ({title[:80]!r})")
                            denied += 1
                            _write_event(ev)
                            continue
                        aliased[target] = real
                        target = real
                        ev["kind"] = "original"
                        moved += 1
        else:
            if d.get("story") == target:
                # explicit editorial naming (sole-holder retakes aren't)
                frozen_touched.add(target)
            changed = _absorb(stories[target], ev, "update")
            if changed:
                ev["kind"] = "update"
                moved += 1
            # Always persist: exploitation assessments and the excluded
            # flag must survive even when the event was already placed in
            # the target story (e.g. by the mechanical merge).
        _write_event(ev)
        # Verified provenance credits the PRIMARY source's domain to the
        # story (the aggregator is the messenger, the primary the source).
        pv = ev.get("provenance") or {}
        pd = _domain(pv.get("url") or "")
        pstory = stories.get(target)
        if pd and pstory is not None and pd not in pstory["sources"]:
            pstory["sources"].append(pd)
            pstory["n_sources"] = len(pstory["sources"])
        # An event lives in exactly ONE story: strip stale references the
        # mechanical merge left behind; emptied shells redirect to the story
        # that owns the event now.
        wrest = sorted(
            sid for sid, s in stories.items()
            if sid != target and not s.get("merged_into")
            and any(r.get("event_id") == eid for r in s.get("events", [])))
        if wrest:
            # Write-time double-reference telemetry (2026-10-17 owner
            # decision fa382e852c97): merge.py and desk_queue.py REJECT this
            # shape via event_owner, but a triage keep is an editorial
            # placement — the event is auto-reassigned to the target below
            # and the wrest is logged so recurring wrest patterns (a queue
            # entry fighting the mechanical merge) stay visible in the log.
            print(f"  WARN: keep {eid} -> {target} wrests event from "
                  f"active {wrest} (double-reference guard: auto-reassign)")
        for sid in _strip_event_refs(stories, eid, target):
            stories[sid]["merged_into"] = target
            clear_shell_score(stories[sid])

    # story merges: move all events from -> into, mark from as merged_into
    for m in merges:
        frm, into = m.get("from"), m.get("into")
        if frm not in stories or into not in stories or frm == into:
            print(f"  WARN: bad merge {frm} -> {into}")
            continue
        if stories[frm].get("merged_into"):
            print(f"  skip merge {frm} -> {into}: {frm} already merged into "
                  f"{stories[frm]['merged_into']}")
            continue
        # the target may have been emptied into another story earlier this
        # run (shell with merged_into): follow the redirect chain so events
        # land on a live canonical story, never inside a redirect shell
        seen = {frm}
        while stories[into].get("merged_into"):
            nxt = stories[into]["merged_into"]
            if nxt in seen or nxt not in stories or nxt == into:
                break
            seen.add(into)
            into = nxt
        if into == frm or stories[into].get("merged_into"):
            print(f"  WARN: merge {m.get('from')} has no live target; skipping")
            continue
        for ref in list(stories[frm].get("events", [])):
            ev = _read_event(ref["event_id"])
            if ev:
                _absorb(stories[into], ev, "update")
                ev["kind"] = "update"
                _write_event(ev)
        stories[frm]["merged_into"] = into
        stories[frm]["events"] = []
        stories[frm]["n_sources"] = 0
        clear_shell_score(stories[frm])
        # A CTI record is a separate authored artefact: when both stories own
        # one, absorb the loser's references into the canonical and archive
        # the loser's record, so the incident keeps ONE case page and history
        # is preserved (2026-10-21 audit Rec 2 / owner decision 0c60f8480897).
        absorb_cti_on_merge(stories, frm, into,
                            cti_dir=os.path.join(DATA, "cti"))
        # The analysis file is a separate authored artefact with no absorption
        # path: archive the loser's write-up when the canonical has one, or
        # promote it (and the marker) when the canonical has none, so a merge
        # never strands a live file or silently discards the better prose
        # (2026-11-17 audit Rec 6 / decision 3155cf42001d).
        absorb_analysis_on_merge(stories, frm, into, analysis_dir=ANALYSIS)
        _recompute_derived(stories[into])   # merged events may extend derived fields
        frozen_touched.add(into)            # explicit canonical naming = editorial
        print(f"  merged {frm} -> {into}")

    # Editorial corroboration beats the freeze: a keep/merge decision that
    # explicitly names a frozen story IS human-quality evidence it still
    # matters — thaw it (merge won't have targeted it while frozen, so an
    # event landing here could only have come from this decision).
    unfroze = lifecycle.unfreeze_ids(frozen_touched)
    if unfroze:
        print(f"  unfroze {len(unfroze)} frozen story/ies on explicit editorial "
              f"keep: {', '.join(sorted(unfroze)[:3])}{'...' if len(unfroze) > 3 else ''}")

    # Decided social events leave the pending replay.
    _pending_discard(d.get("event_id") for d in decisions)

    # NOTE: apply must NOT tombstone shells here (removed 2026-09-24).
    # apply runs inside cronman's tia-agent stage, whose
    # _restore_deleted_data guard restores EVERY tracked deletion under
    # engine/data/stories/ and records agent-deleted-tracked-data — so the
    # ~4.5k-shell sweep was undone and re-reported on every hourly run
    # instead of landing. Shell reaping belongs to the post-guard paths:
    # cleanup_ghosts.py (hourly, reference-safe, 90d retention) and
    # repair_shells.py (explicit store-wide sweep, committed by the next
    # publish). lifecycle.tombstone_orphans itself is unchanged.

    # Write-time invariant, before ANY store write: a story carrying
    # merged_into is a redirect shell and holds 0 events (audit.py
    # dedup_invariants `in-shell`). Telemetry above already auto-reassigns a
    # double-referenced keep; this is the backstop for every other path that
    # decides a shell's fate in this run.
    shells_repaired = _enforce_shell_invariants(stories)

    # persist stories
    for s in stories.values():
        write_json(os.path.join(STORIES, s["id"] + ".json"), s)

    # rescore + re-emit needs-analysis
    from store import load_events
    import score as score_mod
    events = load_events()
    from store import load_social_posts
    reddit_posts = load_social_posts()
    queue = []
    for s in stories.values():
        if s.get("merged_into"):
            continue
        try:
            sc = score_mod.hot_score(s, events, reddit_posts)
            s["score"] = sc["score"]
            s["score_breakdown"] = {k: v for k, v in sc.items() if k != "score"}
            score_mod.update_peak(s, sc)
        except Exception as e:
            # A scoring failure for ONE story must not wipe a valid breakdown
            # or write an empty one (that crashes the SSG render and blocks the
            # whole publish). Preserve the existing breakdown/score if present;
            # otherwise fall back to a minimal zero breakdown carrying every
            # template key.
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
            if not marker:
                import time as _t
                marker = datetime.fromtimestamp(os.path.getmtime(ap), tz=timezone.utc).isoformat()
            if newest and newest > marker:
                queue.append(s["id"])
    write_json(NEEDS, {"updated_at": NOW.isoformat(), "stories": queue})

    state["processed"] = sorted(processed)
    _save_state(state)
    print(f"triage applied: {moved} kept/moved, {drops} dropped, {denied} low-trust mints denied, {len(merges)} merges, needs-analysis {len(queue)}")
    if shells_repaired:
        print(f"  WARN: {shells_repaired} redirect shell(s) held events and were "
              f"repaired at write time (shell invariant)")
    if ignored:
        print(f"  WARN: {ignored} decision entries could not be parsed from {decisions_path}")
    if not decisions and not merges:
        # A well-formed but explicitly empty file ("decisions": []) is the
        # documented output for a window with zero new events — schema is
        # provably correct, so warning "schema mismatch?" here is wrong and
        # the phrase propagates into the daily audit's triage_drift check as
        # a false FAIL (2026-09-26). Warn only when no recognized key exists
        # or a recognized key is present but malformed/non-empty-and-unused.
        keys = [k for k in ("decisions", "events", "keep", "drop") if k in dec]
        explicit_empty = bool(keys) and all(
            isinstance(dec.get(k), list) and not dec[k] for k in keys)
        if not explicit_empty:
            print("  WARN: no keep/drop decisions recognized — schema mismatch? "
                  "Expected top-level 'decisions' array with event_id/action/story keys")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("usage: triage.py collect | apply <decisions.json>")
        sys.exit(1)
    if sys.argv[1] == "collect":
        collect()
    elif sys.argv[1] == "apply":
        apply(sys.argv[2])
    else:
        print("usage: triage.py collect | apply <decisions.json>")
        sys.exit(1)
