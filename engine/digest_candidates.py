#!/usr/bin/env python3
"""Tia N. List — daily digest coverage-delta candidates.

Computes, deterministically, what today's daily digest should cover. The digest
is a coverage-delta brief, not a "today's articles" dump:

- YESTERDAY'S COVERAGE — the stories the last digest actually discussed
  (baseline for one-line [UPDATE] deltas).
- EVOLVED — live stories with a genuine development since the last digest,
  ranked by score.
- UNCOVERED — hot stories (score >= ANALYSIS_GATE) not covered in the last
  COVERAGE_WINDOW digests (never covered, or not since), PLUS the top-N
  never-covered stories by score regardless of hot (2026-10-13 owner
  decision): a never-covered story whose development ages can decay below
  the hot gate and silently drop off the slate (the MCP Python SDK OAuth
  story missed the Oct 5-11 digests with a 9-day-stale development at ~3.0).

WHAT COUNTS AS A DEVELOPMENT (the "is this actually new?" check):

A story evolves only when something *happened* since the last digest boundary:
a new event that is a genuine development, or a CISA/EU KEV add. Two freshness
traps are handled deterministically:

1. RECAP ARTICLES: outlets re-report older developments for days. An event is
   a recap — not a development — when the story is KEV-anchored, the event
   explicitly mentions the KEV catalog, and it was published >= RECAP_DAYS
   after the CVE's `dateAdded`. Its development date collapses to the KEV add
   date, so a recap can never re-evolve a story or extend its freshness.
2. LOW-TRUST EVENTS (2026-09-27 threadlinqs incident): events tagged
   `low_trust` (AI-drafted aggregator reposts — late, overstated) never set
   the development clock by themselves. They stay in ev_dates (visible), but
   only a non-low-trust event can make a story evolve or look fresh today.
   The one exception is a triage-verified provenance stamp (the stamp itself,
   see store.provenance_verified — NOT a `verified` key the stamp never
   carries, which is how this rule silently inverted on 2026-12-04).
3. SOCIAL ECHOES / COLD-STORY REVIVALS (2026-09-27 Cisco SD-WAN incident):
   a social event (masto:/x:/bsky:) published more than
   TIA_SOCIAL_REVIVE_GAP_DAYS (default 3) after the story's newest
   non-social event is an echo of old coverage — a re-share or repost, not
   news. It stays visible in ev_dates but cannot extend the development
   clock (merge already refuses to attach such events; this also covers
   echoes attached before that guard existed).
4. ANALYSIS MARKERS: `analysis.updated_at` churns whenever the hourly engine
   touches a story (including recap-driven rewrites), so it is NOT a
   development signal. It stays visible as substance, but does not evolve a
   story.

Per story the brief emits `dev=` (newest genuine development date) and a
CATCH-UP flag: hot stories whose newest development is >= CATCHUP_DAYS old
have nothing new for today and must not be headlined as if they do (e.g. a
"winsock added to the KEV" headline three days after CISA listed it).

BENCH / WILDCARD STATUS (2026-11-30 owner decision 9ae5d6e1c5e2): the PROMOTE
POOL is the primary below-gate selection mechanism. The wildcard BENCH is kept
dormant with its two entries (apache-tomcat-cve-2026-133325,
switzerland-confirms-ai-assisted-...), and a wildcard drought is EXPECTED
rather than a defect — the ledger's 20 wildcards in September, 8 in October
and 1 in November reflect that shift, not a broken mechanism. Keep the bench
dormant: do not widen the builder, do not refresh stale `last_covered` values
to make it look active, and never fabricate entries. Scoring and digest
ranking are unchanged.

Coverage history is read from data/digests/*.json `stories` arrays (new-format
digests starting 2026-08-12) UNION `stories/<slug>/` links in the .md
sidecars (backlog-era digests predate the stories array). Merged-away shells
resolve to their canonical story so a digest never links a redirect.

Output: the brief on stdout (what the digest agent reads), machine-readable
JSON at data/digest-candidates.json (gitignored).

NOT-COVERABLE (2026-11-30 audit Issue 3 + Rec 3, owner decision
d3a40fb6c5d1 option 'mark-not'): every row whose analysis the gate has not
shipped carries `not_coverable: true`. Those rows stay on the slate and in the
JSON (visibility for the audit and the owner), but they are excluded from the
OVERRIDE BUDGET printed in the brief — the analysis gate already made that
judgement, so the digest agent must not spend an override slot dismissing
them again.

Usage: python3 digest_candidates.py [--date YYYY-MM-DD] [--kev-data DIR]
"""
import argparse
import glob
import json
import os
import re
from datetime import datetime, time, timezone

ENGINE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ENGINE, "data")
STORIES_DIR = os.path.join(DATA, "stories")
EVENTS_DIR = os.path.join(DATA, "events")
DIGESTS_DIR = os.path.join(DATA, "digests")
KEV_DATA_DIR = os.path.normpath(os.path.join(ENGINE, "..", "kevrichment", "data"))
OUT_JSON = os.path.join(DATA, "digest-candidates.json")

