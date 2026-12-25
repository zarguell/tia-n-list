#!/usr/bin/env python3
"""Judgment-layer audit checks (2026-08-24).

The triage-drift incident (Aug 17-24, 2026) was invisible to the output checks
— site up, queues draining — because the JUDGMENT layer had no invariants.
These functions audit the judgment: store dedup invariants, triage drift
telemetry, non-Latin script scan, digest override log, near-duplicate
suspects, adversarial sampling targets, and creation-vs-consolidation trends.

Pure functions (data_dir/now passed in) so test_audit.py can pin them;
audit.py imports and wires them into its report.
"""
import glob
import json
import os
import re
from datetime import datetime, timedelta, timezone

from merge import (title_jaccard, distinct_series_codes,
                   distinct_advisory_ids, distinct_periods, period_tokens,
                   title_discriminators, ACTOR_TOKENS, _actor_norm,
                   _series_codes, SERIES_RE, _norm_tokens, CVE_RE,
                   load_sweep_exclusions)
import ioc as ioc_mod

CJK_RE = re.compile(r"[\u0400-\u04FF\u4E00-\u9FFF\u3040-\u30FF\uAC00-\uD7AF\u0600-\u06FF]")

# Generic title tokens that dominate cross-product collisions (2026-10-13
# owner decision ed5750725299): all 10 duplicate_suspects on 10-13 were
# unrelated products sharing boilerplate "remote code execution" headlines
# (Frappe LMS / IBM MQ / Issabel PBX / ArubaOS-CX / Forgejo / UANIA OS).
# merge.title_discriminators already strips its GENERIC/DATE_STOP/FILLER set,
# but remote/code/execution/patched survive it — the probe now demands
# >= 2 shared NON-generic tokens before surfacing a pair.
SUSPECT_GENERIC = frozenset({"remote", "code", "execution", "critical",
                             "vulnerability", "vulnerabilities", "flaw",
                             "flaws", "patched", "patch", "patches",
                             "patching"})

# Backticked code spans are exempt from the non-Latin scan (2026-10-13 owner
# decision 19fa08f9defd): a literal IOC/console string the prose tells
# defenders to grep for (`ARTEX-自主渗透测试控制台`, the day-6 red driver) is
# code, not prose bleed. Each span is blanked to equal-length spaces before
# CJK_RE runs (matching backtick delimiters, ``double`` too), so hit offsets
# and the context snippet stay aligned; non-Latin prose OUTSIDE a span still
# fails.
CODE_SPAN_RE = re.compile(r"(`+)([^`]+?)\1")

# A single native-script NAME carrying an immediate English gloss in
# parentheses is the one non-code shape that is readable prose, not bleed
# (2026-12-03 owner decision a4a772588e41): the kimsuky file reads
# "… the Defense Technology Promotion Institute (국방기술진흥연구소)". The gloss
# must be a capitalized English name phrase (>= 2 words, lowercase name
# connectors allowed) IMMEDIATELY before the paren, the paren must hold ONE
# contiguous native-script run no longer than a name, and nothing Latin or
# sentence-punctuated may ride inside it. Everything else stays detected:
# unglossed native text, a lowercase lead-in ("ransomware (勒索软件要求支付比特币)"),
# native script outside parens, or a mix with Latin/sentence punctuation.
NATIVE_SCRIPT_CLASS = ("\\u0400-\\u04FF\\u4E00-\\u9FFF\\u3040-\\u30FF"
                       "\\uAC00-\\uD7AF\\u0600-\\u06FF")
_GLOSS_WORD = r"[A-Z][A-Za-z0-9'’&.\-]*"
_GLOSS_CONNECTOR = r"(?:of|the|and|for|de|del|van|von|der|und|la|le|di|da)"
GLOSSED_NATIVE_NAME_RE = re.compile(
    r"(?<![A-Za-z])"
    r"(?:" + _GLOSS_WORD + r"|" + _GLOSS_CONNECTOR + r")"
    r"(?:[ \t]+(?:" + _GLOSS_WORD + r"|" + _GLOSS_CONNECTOR + r"))+"
    r"[ \t]*\([ \t]*"
    r"(?P<name>[" + NATIVE_SCRIPT_CLASS + r"]"
    r"(?:[ \t'’·.\-]*[" + NATIVE_SCRIPT_CLASS + r"])*)"
    r"[ \t]*\)")
NATIVE_NAME_MAX = 60          # a name, not a sentence


def _blank_glossed_names(text):
    """Blank `English Name (原生名)` pairs to spaces (offsets stay aligned)."""
    masked = list(text)
    for m in GLOSSED_NATIVE_NAME_RE.finditer(text):
        if len(m.group("name")) > NATIVE_NAME_MAX:
            continue
        for i in range(m.start(), m.end()):
            masked[i] = " "
    return "".join(masked)

# Capitalized word in an original (case-preserving) title: a named product,
# vendor, actor, or victim the headline bothers to name. Lowercase tokens
# are phrasing; hyphen-compound fragments ("Use-After-Free") are phrasing
# too. Used by duplicate_suspects' distinctive-entity exoneration.
ENTITY_WORD_RE = re.compile(r"[A-Za-z0-9]+")


def _distinctive_entities(title, tokens):
    """Named entities one side of a suspect pair brings that live in `tokens`
    (that side's distinctive discriminator set): capitalized words of the
    original title, skipping hyphen-compound fragments and short tokens.
    'pfSense' counts (internal capitals); 'Free' in 'Use-After-Free' does
    not (hyphen-adjacent); 'severity'/'phone' do not (lowercase)."""
    out = set()
    t = title or ""
    for m in ENTITY_WORD_RE.finditer(t):
        w = m.group(0)
        if len(w) < 3:
            continue
        if not (w[0].isupper() or any(c.isupper() for c in w[1:])):
            continue
        s, e = m.span()
        if (s > 0 and t[s - 1] == "-") or (e < len(t) and t[e] == "-"):
            continue                     # hyphen-compound fragment: phrasing
        if w.lower() in tokens:
            out.add(w.lower())
    return out


def load_all_stories(data_dir):
    out = {}
    for f in glob.glob(os.path.join(data_dir, "stories", "*.json")):
        try:
            s = json.load(open(f))
            out[s["id"]] = s
        except Exception:
            pass
    return out


def id_hygiene(data_dir):
    """Filename-stem vs internal-id hygiene (2026-10-06): every story file
    must be named <id>.json and ids must be unique across files. The
    redacted-id twins (legacy slug-named files byte-identical to an
    id-named file) were invisible to load_all_stories, which keys by id and
    silently collapses duplicates — so this counts FILES, not dict entries.
    Returns (ok, detail)."""
    seen = {}
    problems = []
    for f in sorted(glob.glob(os.path.join(data_dir, "stories", "*.json"))):
        stem = os.path.splitext(os.path.basename(f))[0]
        try:
            sid = json.load(open(f))["id"]
        except Exception:
            continue
        if stem != sid:
            problems.append(f"stem!=id: {os.path.basename(f)} (id {sid})")
        seen.setdefault(sid, []).append(os.path.basename(f))
    for sid in sorted(seen):
        if len(seen[sid]) > 1:
            problems.append(f"duplicate id {sid}: "
                            f"{', '.join(sorted(seen[sid]))}")
    return (not problems,
            "; ".join(problems[:8]) or "ids match filenames, unique")


def roundup_family(title):
    """'microsoft' | 'ics' | 'other' if title is a DEDICATED vendor Patch
    Tuesday / numbered-Windows-flaws roundup, else None.

    A dedicated roundup names the vendor/month up front. Two false positives
    the naive substring test produced: a multi-topic weekly digest mentions
    Patch Tuesday as the last item in a comma list ("WeChat worm, hacking AI
    agents, biggest Microsoft Patch Tuesday"), and an exploit-kit writeup can
    contain "V8 flaws" (the old digit-plus-flaws pattern read the "8" as a
    count).
    """
    t = (title or "").lower()
    pt = t.find("patch tuesday")
    if pt >= 0:
        if "," in t[:pt]:          # Patch Tuesday is a trailing list item
            return None
    elif not ("windows" in t
              and re.search(r"\b\d[\d,]*\s*(cves?|vulnerabilit\w+|flaws?)", t)):
        return None
    if any(x in t for x in ("ics", "siemens", "schneider", "phoenix contact")):
        return "ics"
    if "microsoft" in t:
        return "microsoft"
    # "other" bucket: only a DEDICATED roundup, not a story that merely
    # mentions Windows CVEs. Two 2026-09-22 audit false positives: a legacy
    # exploitation story ("CVE-2011-3402, CVE-2013-3918" reads as a count
    # via the digit-comma prefix) and vendor advisories without a month
    # reference ("Chipmaker Patch Tuesday: Nvidia, AMD, Arm..."). Require
    # a month reference or a patches/fixes verb — tested against the title
    # with the literal "patch tuesday" removed so the noun use can't
    # satisfy the verb half of the gate.
    stripped = t.replace("patch tuesday", " ")
    if (re.search(r"\b(january|february|march|april|may|june|july|"
                   r"august|september|october|november|december)\b", stripped)
            or re.search(r"\b(patch(?:es|ed|ing)?|fix(?:es|ed|ing)?)\b",
                          stripped)):
        return "other"
    return None


def dedup_invariants(stories):
    """Mechanically-detectable failure classes from the 2026-08-24 triage
    drift: events referenced by >1 active story, merged_into cycles, dangling
    redirects (merged_into to a missing story), events stranded inside
    redirect shells, and true same-slug-base duplicates (shared event or
    similar titles; distinct advisory codes — in the title or the slug —
    exonerate). Returns (ok, detail, ghost_count)."""
    owners = {}
    for sid, s in stories.items():
        for r in s.get("events", []):
            owners.setdefault(r["event_id"], set()).add(sid)
    multi = sorted(f"{e}: {','.join(sorted(sids))}"
                   for e, sids in owners.items() if len(sids) > 1)

    cycles = []
    for sid in stories:
        seen, cur = set(), sid
        while stories.get(cur, {}).get("merged_into"):
            if cur in seen:
                cycles.append(sid)
                break
            seen.add(cur)
            cur = stories[cur]["merged_into"]

    in_shell = sum(len(s.get("events", [])) for s in stories.values() if s.get("merged_into"))

    # dangling redirects: a shell whose merged_into chain never reaches a live
    # story (a `-2` twin was dropped while the pointer stuck around). The
    # cycle case is reported separately; cycles are skipped here.
    orphans = []
    for sid, s in stories.items():
        if not s.get("merged_into"):
            continue
        seen, cur = set(), sid
        while stories.get(cur, {}).get("merged_into") and cur not in seen:
            seen.add(cur)
            cur = stories[cur]["merged_into"]
        if cur in seen:
            continue                      # cycle, already reported above
        if cur not in stories:
            orphans.append(f"{sid} -> {s['merged_into']}")

    by_base = {}
    for sid, s in stories.items():
        if not s.get("merged_into") and s.get("events"):
            by_base.setdefault(re.sub(r"-\d+$", "", sid), []).append(sid)
    dups = []
    for base, group in by_base.items():
        if len(group) < 2:
            continue
        for i in range(len(group)):
            for j in range(i + 1, len(group)):
                a, b = group[i], group[j]
                ta, tb = stories[a].get("title", ""), stories[b].get("title", "")
                shares = bool({r["event_id"] for r in stories[a]["events"]} &
                              {r["event_id"] for r in stories[b]["events"]})
                if shares or (title_jaccard(ta, tb) >= 0.4
                              and not distinct_series_codes(ta, tb)
                              and not distinct_advisory_ids(a, b)):
                    dups.append(f"{a} + {b}")

    ghosts = sum(1 for s in stories.values() if not s.get("merged_into") and not s.get("events"))
    problems = ([("multi-ref", x) for x in multi] +
                [("cycle", x) for x in cycles] +
                [("orphan-redirect", x) for x in orphans] +
                [("in-shell", str(in_shell))] * (1 if in_shell else 0) +
                [("same-base", x) for x in dups])
    detail = "; ".join(f"{k}: {v}" for k, v in problems[:8]) or \
        f"clean ({ghosts} eventless ghosts, informational)"
    return not problems, detail, ghosts