from score import is_rereport, NOVELTY_TTP_RE  # noqa: E402  (feed re-report dev-clock rule + existing vector vocabulary)
from store import provenance_verified  # noqa: E402  (verified stamp predicate)
# The entity gate reuses prose_lint's specificity TOKENIZERS, not a second
# rule engine: its CVE matcher, designation matcher and domain filter.
from prose_lint import ATTACK_RE, CVE_RE, DOMAIN_RE, _designations  # noqa: E402

# Promote-pool entity gate (2026-11-20 audit Rec 3, decision 98c133f7c89e).
# STAGED like prose_lint's specificity gate: stage=warn (the default) logs
# what would be rejected and keeps every candidate; flip to hard only after
# a week of warn logs matches the digest's hand rejects.
PROMOTE_ENTITY_STAGE_ENV = "TIA_PROMOTE_ENTITY_STAGE"
# A named victim/organisation is an acronym-bounded proper name with an
# organisation suffix ("SBC Medical Group"), not a generic description
# ("an African stock exchange"). Deliberately narrow in warn stage.
PROMOTE_ORG_RE = re.compile(
    r"\b(?:[A-Z]{2,6}(?:\s+[A-Z][A-Za-z0-9&.'-]*){0,3})\s+"
    r"(?:Group|Holdings|Incorporated|Inc\.?|Corp(?:oration)?|Company|"
    r"Companies|Bank|University|Agency|Clinic|Clinics|Hospital|Institute|"
    r"Laboratories|Systems)\b")
PROMOTE_ENTITY_HINT = ("no new CVE, named victim/organisation, actor/malware "
                       "or explicit attack vector in the newest event text")

ANALYSIS_GATE = 3.3  # merge.py's analysis-queue threshold on the 0-10 scale (was 2.0); the digest's coverage bar
COVERAGE_WINDOW = 3  # a story covered within the last N digests counts as covered
RECAP_DAYS = 2       # an event about a KEV add published >= N days after the add is a recap, not a development
CATCHUP_DAYS = 2     # newest genuine development >= N days before the digest date -> CATCH-UP (nothing new)
BENCH_MAX = 12         # wildcard discovery slate cap
# BENCH: DORMANT BY OWNER DECISION (2026-11-30, decision 9ae5d6e1c5e2).
# The promote pool is now the PRIMARY below-gate selection mechanism; the
# bench is kept, dormant, with its two entries, and a wildcard drought is
# EXPECTED rather than a defect. Do not refresh stale `last_covered` values
# to make it look active and never fabricate entries to repopulate it — if it
# stays empty, it stays empty. Scoring and digest ranking are untouched. See
# build_bench's docstring.
BENCH_SCORE_FLOOR = 1.0  # below this a non-slate story is noise, not a near-miss
NEAR_GATE = 0.7         # fraction of ANALYSIS_GATE that counts as a near-miss on the bench
UNCOVERED_NEVER_MAX = 10  # top-N never-covered stories (by score) on the uncovered slate regardless of hot
PROMOTE_POOL_MAX = 8    # affirmative under-ranked candidates shown each run

STORY_LINK_RE = re.compile(r"stories/([a-z0-9][a-z0-9-]*)/?")
CVE_RE = re.compile(r"^CVE-\d{4}-\d{4,7}$")
KEV_RE = re.compile(r"\bKEV\b|Known Exploited Vulnerabilit", re.IGNORECASE)


def parse_utc(iso):
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(timezone.utc)


def load_stories(stories_dir=STORIES_DIR):
    out = {}
    # cold-tier freeze: frozen stories are invisible to the digest slate.
    # Without this, an EVOLVED/bench candidate could be a frozen story, the
    # digest agent would link it, and lint_backlinks would abort the publish
    # (fail-closed outage). The path back onto the slate is the same one
    # that froze the story in the first place: a strong event (URL/CVE) —
    # merge unfreezes it and the next slate includes it naturally.
    import lifecycle
    frozen = lifecycle.frozen_ids()
    for f in glob.glob(os.path.join(stories_dir, "*.json")):
        s = json.load(open(f))
        if s["id"] in frozen:
            continue
        out[s["id"]] = s
    return out


def load_events(events_dir=EVENTS_DIR):
    """Event meta keyed by event_id (file basename == the id, e.g. mf:160047)."""
    out = {}
    for f in glob.glob(os.path.join(events_dir, "*.json")):
        eid = os.path.splitext(os.path.basename(f))[0]
        out[eid] = json.load(open(f))
    return out


def digest_dates(digests_dir=DIGESTS_DIR):
    return sorted(os.path.splitext(os.path.basename(f))[0]
                  for f in glob.glob(os.path.join(digests_dir, "*.json")))


def kev_date_map(kev_data_dir):
    """cve_id -> kev_date_added (date) for CVEs on CISA KEV or EU KEV, from
    the kevrichment index (the same source kev.py renders). For EU-only entries
    this is the EUVD add date. Missing dir/index -> {}."""
    out = {}
    path = os.path.join(kev_data_dir, "index.json")
    if not os.path.exists(path):
        return out
    try:
        idx = json.load(open(path))
    except (OSError, ValueError):
        return out
    for e in idx.get("cves", []):
        cid = e.get("cve_id")
        added = e.get("kev_date_added")
        if (isinstance(cid, str) and CVE_RE.match(cid)
                and isinstance(added, str) and added):
            try:
                out[cid] = datetime.fromisoformat(added).date()
            except ValueError:
                pass
    return out


def load_coverage(stories, canonical, digests_dir=DIGESTS_DIR):
    """slug -> last digest date that covered it (json stories array ∪ .md links).

    Every covered slug resolves through `canonical` so a digest that linked a
    pre-merge shell still credits the live story it merged into (coverage
    tracking survives triage merges)."""
    dates = digest_dates(digests_dir)
    covered = {}  # slug -> date
    for d in dates:
        jpath = os.path.join(digests_dir, d + ".json")
        mpath = os.path.join(digests_dir, d + ".md")
        slugs = set()
        try:
            slugs.update(json.load(open(jpath)).get("stories", []))
        except Exception:
            pass
        if os.path.exists(mpath):
            slugs.update(STORY_LINK_RE.findall(open(mpath).read()))
        for slug in slugs:
            covered[canonical(slug)] = d
    return covered


def _is_kev_recap(event, kev_added):
    """True when the event is an outlet re-report of an older KEV add: the story
    is KEV-anchored, the event text mentions the KEV catalog, and it was
    published >= RECAP_DAYS after the add. Recaps are not developments."""
    if kev_added is None:
        return False
    try:
        pub = parse_utc(event["published_at"]).date()
    except (KeyError, ValueError):
        return False
    if (pub - kev_added).days < RECAP_DAYS:
        return False
    text = (event.get("title") or "") + " " + (event.get("content_md") or "")
    return bool(KEV_RE.search(text))