def duplicate_suspects(stories, now, max_out=10, max_age_days=45,
                       min_jaccard=0.5, exclusions=None):
    """Near-duplicate ACTIVE story pairs the mechanical merge likely missed
    (different outlets, few shared tokens): title jaccard >= min_jaccard with
    >= 2 shared NON-generic discriminators (2026-10-13 owner decision
    ed5750725299 — all 10 suspects on 10-13 were unrelated products colliding
    on boilerplate "remote code execution" headlines; the generic-token strip
    below makes the probe require product-specific signal), distinct advisory
    codes exonerated, actor-only matches (1 shared token) excluded. Recent
    stories only. Output is for the LLM to adjudicate (merge via a triage
    decisions file), never automatic.

    Identity-anchor redesign (2026-10-17 owner decision 84991a8ec82c — the
    10-13 gate still surfaced 10 unrelated pairs on 10-17, all manually
    dismissed: Ivanti-vs-Citrix/Fortinet, AiSOC-vs-pfSense, CISA batches,
    PAN-OS advisory vs catch-all, two kernel CVEs, Ampath-vs-AdaptHealth,
    EU CRA-vs-router, OpenPanel-vs-TeamViewer). A pair now surfaces only
    with an incident anchor or no evidence it is two incidents:
      - shared event ids surface unconditionally (a certain same incident —
        the dedup multi-ref class; e.g. the pre-merge GhostAction pair),
      - CVE-asymmetric pairs are exonerated (one side's CVE set is empty
        or disjoint from the other's: different disclosures, never a
        missed merge),
      - otherwise an anchor (shared story CVE, shared title series code,
        shared named actor) keeps the pair; without one, both sides
        bringing their own named entities (products/vendors/victims the
        other side never names) exonerates it as two incidents sharing
        boilerplate.

    `exclusions` is the audit-dismissed pair set (engine/sweep_exclusions.json,
    loaded via merge.load_sweep_exclusions when omitted): a settled dismissal
    stays dismissed instead of being re-litigated every audit run.
    """
    # Audit-dismissed pairs (engine/sweep_exclusions.json) are honored here
    # too (2026-10-21 audit Rec 1 / owner decision 3ac7a07af73b): this probe
    # re-litigated settled dismissals every day because only the score-0
    # sweep loaded the file. Same order-insensitive frozenset keys, loaded
    # from the same place (merge.load_sweep_exclusions). A pair sharing a
    # live event still surfaces (that is the dedup multi-ref class, never a
    # dismissal).
    if exclusions is None:
        exclusions = load_sweep_exclusions()
    cutoff = (now - timedelta(days=max_age_days)).strftime("%Y-%m-%dT%H:%M:%S")
    pool = [s for s in stories.values()
            if not s.get("merged_into") and s.get("events")
            and s.get("last_seen", "") >= cutoff]
    # Hoist per-story tokenization out of the pair loop (2026-09-23 audit):
    # the old code called title_discriminators twice plus title_jaccard (which
    # calls it twice more) for EVERY pair — 4 re-tokenizations x O(n^2) pairs
    # (~4.8M at n=3091) = ~10min of CPU and audit.py never printed. The
    # hoisted sets are exactly what title_jaccard and the shared-discriminator
    # gate compute, so results are bit-identical: jaccard = |A n B| / |A u B|
    # over the discriminator sets, shared = |A n B|.
    titles = [s.get("title", "") for s in pool]
    disc = [title_discriminators(t) for t in titles]
    story_cves = [{str(c).upper() for c in (s.get("cves") or [])}
                  for s in pool]
    story_events = [{r.get("event_id") for r in s.get("events", [])}
                    for s in pool]
    out = []
    for i in range(len(pool)):
        A, ia, ta = disc[i], len(disc[i]), titles[i]
        if not ia:
            continue
        for j in range(i + 1, len(pool)):
            B = disc[j]
            tb = titles[j]
            if story_events[i] & story_events[j]:
                # shared event = certain same incident (the dedup
                # multi-ref class repair_dedupe heals): surfaces even when
                # the titles were reworded past the similarity gates.
                jj = (len(A & B) / len(A | B)) if B else 0.0
                out.append({"a": pool[i]["id"], "b": pool[j]["id"],
                            "jaccard": round(jj, 2),
                            "title_a": ta[:70], "title_b": tb[:70],
                            "shared_events": True})
                continue
            if frozenset((pool[i]["id"], pool[j]["id"])) in exclusions:
                continue              # audit-dismissed pair (sweep_exclusions)
            inter = len(A & B) if B else 0   # == len(shared)
            if not inter:                    # == title_jaccard 0.0 gate
                continue
            j_ = inter / (ia + len(B) - inter)
            if j_ < min_jaccard or distinct_series_codes(ta, tb) \
                    or distinct_periods(ta, tb) \
                    or len((A & B) - SUSPECT_GENERIC) < 2:
                continue
            ca, cb = story_cves[i], story_cves[j]
            if (ca | cb) and not (ca & cb):
                # CVE-asymmetric: one side carries incident identity (CVEs)
                # the other lacks, or disjoint CVE sets — different
                # disclosures (Ivanti-vs-Citrix/Fortinet, AiSOC-vs-pfSense,
                # kernel CVE pairs, CISA batches, PAN-OS AV26-905 vs the
                # CVE-2026-0322 catch-all, OpenPanel-vs-TeamViewer).
                continue
            anchored = bool(ca & cb) or bool(
                _series_codes(ta) & _series_codes(tb)) or bool(
                (_actor_norm(A) & ACTOR_TOKENS)
                & (_actor_norm(B) & ACTOR_TOKENS))
            if not anchored:
                # No incident anchor: exonerate when both sides bring their
                # own named entities (Ampath-vs-AdaptHealth victims,
                # EU-resilience-vs-router, Apache-vs-Next.js) — two
                # incidents sharing boilerplate. One-sided attribution
                # (Midnight-Mimosa reporter credit) still surfaces.
                ent_a = _distinctive_entities(
                    ta, (A - B) - SUSPECT_GENERIC)
                ent_b = _distinctive_entities(
                    tb, (B - A) - SUSPECT_GENERIC)
                if ent_a and ent_b:
                    continue
            out.append({"a": pool[i]["id"], "b": pool[j]["id"],
                        "jaccard": round(j_, 2),
                        "title_a": ta[:70], "title_b": tb[:70]})
    out.sort(key=lambda x: -x["jaccard"])
    return out[:max_out]


# ── stale-story lifecycle signal (2026-10-19 owner decision 1ba8f94ae822,
# audit Issue 2 / Rec 4). A digest DEMOTE only keeps a story off that day's
# slate — the story page and card stay live and stale. The 2026-10-19 audit's
# driver: `chrome-153-...` (score 3.3) was demoted on 2026-10-18 and
# 2026-10-19 for presenting September Chrome 153 counts as current while its
# newest 2026-10-13/14 material was the Chrome 155 37-flaw batch, and no new
# CVE/actor/victim-count/IOC arrived with the newest event. This probe
# surfaces that lifecycle state to the desk every run; it NEVER merges,
# rewrites, or fails a check.

# Victim-count phrasing: "173 tenants", "30,000 devices", "4.1M records"
# (the comma form; the bare-number form is matched too).
VICTIM_COUNT_RE = re.compile(
    r"\b(\d[\d,]{2,})\s+(victims?|users?|customers?|devices?|accounts?|"
    r"tenants?|companies|organizations?|orgs?|servers?|hosts?|records?|"
    r"patients?|employees?|staff|schools?|endpoints?|machines?|"
    r"individuals?|businesses?|firms?|subscribers?)\b", re.I)


def _event_facts(events_dir, eid):
    """The observable facts an event contributes: (cves, actors, victim
    counts, iocs). Title facts always; content facts from the .md sidecar
    (bounded read). Used only to answer 'does the newest event add anything
    the story did not already have?'."""
    try:
        ev = json.load(open(os.path.join(events_dir, eid + ".json")))
    except Exception:
        return set(), set(), set(), set()
    title = ev.get("title") or ""
    try:
        text = open(os.path.join(events_dir, eid + ".md"), encoding="utf-8",
                    errors="replace").read()[:4000]
    except OSError:
        text = ""
    cves = {c.upper() for c in (ev.get("cves") or [])}
    cves |= {c.upper() for c in CVE_RE.findall(title)}
    actors = _actor_norm(_norm_tokens(title)) & ACTOR_TOKENS
    counts = {f"{m.group(1).replace(',', '')} {m.group(2).lower()}"
              for m in VICTIM_COUNT_RE.finditer(title + "\n" + text)}
    iocs = set()
    if text:
        try:
            iocs = set(ioc_mod.extract_from_text(text).keys())
        except Exception:
            iocs = set()
    return cves, actors, counts, iocs


def _demote_streak(overrides, slug):
    """(streak, dates) of the most recent unbroken run of digest override
    lists that demote `slug` — a story demoted in two or more consecutive
    digests is being kept off the slate every day, not adjudicated.
    `overrides` maps digest date -> its override entries."""
    streak, dates = 0, []
    for d in sorted(overrides, reverse=True):
        if any(o.get("action") == "demote" and o.get("slug") == slug
               for o in overrides[d]):
            streak += 1
            dates.append(d)
        else:
            break
    return streak, dates


def stale_demoted_stories(data_dir, stories, now, min_consecutive=2,
                          max_out=10):
    """Report-only: LIVE stories demoted in >= min_consecutive consecutive
    digest override lists whose newest event adds NO new CVE, actor, victim
    count, or IOC versus the story's prior events — the stale-story lifecycle
    state that a demote alone leaves invisible (page and card stay live).

    'Consecutive' is anchored on the most recent digest: a story demoted on
    the latest two runs is still being pushed down, which is the actionable
    state. Adding any new fact with the newest event clears the story — it is
    re-reporting/threshold material, not staleness. Informational only: the
    desk rewrites or supersedes; nothing is auto-merged or auto-rewritten.
    """
    overrides = {}
    for f in glob.glob(os.path.join(data_dir, "digests", "*.json")):
        d = os.path.splitext(os.path.basename(f))[0]
        try:
            overrides[d] = json.load(open(f)).get("overrides", []) or []
        except Exception:
            continue
    events_dir = os.path.join(data_dir, "events")
    out = []
    for s in stories.values():
        if s.get("merged_into") or not s.get("events"):
            continue
        streak, demoted = _demote_streak(overrides, s["id"])
        if streak < min_consecutive:
            continue
        refs = [r.get("event_id") for r in s.get("events", [])
                if r.get("event_id")]
        newest, newest_ts = None, ""
        for eid in refs:
            try:
                ts = json.load(open(os.path.join(events_dir, eid + ".json"))).get(
                    "published_at") or ""
            except Exception:
                ts = ""
            if newest is None or ts > newest_ts:
                newest, newest_ts = eid, ts
        if newest is None:
            continue
        newest_facts = _event_facts(events_dir, newest)
        prior = (set(), set(), set(), set())
        for eid in refs:
            if eid == newest:
                continue
            prior = tuple(p | q for p, q in zip(prior, _event_facts(events_dir, eid)))
        added = [sorted(n - p) for n, p in zip(newest_facts, prior)]
        if any(added):
            continue                  # the newest event did add something
        out.append({"id": s["id"], "title": (s.get("title") or "")[:70],
                    "score": s.get("score"), "demote_streak": streak,
                    "demoted": demoted, "newest_event": newest,
                    "newest_published_at": newest_ts[:19],
                    "newest_adds": {"cves": added[0], "actors": added[1],
                                    "victim_counts": added[2], "iocs": added[3]}})
    out.sort(key=lambda x: (-x["demote_streak"], x["id"]))
    return out[:max_out]


# ── report-only aggregate/split probes (2026-10-19 owner decision
# 44e6933152d1, audit Issue 4 / Rec 3). The 2026-09-17 story
# `1-basic-information-original-title-bragjack-technical-overview-h`
# over-merged five unrelated dev.to posts under the shared aggregator
# boilerplate prefix `1. Basic Information Original Title:` while the
# BragJack disclosure itself was split across two live stories — neither
# fragmentation's Patch-Tuesday-only classifier nor duplicate_suspects'
# title-jaccard gate sees either class. These probes surface both on every
# audit for desk judgment; they NEVER merge, rewrite, or fail a check.

def _prefix_tokens(title, max_tokens=40):
    """Boilerplate-prefix tokens for the aggregator-series probe: lowercase,
    URLs and advisory/vuln series markers (CVE-2026-1234, AV26-905,
    chrome-153) removed, punctuation collapsed to single spaces, first
    `max_tokens` tokens kept."""
    t = (title or "").lower()
    t = re.sub(r"https?://\S+", " ", t)
    t = SERIES_RE.sub(" ", t)
    t = re.sub(r"[^a-z0-9]+", " ", t)
    return t.split()[:max_tokens]


def _common_prefix(a, b):
    """Length of the shared leading-token run of two token lists."""
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n


def aggregator_series_suspects(stories, max_out=10, min_prefix=5,
                               max_tokens=40):
    """Report-only: live stories whose titles share a >= min_prefix-token
    boilerplate opening AND a source host or threat-actor series.

    The 2026-09-17 over-merge clustered five unrelated dev.to posts under
    the literal `1. Basic Information Original Title:` prefix; the recurring
    `# Cybersecurity news & tips across the # fediverse` family is the same
    class. The opening is compared after punctuation/series-marker strip, so
    differing advisory numbers or post numbers do not split the prefix. The
    host/actor gate keeps the probe honest: unrelated products that merely
    start with the same generic word do not share an outlet or an actor.
    Pairs are informational only (the desk decides); never merged.

    Buckets by the first two prefix tokens so prefix >= min_prefix implies
    the same bucket — bounded work even on the full store.
    """
    pool = [s for s in stories.values()
            if not s.get("merged_into") and s.get("events")]
    pref = [_prefix_tokens(s.get("title") or "", max_tokens) for s in pool]
    hosts = [{str(d).lower() for d in (s.get("sources") or []) if d}
             for s in pool]
    actors = [_actor_norm(title_discriminators(s.get("title") or ""))
              & ACTOR_TOKENS for s in pool]
    buckets = {}
    for i, toks in enumerate(pref):
        if len(toks) >= 2:
            buckets.setdefault(tuple(toks[:2]), []).append(i)
    out = []
    for idxs in buckets.values():
        for a in range(len(idxs)):
            i = idxs[a]
            for b in range(a + 1, len(idxs)):
                j = idxs[b]
                n = _common_prefix(pref[i], pref[j])
                if n < min_prefix:
                    continue
                shared_hosts = sorted(hosts[i] & hosts[j])
                shared_actors = sorted(actors[i] & actors[j])
                if not (shared_hosts or shared_actors):
                    continue
                out.append({"a": pool[i]["id"], "b": pool[j]["id"],
                            "prefix_tokens": n,
                            "prefix": " ".join(pref[i][:n])[:80],
                            "shared_hosts": shared_hosts,
                            "shared_actors": shared_actors,
                            "title_a": (pool[i].get("title") or "")[:70],
                            "title_b": (pool[j].get("title") or "")[:70]})
    out.sort(key=lambda x: (-x["prefix_tokens"], x["a"], x["b"]))
    return out[:max_out]