def build_rows(stories, events, kev_map, coverage, canonical, since, recent_cutoff, today, last_digest):
    """Per-story rows with the freshness check. `today` = digest date (str)."""
    today_d = parse_utc(today + "T00:00:00Z").date()
    rows = []
    for slug, s in stories.items():
        if s.get("merged_into"):
            continue  # redirect shells are never digest candidates
        cves = [c for c in s.get("cves", []) if isinstance(c, str)]
        kev_added = max((kev_map[c] for c in cves if c in kev_map), default=None)
        kev_dt = (datetime.combine(kev_added, time.min, tzinfo=timezone.utc)
                  if kev_added is not None else None)

        ev_dates = []   # raw article publish dates (display)
        dev_dates = []  # genuine development dates (recaps collapsed to the KEV add)
        newest_feed_dev = None   # newest non-social event (echo-rule
        # baseline). `rd:` Reddit link-post stubs count as SOCIAL here
        # (2026-10-18 owner decision 64afd59af45e, audit Issue 1): a stub dated
        # today would otherwise lift the baseline and let a stale social echo
        # clear the revive gap, re-developing a cold story.
        # feed re-reports (2026-10-03): outlet echoes of already-carried
        # coverage (no new CVEs, reworded same headline) count for n_events
        # display but never set the development clock — the same rule
        # score.py applies to velocity/recency, so an echo-bumped story is
        # neither hot nor "evolved" and stops landing on the slate as
        # EVOLVED-only-to-be-demoted (the 8-slugs-overridden-3-times class).
        chrono = sorted(
            (e for e in (events.get(r["event_id"]) for r in s.get("events", []))
             if e and e.get("published_at")),
            key=lambda e: e["published_at"])
        rereports, prior = set(), []
        for e in chrono:
            # subject_echo=False (2026-11-18 review of decision 18586e7f4b21):
            # the covered-advisory subject leg belongs to the SCORE gate, which
            # is what the decision measured and what disagrees with the digest
            # editor. Wiring it in here as well would reclassify ~1.2k feed
            # events on ~235 stories into echoes and so move this brief's
            # EVOLVED/dev-clock semantics — a separate digest-side policy
            # change. Same precedent as `story_title` above: off unless a
            # caller opts in.
            if is_rereport(e, prior, subject_echo=False):
                rereports.add(e["id"])
            prior.append(e)
        for ref in s.get("events", []):
            e = events.get(ref["event_id"])
            if not e or not e.get("published_at"):
                continue
            if not str(e.get("id", "")).startswith(
                    ("masto:", "x:", "bsky:", "rd:")):
                try:
                    d = parse_utc(e["published_at"])
                except ValueError:
                    d = None
                if d and (newest_feed_dev is None or d > newest_feed_dev):
                    newest_feed_dev = d
        for ref in s.get("events", []):
            e = events.get(ref["event_id"])
            if not e or not e.get("published_at"):
                continue
            try:
                pub = parse_utc(e["published_at"])
            except ValueError:
                continue
            ev_dates.append(pub)
            is_social = str(e.get("id", "")).startswith(("masto:", "x:", "bsky:"))
            if e.get("id") in rereports:
                # re-report echo: display-only (2026-10-03 score.py parity)
                continue
            if e.get("low_trust") and not provenance_verified(e):
                # amplify-never-establish: a low-trust repost cannot make the
                # story look fresh today (2026-09-27 threadlinqs incident:
                # a 5-day-late KEV repost read as stale_days=0). VERIFIED
                # provenance (triage confirmed the primary source) counts.
                continue
            if is_social and newest_feed_dev is not None \
                    and (pub - newest_feed_dev).days > int(os.environ.get(
                        "TIA_SOCIAL_REVIVE_GAP_DAYS", "3")):
                # social echo of old coverage cannot extend freshness either
                # (2026-09-27 Cisco SD-WAN: one tweet revived a 130-day-cold
                # story onto the slate as fresh)
                continue
            if _is_kev_recap(e, kev_added):
                dev_dates.append(kev_dt)
            else:
                dev_dates.append(pub)
        if kev_dt is not None:
            dev_dates.append(kev_dt)  # the KEV add itself is a development

        new_events = sum(1 for dt in dev_dates if dt > since)
        an = s.get("analysis") or {}
        an_at = parse_utc(an["updated_at"]) if an.get("updated_at") else None
        evolved = new_events > 0  # developments only; article dates + analysis churn don't evolve

        newest_dev = max(dev_dates) if dev_dates else None
        stale_days = (today_d - newest_dev.date()).days if newest_dev is not None else None
        catchup = stale_days is not None and stale_days >= CATCHUP_DAYS

        last_covered = coverage.get(slug)
        covered_recently = last_covered is not None and last_covered >= recent_cutoff
        if last_covered is None:
            # A never-covered slug is only NEW when its content is actually
            # fresh: a brand-new slug minted from an old article (a repost of
            # weeks-old coverage) is CATCH-UP, never headline material.
            # 2026-10-03 Sandworm incident: an Aug-10 article reposted on
            # Mastodon minted a new slug; tag NEW sent it to the digest as
            # [NEW] and the agent promoted it over the CATCH-UP flag.
            tag = "CATCH-UP" if catchup else "NEW"
        elif last_covered == last_digest:
            tag = "UPDATE"
        elif covered_recently:
            tag = "REVISIT"
        else:
            tag = "REVISIT"
        rows.append({
            "slug": slug,
            "title": s.get("title", ""),
            "score": s.get("score", 0.0),
            "hot": s.get("score", 0.0) >= ANALYSIS_GATE,
            "n_events": len(ev_dates),
            "new_events_since": new_events,
            "newest_event_at": max(ev_dates).strftime("%Y-%m-%d") if ev_dates else None,
            "newest_development_at": newest_dev.strftime("%Y-%m-%d") if newest_dev else None,
            "stale_days": stale_days,
            "catchup": catchup,
            "kev_added": kev_added.isoformat() if kev_added else None,
            "has_analysis": an_at is not None,
            # MARK-NOT-COVERABLE (2026-11-30 audit Issue 3 + Rec 3, owner
            # decision d3a40fb6c5d1 option 'mark-not'): the analysis gate has
            # already decided this story cannot ship with a Desk analysis, so
            # the digest agent must not spend an override slot dismissing it.
            # The row stays on the slate (visibility) but is excluded from the
            # override budget.
            "not_coverable": an_at is None,
            "analysis_at": an_at.strftime("%Y-%m-%d") if an_at else None,
            "last_covered": last_covered,
            "covered_recently": covered_recently,
            "tag": tag,
            "evolved": evolved,
            "n_sources": s.get("n_sources", 0),
            "cves": cves,
        })
    return rows


def select_uncovered(by_score):
    """The uncovered slate: hot-but-not-recently-covered ∪ top-N never-covered.

    The hot gate alone drops stories whose development aged and whose score
    decayed below ANALYSIS_GATE even though they were NEVER covered — the
    MCP Python SDK OAuth story missed the Oct 5-11 digests exactly this way
    (2026-10-13 owner decision 38f1c57703dd, option a): development 9 days
    stale, score decayed to ~3.0, never covered, invisible to both the hot
    rule and yesterday's-coverage. Include the top-UNCOVERED_NEVER_MAX
    never-covered stories by score regardless of hot (by_score must be
    score-desc); eventless ghosts are excluded so a pile of emptied shells
    can't fill the cap. Pure: rows in, rows out (already score-desc)."""
    never = [r for r in by_score
             if r["last_covered"] is None and r["n_events"]][:UNCOVERED_NEVER_MAX]
    never_slugs = {r["slug"] for r in never}
    return [r for r in by_score
            if (r["hot"] and not r["covered_recently"])
            or r["slug"] in never_slugs]