def _load_event_titles(data_dir):
    """{event_id: title} for the same-disclosure probe (metadata only)."""
    out = {}
    for f in glob.glob(os.path.join(data_dir, "events", "*.json")):
        try:
            out[os.path.splitext(os.path.basename(f))[0]] = \
                json.load(open(f)).get("title") or ""
        except Exception:
            pass
    return out


def _days_apart(a, b):
    try:
        da = datetime.fromisoformat(str(a).replace("Z", "+00:00"))
        db = datetime.fromisoformat(str(b).replace("Z", "+00:00"))
        return abs((da - db).days)
    except Exception:
        return 10 ** 6


def same_disclosure_suspects(data_dir, stories, now, window_days=7,
                             min_shared=3, max_out=10, max_age_days=45,
                             max_df=150):
    """Report-only: live story pairs in the same `window_days` window that
    together carry an event pair from different stories sharing >= min_shared
    non-generic title discriminators — one incident disclosed twice.

    The 2026-10-14 split (`multiple-flaws-chrome-155-...`, 1 event, versus
    the stale Chrome mega-story holding the 37-flaw events) has almost no
    story-to-story title overlap, so title jaccard misses it. Comparing at
    the EVENT level is what makes it a same-disclosure signal: an outlet's
    headline for the incident matches another outlet's headline for the same
    incident. Aggregate-over-story-titles was tried and drowned in boilerplate
    columns shared by unrelated vendor roundups, hence per-event tokens with
    the same generic/`SUSPECT_GENERIC` strip duplicate_suspects uses. A shared
    event id is the dedup multi-ref class (repair_dedupe heals those), not a
    split, and is excluded. Distinct advisory/vuln series codes and distinct
    report periods exonerate recurring-series false positives. Informational
    only: the desk decides; nothing is merged or rewritten.
    """
    cutoff = (now - timedelta(days=max_age_days)).strftime("%Y-%m-%dT%H:%M:%S")
    pool = [s for s in stories.values()
            if not s.get("merged_into") and s.get("events")
            and s.get("last_seen", "") >= cutoff]
    event_titles = _load_event_titles(data_dir)
    last, titles, evs = [], [], []
    for s in pool:
        last.append(s.get("last_seen", ""))
        titles.append(s.get("title") or "")
        per = []
        for r in s.get("events", []):
            eid = r.get("event_id")
            raw = event_titles.get(eid, "")
            toks = title_discriminators(raw) - SUSPECT_GENERIC
            if toks:
                per.append((eid, toks, _distinctive_entities(raw, toks),
                            _series_codes(raw)))
        evs.append(per)
    index = {}
    for i, per in enumerate(evs):
        for k, (eid, toks, _ents, _codes) in enumerate(per):
            for t in toks:
                index.setdefault(t, []).append((i, k))
    evpair = {}
    for t, entries in index.items():
        if len(entries) > max_df:
            continue                       # too common to discriminate
        for a in range(len(entries)):
            i, k = entries[a]
            for b in range(a + 1, len(entries)):
                j, m = entries[b]
                if i == j:
                    continue
                key = ((i, k), (j, m)) if (i, k) < (j, m) else ((j, m), (i, k))
                evpair[key] = evpair.get(key, 0) + 1
    storypair = {}
    for key, n in evpair.items():
        if n < min_shared:
            continue
        (i, k), (j, m) = key
        pair = (i, j) if i < j else (j, i)
        if n > storypair.get(pair, (0,))[0]:
            storypair[pair] = (n, k, m)
    out = []
    for (i, j), (n, k, m) in storypair.items():
        eid_i, eid_j = evs[i][k][0], evs[j][m][0]
        if eid_i == eid_j:
            continue                       # shared event: multi-ref, not a split
        # Identity anchor (same policy as duplicate_suspects, owner decision
        # 84991a8ec82c): a pair built only from generic advisory language
        # (acces/affects/impact/systems columns) is two unrelated disclosures,
        # never one incident; a shared named entity or advisory/series code is
        # the anchor that makes "same disclosure" mean something.
        if not (evs[i][k][2] & evs[j][m][2]
                or evs[i][k][3] & evs[j][m][3]):
            continue
        if _days_apart(last[i], last[j]) > window_days:
            continue
        if distinct_series_codes(titles[i], titles[j]) \
                or distinct_periods(titles[i], titles[j]):
            continue
        out.append({"a": pool[i]["id"], "b": pool[j]["id"], "shared": n,
                    "event_a": eid_i, "event_b": eid_j,
                    "shared_tokens": sorted(evs[i][k][1] & evs[j][m][1])[:8],
                    "shared_entities": sorted(evs[i][k][2] & evs[j][m][2])[:6],
                    "last_seen_a": last[i][:16], "last_seen_b": last[j][:16],
                    "title_a": titles[i][:70], "title_b": titles[j][:70]})
    out.sort(key=lambda x: (-x["shared"], x["a"], x["b"]))
    return out[:max_out]


def language_scan(data_dir, max_files=800):
    """Non-Latin script bleed (CJK/Cyrillic/Arabic) in published English
    prose — the 2026-08-23 'Chinese characters in an analysis' catch, made
    deterministic instead of luck-of-the-sample. Accented Latin and emoji are
    not flagged. Backticked code spans are exempt (2026-10-13 owner decision):
    CJK inside `…`/```…``` passes, CJK in prose still fails. A single
    native-script name with an immediate English gloss in parentheses is also
    exempt (2026-12-03 owner decision a4a772588e41, the kimsuky shape
    "Defense Technology Promotion Institute (국방기술진흥연구소)"); unglossed bleed
    and native prose still fail."""
    hits = []
    for pat in ("analysis/*.md", "digests/*.md"):
        for f in glob.glob(os.path.join(data_dir, pat))[:max_files]:
            try:
                text = open(f, encoding="utf-8", errors="ignore").read()
            except Exception:
                continue
            scrubbed = CODE_SPAN_RE.sub(lambda m: " " * len(m.group(0)), text)
            scrubbed = _blank_glossed_names(scrubbed)
            m = CJK_RE.search(scrubbed)
            if m:
                ctx = scrubbed[max(0, m.start() - 20):m.end() + 20].replace("\n", " ")
                hits.append(f"{os.path.relpath(f, data_dir)}: …{ctx}…")
    return hits


def digest_overrides(data_dir):
    """Aggregate the digest agent's editorial deviations (promote/demote/
    wildcard) across all digests — the feedback loop for tuning score.py."""
    out = []
    for f in glob.glob(os.path.join(data_dir, "digests", "*.json")):
        d = os.path.splitext(os.path.basename(f))[0]
        try:
            for o in json.load(open(f)).get("overrides", []):
                out.append({"digest": d, **o})
        except Exception:
            pass
    out.sort(key=lambda o: o["digest"], reverse=True)
    return out


def triage_telemetry(cronman_log_dir, triage_dir, now):
    """Drift detection for the hourly LLM gate: schema WARNs in the wrapper
    log, keep/drop balance from the last 24h of decision files, and silent
    drift (judgment ran but no decisions file written). Returns
    (problems, info)."""
    problems, info = [], []
    log_text = ""
    for d in (now.strftime("%Y-%m-%d"), (now - timedelta(days=1)).strftime("%Y-%m-%d")):
        p = os.path.join(cronman_log_dir, d + ".log")
        if os.path.exists(p):
            try:
                log_text += open(p, encoding="utf-8", errors="ignore").read()
            except Exception:
                pass
    # Anchor every pattern on the `WARN: ` prefix the emitter prints. The bare
    # phrases also appear in the hourly agent's NARRATION of its triage step
    # ("the script emitted a false-positive \"no keep/drop decisions
    # recognized\" WARN…"), which manufactured triage_drift FAILs on 2026-09-26
    # and 2026-09-27 while no real WARN line was ever logged.
    for pat, label in ((r"WARN: \d+ decision entries could not be parsed", "unparsed decision entries"),
                       (r"WARN: no keep/drop decisions recognized", "no decisions recognized"),
                       (r"WARN: keep -> unknown story", "keep->unknown-story WARNs "
                        "(LLM-invented story ids; fragmented clusters possible)")):
        n = len(re.findall(pat, log_text))
        if n:
            problems.append(f"{label} x{n}")
    judgment_runs = len(re.findall(r"TIA pi judgment", log_text))
    cap_hits = len(re.findall(r"triage: 30 new events", log_text))
    cutoff = (now - timedelta(hours=24)).timestamp()
    keeps = drops = 0
    for f in glob.glob(os.path.join(triage_dir, "decisions-*.json")):
        if os.path.getmtime(f) < cutoff:
            continue
        try:
            dec = json.load(open(f)).get("decisions", [])
        except Exception:
            continue
        keeps += sum(1 for x in dec if x.get("action") == "keep")
        drops += sum(1 for x in dec if x.get("action") == "drop")
    if judgment_runs and not (keeps or drops):
        problems.append(f"{judgment_runs} judgment runs in 24h but 0 decisions (silent drift)")
    if keeps + drops >= 10:
        ratio = keeps / (keeps + drops)
        info.append(f"keep/drop {keeps}/{drops} ({ratio:.0%} keep)")
        if ratio > 0.95:
            problems.append(f"suspiciously permissive triage: {ratio:.0%} keep")
    else:
        info.append(f"keep/drop {keeps}/{drops} in 24h")
    if cap_hits:
        info.append(f"30-event batch cap hit x{cap_hits} (window falling behind)")
    return problems, "; ".join(info) or "no signal"


def queue_age(data_dir, stories, now):
    """Analysis-queue staleness: a story pending > 48h is stuck, not queued.
    Returns (worst_hours or None, detail)."""
    try:
        q = json.load(open(os.path.join(data_dir, "needs-analysis.json")))
    except Exception:
        return None, "needs-analysis.json unreadable"
    slugs = q.get("stories", [])
    if not slugs:
        return 0.0, "empty"
    events_by_id = {}
    for f in glob.glob(os.path.join(data_dir, "events", "*.json")):
        eid = os.path.splitext(os.path.basename(f))[0]
        try:
            events_by_id[eid] = (json.load(open(f)).get("published_at") or "")[:19]
        except Exception:
            pass
    worst_h, worst = 0.0, ""
    for slug in slugs:
        s = stories.get(slug)
        if not s:
            continue
        newest = max((events_by_id.get(r["event_id"], "") for r in s.get("events", [])),
                     default="")
        if not newest:
            continue
        try:
            from datetime import datetime, timezone
            dt = datetime.fromisoformat(newest.replace("Z", "+00:00"))
            h = (now - dt).total_seconds() / 3600
            if h > worst_h:
                worst_h, worst = h, slug
        except Exception:
            pass
    return worst_h, (f"{len(slugs)} queued, oldest pending {worst_h:.0f}h ({worst[:48]})"
                     if worst else f"{len(slugs)} queued")


def sampling_targets(data_dir):
    """Adversarial sampling for the LLM pass: not just the newest files (the
    2026-08-23 Chinese-text catch was luck) — also the OLDEST analyses
    (staleness) and the stories the latest digest actually linked (what
    readers saw)."""
    out = {}
    analyses = []
    for f in glob.glob(os.path.join(data_dir, "analysis", "*.md")):
        analyses.append((os.path.getmtime(f), f))
    analyses.sort()
    if analyses:
        out["newest_analyses"] = [os.path.basename(f) for _, f in analyses[-3:]]
        out["oldest_analyses"] = [os.path.basename(f) for _, f in analyses[:3]]
    digests = sorted(os.path.splitext(os.path.basename(f))[0]
                     for f in glob.glob(os.path.join(data_dir, "digests", "*.json")))
    if digests:
        try:
            d = json.load(open(os.path.join(data_dir, "digests", digests[-1] + ".json")))
            out["latest_digest"] = digests[-1]
            out["digest_linked_stories"] = d.get("stories", [])[:20]
        except Exception:
            pass
    return out