def override_budget(rows, slate):
    """The digest agent's override budget: one verdict slot per COVERABLE
    slate entry (2026-11-30 audit Issue 3 + Rec 3, owner decision
    d3a40fb6c5d1 option 'mark-not').

    30 of the 51 evolved stories in one slate carried has_analysis: false — a
    judgement the analysis gate had ALREADY made — and each one cost the
    digest agent an override slot to dismiss it (91 of the 113 all-time 'no
    analysis' demotes fell in November alone). The rows stay on the slate and
    in the JSON (`not_coverable: true`) so the audit can still see them, but
    they do not count against the budget the agent is given. Pure: rows in,
    counts out."""
    slate_rows = [r for r in rows if r["slug"] in slate]
    not_coverable = [r for r in slate_rows if r.get("not_coverable")]
    return {
        "slate": len(slate_rows),
        "coverable": len(slate_rows) - len(not_coverable),
        "not_coverable": len(not_coverable),
        "not_coverable_slugs": sorted(r["slug"] for r in not_coverable),
    }


def duplicate_slate_pairs(rows, stories, slate, now=None, *, limit=10,
                          events=None):
    """Pair check the digest agent must apply BEFORE writing both entries.

    2026-11-16 audit Issue 4 / Rec 7 (owner decision 16a609e24bf1): the
    REF3364 triple and the ArcticRAT / FortiGuard duplicates were published
    two or three times over before the daily audit merged them. The audit's
    entity probe already finds these pairs; this runs the SAME probe on the
    day's slate and prints the results in the brief, so the agent can pick one
    story and log a demote for the other. Campaign aliases count as one
    identity, and audit-dismissed pairs stay dismissed (sweep_exclusions).
    Never merges anything itself — that is the hourly's confirmed-merge path.
    """
    import merge
    now = now or datetime.now(timezone.utc)
    stamp = now.isoformat().replace("+00:00", "Z")
    pool = {}
    for r in rows:
        slug = r["slug"]
        if slug not in slate:
            continue
        s = stories.get(slug)
        if not s or s.get("merged_into") or not s.get("events"):
            continue
        proxy = dict(s)
        if not proxy.get("last_seen"):
            proxy["last_seen"] = (r.get("newest_development_at")
                                   or r.get("analysis_at") or stamp)
        pool[slug] = proxy
    return merge.entity_dup_suspects(
        pool, now, exclusions=merge.load_sweep_exclusions(), max_out=limit,
        events=events)


def load_demote_streaks(digests_dir=DIGESTS_DIR):
    """slug -> consecutive-demote streak, anchored on the newest digest.

    The digest agent demoted the same eight slugs 4-6 times each over 18 days
    (2026-10-31 audit Issue 1) — an adjudicated stale story should stop
    consuming a bench slot (and a fresh demote) every day. This is the same
    streak `audit_checks.stale_demoted_stories` reports, computed here so the
    candidate brief can act on it without importing the audit module.

    Only an UNBROKEN run counts: one digest that does not demote the slug
    resets it to zero. A story whose newest event is a genuine development
    lands on the EVOLVED slate regardless of this streak. Malformed/absent
    digest json is fail-open (streak 0) — a brief must never die on history.
    """
    active = None
    out = {}
    for d in reversed(digest_dates(digests_dir)):
        try:
            with open(os.path.join(digests_dir, d + ".json")) as f:
                overrides = json.load(f).get("overrides") or []
        except (OSError, ValueError):
            break
        demoted = {o.get("slug") for o in overrides
                   if isinstance(o, dict) and o.get("action") == "demote"
                   and o.get("slug")}
        if active is None:
            active = set(demoted)
            out = {s: 1 for s in active}
        else:
            active = active & demoted
            for s in active:
                out[s] = out.get(s, 0) + 1
        if not active:
            break
    return out


def build_bench(rows, slate, stories, events, demote_streaks=None):
    """Wildcard discovery bench: live stories OUTSIDE the deterministic slate
    (not evolved, not hot-uncovered, not in yesterday's coverage) that carry
    at least one weirdness flag. Slate scores are advisory priors; the bench
    is where the digest agent looks for stories the proxy score under-ranks:
    multi-outlet bursts, CVE clusters, regional (translated) scoops, near-gate
    scores. Stories with an active repeat-demote streak are excluded — they
    were already adjudicated as stale and must not re-consume the slot (the
    audit's 8-slugs-4-to-6-demotes class). Ranked by flag count then score,
    capped at BENCH_MAX.

    DORMANT BY OWNER DECISION (2026-11-30, decision 9ae5d6e1c5e2): the
    PROMOTE POOL (build_promote_pool) is now the primary below-gate selection
    mechanism, and the bench is deliberately kept dormant with its two
    entries. The wildcard channel ran 20 times in September, 8 in October and
    once in November; that drought is EXPECTED, not a defect, and future
    audits should not re-report it as a trend. If the bench keeps being
    refreshed with stale `last_covered` values, stop refreshing it rather
    than fabricating entries. Scoring and digest ranking are unchanged."""
    streaks = demote_streaks or {}
    out = []
    for r in rows:
        if r["slug"] in slate or r["score"] < BENCH_SCORE_FLOOR or not r["n_events"]:
            continue  # slate members, sub-floor noise, and emptied ghosts never bench
        if streaks.get(r["slug"], 0) >= 2:
            continue  # repeat-demoted stale story — already adjudicated
        flags = []
        if r["n_sources"] >= 5:
            flags.append("burst")
        if len(r["cves"]) >= 3:
            flags.append("cve-rich")
        if r["score"] >= ANALYSIS_GATE * NEAR_GATE and not r["hot"]:
            flags.append("near-gate")
        s = stories.get(r["slug"], {})
        if any(events.get(ref.get("event_id"), {}).get("translated_from")
               for ref in s.get("events", [])):
            flags.append("regional")
        if flags:
            out.append({"slug": r["slug"], "title": r["title"], "score": r["score"],
                        "n_sources": r["n_sources"], "flags": flags,
                        "last_covered": r["last_covered"]})
    out.sort(key=lambda b: (-len(b["flags"]), -b["score"]))
    return out[:BENCH_MAX]


def promote_entity_stage():
    """Current rollout stage, read at CALL time so a run can flip it without
    reimporting the module (same pattern as prose_lint.SPECIFICITY_STAGE)."""
    return (os.environ.get(PROMOTE_ENTITY_STAGE_ENV) or "warn").strip().lower()


def _promote_event_text(event):
    """The candidate's OWN event text — lede-bounded like the score's CVE
    identity check, so a roundup footer cannot manufacture an entity."""
    return ((event.get("title") or "") + " "
            + (event.get("content_md") or "")[:600])


def _promote_source_tokens(event):
    """A citation host is not a named entity (the GBHackers/ASEC bylines in
    the 11-20 promote pool otherwise clear the gate on their own source)."""
    out = set()
    for raw in (event.get("source") or "", event.get("url") or ""):
        host = raw.strip().lower()
        if "//" in host:
            host = host.split("//", 1)[1]
        host = host.split("/", 1)[0].split(":", 1)[0]
        if host.startswith("www."):
            host = host[4:]
        if host:
            out.add(host.split(".", 1)[0])
    return out


def promote_entity_hits(newest, prior_events):
    """[] when the newest event adds a grounded entity the digest can act on.

    2026-11-20 audit Rec 3 / decision 98c133f7c89e: the promote pool handed
    the digest eight items it rejected for naming no victim, CVE, actor or
    vector. Entity means something NEW in the candidate's own event text —
    an acronym + organisation name, a CVE id, a prose_lint designation
    (named actor/malware) or an existing ATT&CK/TTP vector token. Tokens
    already carried by earlier events do not count: that is a restatement,
    the exact class the digest was rejecting by hand.
    """
    text = _promote_event_text(newest)
    prior = " ".join(_promote_event_text(e) for e in prior_events)
    blocked = _promote_source_tokens(newest)
    for e in prior_events:
        blocked |= _promote_source_tokens(e)

    def designations(value):
        return {d.lower() for d in _designations(value)
                if "." not in d and d.lower() not in blocked}

    def orgs(value):
        return {m.group(0).lower() for m in PROMOTE_ORG_RE.finditer(value)}

    def vectors(value):
        return ({m.group(0).lower() for m in ATTACK_RE.finditer(value)}
                | {m.group(0).lower() for m in NOVELTY_TTP_RE.finditer(value)})

    grounded = (
        set(CVE_RE.findall(text)) - set(CVE_RE.findall(prior))
        or designations(text) - designations(prior)
        or orgs(text) - orgs(prior)
        or vectors(text) - vectors(prior))
    return [] if grounded else [PROMOTE_ENTITY_HINT]