def store_trends(data_dir, stories, now, days=7):
    """Creation vs consolidation trend: events/day and new active stories/day.
    Rising stories/day on flat events/day = fragmentation trending up."""
    from collections import Counter
    ev_per_day = Counter()
    for f in glob.glob(os.path.join(data_dir, "events", "*.json")):
        try:
            ev_per_day[(json.load(open(f)).get("published_at") or "")[:10]] += 1
        except Exception:
            pass
    st_per_day = Counter()
    for s in stories.values():
        if not s.get("merged_into"):
            st_per_day[(s.get("first_seen") or "")[:10]] += 1
    horizon = [(now - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(days - 1, -1, -1)]
    return {
        "per_day": [{"date": d,
                     "events": ev_per_day.get(d, 0),
                     "new_active_stories": st_per_day.get(d, 0)} for d in horizon],
        "totals": {"active_stories": sum(1 for s in stories.values() if not s.get("merged_into")),
                   "merged_shells": sum(1 for s in stories.values() if s.get("merged_into"))},
    }


def ingest_noise(data_dir, now, *, raw_glob=None, window_days=2,
                 min_decisions=30, drop_rate=0.8, share=0.35, share_drop=0.6,
                 stub_rate=0.5, min_kept=10, flood_days=7,
                 flood_min=50, flood_share=0.5):
    """Ingest-noise audit (2026-09-16): a single Mastodon tag-spam account
    flooded ~65% of hourly triage volume for a week before anyone noticed —
    site up, queues draining, so the output checks were blind. These are the
    per-source ingest invariants that would have flagged it day one.

    Detectors, over triage decisions windows (decisions-<ts>.json, hourly):
      1. junk source — source with >= min_decisions decisions whose drop
         rate >= drop_rate (gamefan's consumer links: 94% dropped).
      2. tag-spam author — author (joined via the collector's raw toot
         signal, raw_glob) holding >= share of attributed decisions at a
         drop rate >= share_drop: crowds the 30-event/hour triage cap and
         delays real articles (gamefan: 45% share, 94% dropped).
      3. kept-stub source — kept events whose .md is < 200c (excluding
         `rd:` Reddit link-post stubs, content-free by construction:
         2026-10-18 decision 64afd59af45e). securityweek: 62% stubs kept
         at 81%.
      4. flood entrant — source that minted >= flood_min events in the last
         flood_days AND >= flood_share of its lifetime presence in that
         window — a firehose even when triage keeps it (thehackerwire:
         ~26/day, 94% KEPT — detectors 1-2 are blind to it). The
         lifetime-share arm needs a lifetime to speak of: the source's own
         first event must be >= 2 * flood_days old, so a source first seen
         days ago cannot read as "100% of lifetime" on newness alone
         (2026-11-06 owner decision 686570728316, audit Issue 1:
         infonewscyber.fr minted 53/53 lifetime events in 6 days — a real
         source, FAILing forever). The >= flood_min volume bar still gates
         the arm; an undated source cannot prove its age and is not accused.
         Trade-off, stated so the next audit does not read this arm as
         covering it: a genuinely NEW firehose that triage mostly KEEPS
         (the original thehackerwire shape) is invisible to arm 4 for its
         first 2 * flood_days; the dropped/thin/tag-spam arms are unchanged
         and still cover the cases they covered.

    Returns (problems, info): problems = human-readable findings (audit
    FAILs when non-empty); info = per-source/per-author tables for the
    report's EXTRA payload. Pure: data_dir/now/raw_glob passed in.
    """
    events = {}
    for f in glob.glob(os.path.join(data_dir, "events", "*.json")):
        try:
            ev = json.load(open(f))
        except Exception:
            continue
        eid = ev.get("id") or os.path.splitext(os.path.basename(f))[0]
        try:
            md_len = os.path.getsize(os.path.join(data_dir, "events", eid + ".md"))
        except OSError:
            md_len = 0
        events[eid] = (ev.get("source") or "?", ev.get("published_at") or "", md_len)

    author_of = {}
    if raw_glob:
        for f in glob.glob(raw_glob):
            try:
                lines = open(f, errors="replace")
            except OSError:
                continue
            with lines:
                for line in lines:
                    try:
                        r = json.loads(line)
                    except Exception:
                        continue
                    if r.get("id"):
                        author_of[str(r["id"])] = (r.get("author") or "?").lower()

    cutoff = (now - timedelta(days=window_days)).strftime("%Y-%m-%dT%H")
    per_source = {}   # src -> [decisions, drops, kept_stub_md]
    per_author = {}   # author -> [decisions, drops]
    attributed = 0
    for f in glob.glob(os.path.join(data_dir, "triage", "decisions-*.json")):
        ts = os.path.basename(f)[10:-5]
        try:
            if datetime.strptime(ts, "%Y-%m-%dT%H%M").replace(tzinfo=timezone.utc) \
                    < now - timedelta(days=window_days):
                continue
        except ValueError:
            continue  # decisions-frag2.json and other non-hourly files
        try:
            dec = json.load(open(f)).get("decisions", [])
        except Exception:
            continue
        for d in dec:
            eid = d.get("event_id") or ""
            src = events.get(eid, ("?", "", 0))[0]
            action = d.get("action")
            ps = per_source.setdefault(src, [0, 0, 0])
            ps[0] += 1
            if action == "drop":
                ps[1] += 1
            elif not eid.startswith("rd:") \
                    and events.get(eid, ("", "", 0))[2] < 200:
                # `rd:` Reddit link-post stubs are content-free BY
                # CONSTRUCTION (134-138c of "submitted by /u/… [link]
                # [comments]" boilerplate) and their `source` is
                # domain_of(article_url), so the LINKED host was blamed for
                # Reddit's wrapper — bleepingcomputer.com read as a junk
                # source on stubs whose full article is also ingested with
                # 1500c+ via RSS/Mastodon, and the standing skip policy would
                # have put a high-value outlet on the skip list. They stay in
                # the decision/drop counters above (the route is still
                # audited); only the kept-stub statistic skips them
                # (2026-10-18 owner decision 64afd59af45e, audit Issue 1).
                ps[2] += 1
            raw_id = eid.split(":", 1)[1] if ":" in eid else None
            author = author_of.get(raw_id)
            if author:
                pa = per_author.setdefault(author, [0, 0])
                pa[0] += 1
                attributed += 1
                if action == "drop":
                    pa[1] += 1

    lifetime, recent, first_seen = {}, {}, {}
    flood_cutoff = (now - timedelta(days=flood_days)).strftime("%Y-%m-%d")
    for src, pub, _md in events.values():
        lifetime[src] = lifetime.get(src, 0) + 1
        if pub[:10] >= flood_cutoff:
            recent[src] = recent.get(src, 0) + 1
        day = pub[:10]
        if day and (src not in first_seen or day < first_seen[src]):
            first_seen[src] = day

    problems = []
    for src, (n, drops, stubs) in per_source.items():
        if n >= min_decisions and drops / n >= drop_rate:
            problems.append(f"junk source {src}: {100 * drops // n}% dropped "
                            f"({drops}/{n} decisions, {window_days}d)")
        kept = n - drops
        if kept >= min_kept and stubs / kept >= stub_rate:
            problems.append(f"kept-stub source {src}: {100 * stubs // kept}% of "
                            f"{kept} kept events have <200c content")
    # Age gate on the lifetime-share arm (2026-11-06 owner decision
    # 686570728316, audit Issue 1): a new source's whole lifetime necessarily
    # sits inside the window, so rec/life ~= 100% fires on NEWNESS, not on
    # flooding — infonewscyber.fr (first event 6 days old, 53/53 lifetime in
    # 7d, 70% dropped) FAILed for six consecutive audits while being the only
    # source on 13 French local-breach stories. The share arm now requires a
    # real lifetime: the source's own first event at least 2 * flood_days old.
    # The >= flood_min volume bar and the drop-rate/tag-spam/kept-stub arms are
    # unchanged; a source with no dated event cannot prove its age and is not
    # accused (cannot confirm = not flagged).
    age_gate = (now - timedelta(days=2 * flood_days)).strftime("%Y-%m-%d")
    for src, rec in recent.items():  # flood: decision-independent
        life = lifetime.get(src, 0)
        born = first_seen.get(src, "")
        if (rec >= flood_min and life and rec / life >= flood_share
                and born and born <= age_gate):
            problems.append(f"flood entrant {src}: {rec} events in {flood_days}d "
                            f"= {100 * rec // life}% of lifetime {life}")
    for author, (n, drops) in per_author.items():
        if (n >= min_decisions and attributed
                and n / attributed >= share and drops / n >= share_drop):
            problems.append(f"tag-spam author {author}: {n} decisions "
                            f"({100 * n // attributed}% of attributed window), "
                            f"{100 * drops // n}% dropped")

    def table(stats, has_stub):
        rows = sorted(stats.items(), key=lambda kv: -kv[1][0])[:12]
        out = []
        for key, (n, drops, stubs) in rows:
            row = {"name": key, "decisions": n,
                   "dropped_pct": round(100 * drops / n) if n else 0}
            if has_stub:
                kept = n - drops
                row["kept_stub_pct"] = round(100 * stubs / kept) if kept else 0
            row["events_7d"] = recent.get(key, 0)
            row["lifetime"] = lifetime.get(key, 0)
            out.append(row)
        return out

    info = {
        "window_days": window_days,
        "attributed_decisions": attributed,
        "sources": table(per_source, True),
        "authors": [{"name": a, "decisions": n,
                     "dropped_pct": round(100 * d / n) if n else 0}
                    for a, (n, d) in sorted(per_author.items(),
                                            key=lambda kv: -kv[1][0])[:12]],
    }
    return problems, info


def live_run_for_log(path, proc_root="/proc"):
    """Live-process cross-check for the RUNNING heuristic (2026-10-13).

    True when some process on this host holds the cronman job's run lock
    open: Job.run_guarded() keeps <lock_dir>/<job>.lock open (flock held) for
    the whole run, so an open fd on that file IS a live run of that job. The
    job name is the log directory (logs/<job>/latest.log -> <job>.lock),
    honoring CRONMAN_LOCK_DIR exactly like cronman's lock_file() does.

    Observational only — it READS /proc and never takes the lock itself
    (probing by acquiring flock would race a concurrently starting job into
    a spurious "SKIP: already running"). Missing /proc, other users' fds, or
    an unreadable lock dir all answer False (cannot confirm = not live).
    """
    job = os.path.basename(os.path.dirname(os.path.abspath(path)))
    if not job:
        return False
    lock = os.path.realpath(os.path.join(
        os.environ.get("CRONMAN_LOCK_DIR", "/tmp"), f"{job}.lock"))
    try:
        pids = [p for p in os.listdir(proc_root) if p.isdigit()]
    except OSError:
        return False
    for pid in pids:
        fddir = os.path.join(proc_root, pid, "fd")
        try:
            fds = os.listdir(fddir)
        except OSError:
            continue          # kernel thread / other user / vanished pid
        for fd in fds:
            try:
                if os.path.realpath(os.path.join(fddir, fd)) == lock:
                    return True
            except OSError:
                continue
    return False


def automation_status(path, now, *, stale_hours=24, live_check=None):
    """(state, detail) from a cronman job's latest.log — the run-status leg of
    the automation_runs check.

    The cron schedules the automations directly on this host; the old
    OpenHands automation service API (localhost:8000 + OPENHANDS key) never
    existed here, so the keyless check reported no-api-key and passed
    vacuously for days (2026-10-03 audit, 3rd consecutive day). The job logs
    are the ground truth: the latest terminal line decides — a parened DONE
    ("DONE (publish failed)") or an ABORT is a failure, a bare DONE/SKIP
    completed; a missing log or one silent for > stale_hours is stale (a run
    killed mid-write leaves no terminal line, so a missing one is a failure
    signal too).

    RUNNING (2026-10-13, owner decision 321115dd4f0a): a log that exists,
    was modified within stale_hours, and has no terminal line yet used to
    report MISSING "no terminal line (crashed mid-run?)" — a false positive
    on any healthy in-flight run (would hit cti/hourly/digest mid-flight).
    Now that case reports RUNNING — but ONLY after the live-process
    cross-check confirms a holder of the job's run lock (live_check, default
    live_run_for_log). Fresh log + no live run still reports MISSING (a
    crash inside stale_hours leaves a fresh log too), and a log untouched
    for hours with no terminal line stays MISSING (genuinely crashed).
    Pure except for the live_check probe: path/now passed in, live_check
    injectable for tests.
    """
    if not os.path.exists(path):
        return "MISSING", f"no log at {path}"
    status, ts = None, ""
    try:
        with open(path, errors="replace") as f:
            for line in f:
                if " DONE (" in line or "ABORT" in line:
                    status, ts = "FAILED", line[:20]
                elif " DONE" in line or "SKIP:" in line:
                    status, ts = "COMPLETED", line[:20]
    except OSError as e:
        return "MISSING", f"unreadable {path}: {e}"
    if status is None:
        if live_check is None:
            live_check = live_run_for_log
        try:
            fresh = (now.timestamp() - os.path.getmtime(path)) / 3600 <= stale_hours
        except OSError:
            fresh = False
        if fresh:
            try:
                live = live_check(path)
            except Exception:      # noqa: BLE001 - a probe failure is not liveness
                live = False
            if live:
                return "RUNNING", "in progress, no terminal line yet (live run confirmed)"
            return "MISSING", "no terminal line and no live run (crashed mid-run?)"
        return "MISSING", "no terminal line (crashed mid-run?)"
    try:
        age = now - datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if age > timedelta(hours=stale_hours):
            return "STALE", f"{status.lower()} {ts[:16]} ({age.days}d ago)"
    except ValueError:
        pass
    return status, f"{status.lower()} {ts[:16]}"


def attack_table_drift(techniques_path, snapshot_path):
    """(ok, detail): compare techniques.json against the pinned ATT&CK release.

    2026-12-04 audit Issue 3 (prevention half) / Rec 3, 2026-12-03 Rec 5:
    nothing verified the whitelist against a published ATT&CK release, so a
    retired or invented id (T1503, T1192/T1193/T1194/T1200) could sit in the
    table forever. The pinned ids+names+tactics snapshot is vendored under
    engine/data/attack/ (no runtime fetch); a phantom/retired id, a renamed
    technique or a tactic mismatch is a FAIL with the offending row named.
    """
    try:
        snap = json.load(open(snapshot_path))
        ref = snap.get("techniques") or {}
        rows = (json.load(open(techniques_path)) or {}).get("techniques") or []
    except Exception as e:  # noqa: BLE001 - a broken check must not crash the audit
        return False, f"attack drift: load error ({e})"
    problems = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            problems.append("non-object row")
            continue
        tid = str(row.get("id") or "").strip()
        name = str(row.get("name") or "").strip()
        tactic = str(row.get("tactic") or "").strip()
        if tid in seen:
            problems.append(f"duplicate id {tid}")
        seen.add(tid)
        want = ref.get(tid)
        if not isinstance(want, dict):
            problems.append(f"unpublished id {tid} ({name})")
            continue
        if name != want.get("name"):
            problems.append(f"{tid} name {name!r} != release {want.get('name')!r}")
        if tactic not in (want.get("tactics") or []):
            problems.append(f"{tid} tactic {tactic!r} not in release "
                            f"{want.get('tactics')}")
    prefix = (f"ATT&CK v{snap.get('release', '?')} "
              f"({snap.get('release_date', '?')}): {len(rows)} techniques")
    return (not problems), (prefix + "; " +
                            ("; ".join(problems[:8]) if problems else "no drift"))