def build_promote_pool(rows, slate, demote_streaks=None, stories=None,
                       events=None, stage=None, log=print):
    """Affirmative promote pool: the under-ranked half of the slate.

    2026-10-31 audit Issue 1: 18 consecutive digests had zero promotes or
    wildcards while the same slugs were demoted 4-6 times each. The brief
    only ranked high scores, so agents read every sub-gate story as demote
    material. This pool names the opposite class explicitly: slate stories
    BELOW the hot gate that DO carry a genuine new development this run and
    have no recent demote streak. If one matters, the agent should include it
    and log a promote override; if it does not, the demote is at least made
    against an affirmative candidate rather than an invisible one.

    The entity gate (2026-11-20 Rec 3) uses the newest event's OWN text. In
    stage="warn" (default) an entity-free candidate stays in the pool and is
    reported, so a week of briefs can be compared with the digest's hand
    rejects before stage="hard" starts dropping them. stories/events absent
    means no evidence available: fail open, never gate on nothing.
    """
    streaks = demote_streaks or {}
    st = stage or promote_entity_stage()
    eligible = []
    for r in rows:
        if not (r["slug"] in slate
                and r["score"] < ANALYSIS_GATE
                and r["new_events_since"] > 0
                and r["n_events"]
                and streaks.get(r["slug"], 0) < 2):
            continue
        if stories is not None and events is not None:
            s = stories.get(r["slug"]) or {}
            refs = sorted(
                (ref.get("event_id") for ref in s.get("events", [])
                 if ref.get("event_id") in events),
                key=lambda eid: events[eid].get("published_at") or "")
            if refs:
                hits = promote_entity_hits(
                    events[refs[-1]], [events[eid] for eid in refs[:-1]])
                if hits:
                    if st == "hard":
                        continue
                    log(f"WARN promote-pool entity (kept, stage={st}): "
                        f"{r['slug']}: {'; '.join(hits)}")
        eligible.append(r)
    eligible.sort(key=lambda r: (-r["new_events_since"], -r["score"]))
    return eligible[:PROMOTE_POOL_MAX]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=None, help="digest date (default: today UTC)")
    ap.add_argument("--kev-data", default=KEV_DATA_DIR, help="kevrichment data dir (index.json)")
    args = ap.parse_args()
    today = args.date or datetime.now(timezone.utc).strftime("%Y-%m-%d")

    dates = digest_dates()
    prior = [d for d in dates if d < today]
    if not prior:
        print("No prior digest to diff against; nothing to compute.")
        return
    last_digest = prior[-1]
    since = parse_utc(last_digest + "T00:00:00Z")
    recent_cutoff = dates[-COVERAGE_WINDOW] if len(dates) >= COVERAGE_WINDOW else dates[0]

    stories = load_stories()
    events = load_events()
    kev_map = kev_date_map(args.kev_data)

    # canonical resolution: shell -> story it merged into
    def canonical(slug, seen=None):
        seen = seen or set()
        if slug in seen or slug not in stories:
            return slug
        seen.add(slug)
        target = stories[slug].get("merged_into")
        return canonical(target, seen) if target else slug

    coverage = load_coverage(stories, canonical)

    # yesterday's coverage = canonical slugs whose last covered date is the last digest
    yesterday = {slug for slug, d in coverage.items() if d == last_digest}

    rows = build_rows(stories, events, kev_map, coverage, canonical,
                      since, recent_cutoff, today, last_digest)
    by_score = sorted(rows, key=lambda r: -r["score"])
    evolved = [r for r in by_score if r["evolved"]]
    uncovered = select_uncovered(by_score)
    yesterday_rows = sorted(
        (r for r in rows if r["slug"] in yesterday), key=lambda r: -r["score"])
    slate = ({r["slug"] for r in evolved} | {r["slug"] for r in uncovered} | yesterday)
    streaks = load_demote_streaks()
    bench = build_bench(rows, slate, stories, events, demote_streaks=streaks)
    promote_pool = build_promote_pool(
        rows, slate, demote_streaks=streaks, stories=stories, events=events)
    budget = override_budget(rows, slate)

    def flag(r):
        parts = []
        if r.get("not_coverable"):
            parts.append("NOT-COVERABLE")
        if r["catchup"]:
            parts.append("CATCH-UP")
        if r["stale_days"] is not None and r["stale_days"] >= 1:
            parts.append(f"dev={r['newest_development_at']} ({r['stale_days']}d old)")
        elif r["newest_development_at"]:
            parts.append(f"dev={r['newest_development_at']}")
        return (" " + " ".join(parts)).rstrip()

    def fmt(r):
        ev = f"+{r['new_events_since']}ev" if r["new_events_since"] else "   "
        an = f"an={r['analysis_at']}" if r["has_analysis"] else "an=-   "
        cov = r["last_covered"] or "never"
        return (f"[{r['tag']:<7}] {r['score']:4.1f}  {ev}  {an}  "
                f"cov={cov:<10} {r['slug']}")

    print(f"Tia N. List — daily digest coverage brief")
    print(f"Date: {today} | Last digest: {last_digest} "
          f"({len(yesterday)} stories) | Delta boundary: after {since:%Y-%m-%d}T00:00Z")
    print(f"Coverage window: stories not covered since {recent_cutoff} count as uncovered")
    print(f"Freshness: dev= newest genuine development (recap articles about older KEV adds "
          f"don't count); CATCH-UP = newest development >= {CATCHUP_DAYS} days old — nothing new today")
    print(f"Scores are ADVISORY priors (severity/velocity/breadth proxy), not editorial "
          f"verdicts: promote/demote freely, log every deviation in the digest json overrides\n")

    print(f"YESTERDAY'S COVERAGE ({len(yesterday_rows)}) — baseline for [UPDATE] deltas")
    for r in yesterday_rows:
        mark = "EVOLVED" if r["evolved"] else "static "
        print(f" {mark} {r['score']:4.1f} +{r['new_events_since']}ev "
              f"{r['slug']}{flag(r)} — {r['title'][:80]}")
    print()

    print(f"EVOLVED SINCE LAST DIGEST ({len(evolved)}) — genuine developments (new events or KEV adds), score desc")
    for r in evolved:
        print(" " + fmt(r) + flag(r) + f" — {r['title'][:70]}")
    print()

    print(f"HOT & UNCOVERED ({len(uncovered)}) — score >= {ANALYSIS_GATE} or never covered (top {UNCOVERED_NEVER_MAX} by score), not covered since {recent_cutoff}")
    for r in uncovered:
        print(" " + fmt(r) + flag(r) + f" — {r['title'][:70]}")

    dup_pairs = duplicate_slate_pairs(
        rows, stories, slate, parse_utc(today + "T12:00:00Z"))
    print(f"\nDUPLICATE PAIRS ON SLATE ({len(dup_pairs)}) — coverage-delta gate: "
          f"read both stories' events; publish ONE story per incident/campaign "
          f"and log a `demote` override for the pair you skip. Alias names "
          f"(GhostAction = wfx-loot) are one story. Confirmed campaign pairs "
          f"are merged by engine/confirmed_campaign_merges.json in the hourly; "
          f"never publish a pair the audit has not merged.")
    for p in dup_pairs:
        campaign = ",".join(p.get("shared_campaigns") or [])
        print(f"  {p['a']} <-> {p['b']} "
              f"(jaccard={p['jaccard']}, campaign={campaign or '-'}) — "
              f"{p['title_a'][:60]} / {p['title_b'][:60]}")

    print(f"\nOVERRIDE BUDGET: {budget['coverable']} coverable slate verdict "
          f"slot(s); {budget['not_coverable']} NOT-COVERABLE row(s) excluded "
          f"(the analysis gate has already decided they cannot ship a Desk "
          f"analysis — do not spend an override dismissing them)")
    if budget["not_coverable_slugs"]:
        print("  not coverable: " + ", ".join(budget["not_coverable_slugs"]))

    print(f"\nPROMOTE POOL ({len(promote_pool)}) — slate stories BELOW the {ANALYSIS_GATE} "
          f"gate with a genuine new development and no recent demote streak. "
          f"The proxy under-ranks these; if the development is significant, "
          f"INCLUDE it (log a promote/wildcard override) instead of demoting it "
          f"again. Empty is a legitimate outcome only when none carries a real "
          f"development.")
    for r in promote_pool:
        print(f"  {r['score']:4.1f} +{r['new_events_since']}ev cov={r['last_covered'] or 'never':<10} "
              f"{r['slug']} — {r['title'][:60]}")

    print(f"\nBENCH ({len(bench)}) — outside the slate, flagged for wildcard consideration "
          f"(burst >=5 sources, cve-rich >=3 CVEs, regional = non-EN origin, near-gate score). "
          f"Repeat-demoted stale stories are excluded. Wildcard picks may also come from "
          f"anywhere in the store.")
    # 2026-11-30 owner decision 9ae5d6e1c5e2: the bench is dormant on purpose.
    print("  DORMANT BY OWNER DECISION (2026-11-30): the PROMOTE POOL is the "
          "primary below-gate selection path; a wildcard drought is expected, "
          "not a defect. Never fabricate entries or refresh stale last_covered "
          "values to repopulate this section.")
    for b in bench:
        cov = b["last_covered"] or "never"
        print(f"  {b['score']:4.1f} [{','.join(b['flags']):<24}] cov={cov:<10} "
              f"{b['slug']} — {b['title'][:60]}")

    payload = {
        "date": today,
        "last_digest": last_digest,
        "delta_boundary": since.isoformat(),
        "coverage_window": COVERAGE_WINDOW,
        "recap_days": RECAP_DAYS,
        "catchup_days": CATCHUP_DAYS,
        "yesterday": yesterday_rows,
        "evolved": evolved,
        "uncovered": uncovered,
        "promote_pool": promote_pool,
        "bench": bench,
        "duplicate_pairs": dup_pairs,
        "override_budget": budget,
    }
    with open(OUT_JSON, "w") as fh:
        json.dump(payload, fh, indent=1)
    print(f"\nwrote {OUT_JSON}")


if __name__ == "__main__":
    try:
        main()
    except BrokenPipeError:
        # tolerate `digest_candidates.py | head` style piping
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, 1)
        os.close(devnull)
