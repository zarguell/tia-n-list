#!/usr/bin/env python3
"""Tia Storyline — incremental cluster + real scoring + analysis trigger.

Consumes data/new-events.json (ids written by ingest.py), merges each new event
into an existing story (URL match, then focused title-CVE match, then specific
token similarity) or creates a new story, recomputes all scores with the real
signal formula, updates the manifest, and emits data/needs-analysis.json for the
hourly LLM pass.

Usage: python3 merge.py
"""
import glob
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from functools import lru_cache

from build_registry import (clean_title, tokens, domain_of,
                            STOP as BR_STOP, CYBER_STOP as BR_CYBER_STOP)
from ingest import reject_mint_slug
from score import (hot_score, SB_DEFAULTS as _SB_DEFAULTS,
                   backfill_score_breakdown, update_peak)
import lifecycle
from store import write_json

ENGINE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ENGINE, "data")
EVENTS = os.path.join(DATA, "events")
STORIES = os.path.join(DATA, "stories")
QUEUE = os.path.join(DATA, "new-events.json")
MANIFEST = os.path.join(DATA, "manifest.json")
ANALYSIS_DIR = os.path.join(DATA, "analysis")
NEEDS = os.path.join(DATA, "needs-analysis.json")
CTI_DIR = os.path.join(DATA, "cti")
# Archived (absorbed) CTI records live OUTSIDE the `cti/*.json` glob — the
# same shape as data/analysis/.rejects/, so every consumer (ssg, cti.py,
# ioc.py, build_registry, the audit) stops seeing them without any change.
CTI_ARCHIVE_DIR = os.path.join(CTI_DIR, ".archive")
HOT_THRESHOLD = 3.3      # analysis-queue gate on the 0-10 scale (was 2.0 on 0-6); deliberately below the display 5.0 for coverage
# Retry instruction for a story the analysis gate already rejected
# (2026-11-30 owner decision 813337214ed0, option (b)): the floor is stated
# explicitly and a shorter second attempt is refused (prose_lint keeps the
# LONGEST attempt, so the shorter rewrite never ships). Values mirror
# prose_lint.SIGNIFICANT_MIN_LEN / SIGNIFICANT_MIN_PARAS.
ANALYSIS_RETRY_FLOOR = (
    "at least 900 characters and at least three paragraphs for a story at "
    "or above SIGNIFICANT_SCORE (engine/prose_lint.py); a shorter second "
    "attempt is refused — rewrite to the floor instead of compressing")
CVE_RE = re.compile(r"CVE-\d{4}-\d{4,7}", re.IGNORECASE)

# Collector channels (x-collector, social-collector) feed events that may
# ATTACH to stories but never MINT them — social amplifies, feeds create.
# Unmatched social events park in social-pending.json and retry every merge
# until a feed-minted story corroborates them or the TTL expires them.
# 2026-09 incident: masto link-posts minted ~1.6k stories/month (2.4x the
# entire Miniflux category), and the triage drops that rejected them left
# ~4.5k zero-event shells in the store.
SOCIAL_PREFIXES = ("masto:", "x:", "bsky:")
PENDING = os.path.join(DATA, "social-pending.json")
SOCIAL_TTL_H = 48


def parse_utc(iso):
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(timezone.utc)


def _load_json_or_default(path, default):
    """Fail-open JSON load: corrupt/empty/unreadable file warns to stderr
    and falls back to default so one bad file can't stall the hourly run."""
    try:
        with open(path) as f:
            return json.load(f)
    except (json.JSONDecodeError, ValueError, OSError) as exc:
        print(f"WARN: skipping corrupt file {path}: {exc}", file=sys.stderr)
        return default


def load_stories():
    out = {}
    for f in glob.glob(os.path.join(STORIES, "*.json")):
        try:
            with open(f) as fh:
                s = json.load(fh)
        except (json.JSONDecodeError, ValueError, OSError) as exc:
            print(f"WARN: skipping corrupt story file {f}: {exc}", file=sys.stderr)
            continue
        out[s["id"]] = s
    return out


def load_events():
    """Merged events (meta + content_md from the .md sidecar) so hot_score's
    content signals actually see article text. See engine/store.py."""
    from store import load_events as _load
    return _load()


def story_event_urls(story):
    urls = set()
    for ref in story.get("events", []):
        e = events.get(ref["event_id"])
        if e and e["url"]:
            urls.add(norm_url(e["url"]))
    return urls


# Tokens that recur in many titles without discriminating the story (template
# boilerplate). A token match must share at least one NON-generic token.
# BR_STOP/BR_CYBER_STOP (build_registry) are the tokenizer-side stop lists;
# the entity dup probe strips them from capitalized-word candidates.
GENERIC = {"cisa", "urges", "immediate", "patching", "patch", "patches", "added",
           "kev", "actively", "critical", "zero", "day", "days", "flaws", "flaw",
           "bugs", "bug", "vulnerability", "vulnerabilities", "advisory",
           "advisories", "warns", "warn", "warning", "alerts", "alert", "exploited",
           "exploit", "exploits", "exploitation", "updated", "update", "updates",
           "fixes", "fixed", "released", "release", "announces", "announced",
           "confirmed", "confirms", "reported", "reports", "details", "detail",
           "analysis", "exposed", "exposes", "targeted", "target", "targets",
           "threat", "threats", "security", "malware", "ransomware", "campaign",
           "campaigns", "attack", "attacks", "attackers", "breach", "breaches",
           "data", "leak", "leaks", "researchers", "research", "company",
           "companies", "users", "user", "organizations", "federal", "states",
           "global", "latest", "major", "massive", "large", "scale", "backdoor",
           "backdoors", "active", "ongoing", "continues", "continued", "steals",
           "steal", "theft", "thefts", "fraud", "phishing", "scam", "scams"}


DATE_STOP = {"january", "february", "march", "april", "may", "june", "july", "august",
             "september", "october", "november", "december", "monday", "tuesday",
             "wednesday", "thursday", "friday", "saturday", "sunday"}
SERIES_RE = re.compile(r"\b[A-Za-z]+[0-9]*-\d{2,6}(?:-\d{2,7})?\b")   # AV26-797, CVE-2026-1234, Storm-0324
# Vendor advisory ids proper (AV26-905) — CVE ids match SERIES_RE too, so the
# catch-all guard below keys on the AV prefix specifically.
AV_CODE_RE = re.compile(r"\bAV\d{2}-\d+\b", re.I)
# "Patches 13 Vulnerabilities" catch-all shape: a roundup headline counting
# vulns. Focused single-advisory disclosures must never absorb into one.
CATCHALL_RE = re.compile(r"\bpatches?\b.{0,20}\b\d+\s+vulnerabilit", re.I)

# URL params that carry feed/campaign tracking, never article identity.
TRACKING_PARAM_RE = re.compile(
    r"(?:utm_[a-z]+|fbclid|gclid|igshid|si|mc_[a-z]+|cmpid|ref|referrer)", re.I)


def norm_url(url):
    """Canonical form for same-article identity. Feed republishing mutates
    URLs (scheme, www., ?utm_source=Mastodon, fragments, trailing slash) and
    the raw-lowercase URL cache missed every variant — 2026-09-16: three
    Oracle CPU events linked cspusep2026.html through utm/proxy variants and
    the 100-point URL identity never fired. Scheme+www lowered, path case
    preserved, tracking params and fragments dropped, trailing slash gone.
    Shared identity key for the story URL cache; never used for display."""
    if not url:
        return ""
    u = url.strip()
    u = re.sub(r"^[a-z][a-z0-9+.-]*://", "", u, flags=re.I)      # scheme
    host, _, path = u.partition("/")
    host = re.sub(r"^www\.", "", host.lower())
    path = path.split("#", 1)[0]
    if "?" in path:
        base, q = path.split("?", 1)
        keep = [p for p in q.split("&")
                if p and not TRACKING_PARAM_RE.fullmatch(p.split("=", 1)[0])]
        path = base + ("?" + "&".join(keep) if keep else "")
    return (host + "/" + path).rstrip("/") or host

# Threat actors that anchor "same actor, many victims" claim series. A title
# token matches after stripping a leading "the" ("TheGentlemen" == "The
# Gentlemen" == "Gentlemen"). Tokens <4 chars never survive tokens() (e.g. INC
# Ransom's "inc") and common words ("play", "storm", "hive") are safe because
# _is_claim() must pass on BOTH titles before the actor path fires. Add new
# actors here (token form, lowercase); the claim gate keeps the list honest.
ACTOR_TOKENS = frozenset("""
    gentlemen clop storm shinyhunters deadlock aeternum qilin lockbit blackbasta
    akira ransomhub hunters blackcat alphv lynx medusa 8base play noescape funksec
    killsec darkvault mosey bashe handala gunra intelbroker rhysida ciphbit
    karakurt monti spacecobra hive vice cuba abyss ransomhouse majinahanashi
    threeam wazawaza
""".split())
# "this is a ransomware/breach claim" signal (order-independent, either side)
RANSOM_SIGNAL_RE = re.compile(
    r"\b(ransomware|ransom|extortion|locker|data\s+breach|breach|leak|exfiltrat|"
    r"stolen\s+data|brick)\b", re.I)
CLAIM_VERB_RE = re.compile(
    r"\b(attack(s|ed)?|target(s|ed)?|hit(s)?|strike(s|n)?|claim(s|ed)?|"
    r"compromise(s|d)?|victim(s)?|leak(s|ed)?|encrypt(s|ed)?|demand(s)?|"
    r"hack(s|ed|ing)?|breach(es|ed)?|disrupt(s|ed)?|extort(s|ed)?)\b", re.I)
ACTOR_WINDOW_DAYS = 14      # merge same-actor claims only into an ACTIVE series

# ── campaign aliases (2026-11-16 audit Issue 4 / Rec 4, owner decision
# 16a609e24bf1). Two vendors named the same GitHub CI-secret-stealer operation
# ("GhostAction" / "wfx-loot"), so the store minted a dozen fragments and the
# digest kept demoting "re-reports" of a story it could not see as one. The
# identity is DATA, not an if/elif in the engine: add a campaign here (canonical
# + its aliases) and both the entity probe and score.py canonicalize it.
CAMPAIGN_ALIASES_PATH = os.path.join(ENGINE, "campaign_aliases.json")
CONFIRMED_CAMPAIGN_MERGES_PATH = os.path.join(
    ENGINE, "confirmed_campaign_merges.json")


def load_campaign_aliases(path=None):
    """phrase -> canonical campaign token, from campaign_aliases.json.

    A phrase is normalized to space-separated lowercase alnum words, so
    'wfx-loot', 'wfx loot' and 'WFX Loot' are one key. Fail-open: a missing or
    corrupt table disables aliasing rather than stalling the hourly pass.
    Cached per path: score.py asks for this on every event of every story.
    """
    return _load_campaign_aliases(path or CAMPAIGN_ALIASES_PATH)


@lru_cache(maxsize=8)
def _load_campaign_aliases(path):
    raw = _load_json_or_default(path, {})
    out = {}
    if not isinstance(raw, dict):
        return out
    for entry in raw.get("campaigns", []):
        if not isinstance(entry, dict):
            continue
        canonical = " ".join(re.findall(
            r"[a-z0-9]+", str(entry.get("canonical") or "").lower()))
        if not canonical:
            continue
        canon_token = canonical.replace(" ", "-")
        for name in [canonical] + [str(x) for x in (entry.get("aliases") or [])]:
            phrase = " ".join(re.findall(r"[a-z0-9]+", name.lower()))
            if phrase:
                out[phrase] = canon_token
    return out


def campaign_tokens(text, aliases=None):
    """Canonical campaign tokens NAMED in RAW title/body text (phrase-aware).

    Callers MUST pass raw text: matching single tokens of a discriminator set
    would fold unrelated headlines ('class action', 'Ghost CMS', 'GitHub
    Action RCE') into the campaign via the 'action'/'ghost' alias words.
    """
    aliases = load_campaign_aliases() if aliases is None else aliases
    words = " ".join(re.findall(r"[a-z0-9]+", (text or "").lower()))
    out = set()
    for phrase, canonical in aliases.items():
        pattern = re.escape(phrase).replace("\\ ", r"[\s-]+")
        if re.search(r"(?<![a-z0-9])" + pattern + r"(?![a-z0-9])", words):
            out.add(canonical)
    return out


def _norm_tokens(title, minlen=4):
    t = title.lower()
    t = re.sub(r"https?://\S+", "", t)         # strip URLs (junk tokens)
    t = re.sub(r"\b\d{4}\b", "", t)            # strip years (2026 shared everywhere)
    t = re.sub(r"\bnon-", "non", t)            # non-mobile != mobile
    t = re.sub(r"\bun-", "un", t)
    t = re.sub(r"\bde-", "de", t)
    return tokens(t, minlen)


def _series_codes(title):
    return {m.group(0).upper() for m in SERIES_RE.finditer(title)}


# Title-verb filler that inflates similarity between unrelated headlines
# ("X Lets Attackers Gain..." vs "Y Lets Hackers Gain..."). Not story signal.
# Shared by merge-adjacent consumers (repair_dedupe, audit duplicate suspects).
FILLER = {"lets", "let", "gain", "gains", "using", "use", "used", "new", "via",
          "could", "can", "from", "into", "your", "you", "their", "its", "how",
          "why", "what", "before", "after", "amid"}


def title_discriminators(title, minlen=4):
    """Meaningful title tokens: [REDACTED], generic/boilerplate/filler-stripped.

    `minlen` defaults to the 4-char floor every dedup/merge consumer relies on
    (widening it would change duplicate_suspects/entity_dup recall). 3 is for
    score.py's coherence test only, which needs 3-char product names (PHP,
    RCE) — see score.ECHO_TOKEN_MIN.
    """
    return _norm_tokens(title, minlen) - GENERIC - DATE_STOP - FILLER


def title_jaccard(a, b):
    """Discriminator-token Jaccard similarity of two titles (0..1)."""
    A = title_discriminators(a or "")
    B = title_discriminators(b or "")
    if not A or not B:
        return 0.0
    return len(A & B) / len(A | B)


def distinct_series_codes(a, b):
    """Both titles carry advisory/vuln series codes (AV26-815, CVE-2026-19598)
    and none are shared -> different advisories, never merge (guards dedup
    suspects and repair merges against truncated-slug collisions)."""
    ca, cb = _series_codes(a or ""), _series_codes(b or "")
    return bool(ca and cb and not (ca & cb))


MONTH_PERIOD_RE = re.compile(
    r"\b(january|february|april|june|july|august|september|october|november|"
    r"december|q[1-4]|h1|h2|week[- ]?\d+)\b", re.I)
WEEK_N_RE = re.compile(r"week[- ]?(\d+)", re.I)


def period_tokens(title):
    """Report-period tokens in a title: month names, quarters, halves, and
    explicit week-N markers. 'march' and 'may' are excluded — verb-ambiguous
    ('the march of ransomware', 'actors may abuse') would misfire."""
    return {m.group(0).lower() for m in MONTH_PERIOD_RE.finditer(title or "")}


def distinct_periods(a, b):
    """Both titles name a report period and none are shared -> different
    installments of the same recurring series (ASEC monthly reports, DFIR
    week-N series), never one story.

    2026-10-03 (2nd day): title_discriminators strips month tokens, so
    'ASEC ... July 2026' vs 'ASEC ... August 2026' scored jaccard 1.0 and the
    duplicate-suspects probe flagged the pair; the auditor dismissed it as a
    month-token artifact both days. Period tokens are the exception to that
    stripping: when present on BOTH sides they discriminate, exactly like
    distinct_series_codes.

    Week numbers discriminate even when the coarser period is shared
    (2026-10-17 owner decision 84991a8ec82c): 'Ransom & Dark Web Week 3,
    October 2026' vs '... Week 2, October 2026' share 'october', so the
    set-disjoint test above passes them — but different week numbers of one
    recurring series are different installments, never one story."""
    pa, pb = period_tokens(a), period_tokens(b)
    if pa and pb and not (pa & pb):
        return True
    wa = {m.group(1) for m in WEEK_N_RE.finditer(a or "")}
    wb = {m.group(1) for m in WEEK_N_RE.finditer(b or "")}
    return bool(wa and wb and not (wa & wb))


# ── entity-based duplicate probe + score-0 backlog sweep (2026-10-20 owner
# decision eda9f1100d5d, audit Issue 3 / Recs 2 & 3). The title-jaccard probe
# (audit_checks.duplicate_suspects, floor 0.5) cannot see reworded headlines:
# the live residual pairs OpenCode (jaccard 0.17–0.25), AOMEI, Ahold Delhaize
# and NightmareStresser are real duplicates it misses. entity_dup_suspects
# surfaces them REPORT-ONLY for the daily adjudication; sweep_score0_merges
# drains the score-0.0 backlog (Trezor / BambooToken / NightmareStresser)
# through the same mechanical merge path repair_dedupe uses. Neither runs in
# the hourly pipeline.

# Entity candidates come in two strengths. STRONG: internal-capital compounds
# and acronyms (NightmareStresser, BambooToken, AOMEI, API) — real incident
# identity in any headline case — plus every capitalized word in a
# SENTENCE-CASE headline, where capitalization marks proper nouns only
# ("Ahold Delhaize discloses...", "Trezor: 347,000 users targeted...").
# LOOSE: every capitalized word — title-case headlines ("Ahold Delhaize
# Pulls E-Commerce Systems Offline...") capitalize phrasing too, so their
# plain-capitalized words are phrasing, not entities. A pair shares an entity
# only on a word that is capitalized on BOTH sides and STRONG on at least
# one: the Ahold pair matches on the sentence-case side's proper nouns, while
# two title-case headlines sharing only "Authentication Bypass" never match.
_ENTITY_WORD_RE = re.compile(r"[A-Za-z0-9]+")

# Day ordinals that differ across both titles ("October 5th" vs "7th",
# "week ending October 18th" vs "11th") mark different installments of a
# recurring series — the daily-podcast/weekly-newsletter class the auditor
# keeps dismissing. Probe-local twin of merge.distinct_periods' logic, which
# only sees month/week tokens and not day-of-month ones.
_DAY_ORDINAL_RE = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)\b", re.I)

# Acronyms/words that survive the capitalization rules but are metric,
# protocol, technique or ecosystem vocabulary — never incident identity.
# 'Eclipse Jetty: 82 CVEs, 92% unpatched' would otherwise pair unrelated
# advisories on 'cves'; two stories sharing only 'Linux' (or 'Google') are
# two different stories. Products (NightmareStresser, AOMEI, Drupal) and
# victims (Ahold Delhaize) stay.
ENTITY_BOILERPLATE = frozenset("""
    cve cves cvss kev ioc iocs poc rce ddos dos tls ssl vpn mfa llm ssh av
    linux windows android apple google microsoft macos ios
    group post blog info full supply chain
""".split())


def _entity_tokens(title, extra_stop=frozenset()):
    """(strong, loose) entity candidate sets for a headline (entity dup probe).

    Capitalized words of the ORIGINAL title (len >= 3, hyphen-adjacent
    fragments excluded — same shape rule as audit_checks._distinctive_entities),
    lowercased, boilerplate-stripped (STOP/CYBER_STOP/GENERIC/DATE_STOP/
    FILLER + ENTITY_BOILERPLATE + the caller's `extra_stop`, the probe's
    SUSPECT_GENERIC). See the strength comments above `_ENTITY_WORD_RE`.

    Unlike tokens() there is NO length-4 floor: 'API' survives, and that
    shared token is what lifts the reworded OpenCode pair ('...API keys...'
    vs 'API Key Breach Response Guidance') to the 2-distinctive-token bar."""
    strong, loose = set(), set()
    t = title or ""
    stop = (BR_STOP | BR_CYBER_STOP | GENERIC | DATE_STOP | FILLER
            | ENTITY_BOILERPLATE | extra_stop)
    words = _ENTITY_WORD_RE.findall(t)
    alpha = [w for w in words if w.isalpha() and len(w) >= 3]
    sentence_case = bool(alpha) and (
        sum(1 for w in alpha if w[0].isupper()) / len(alpha)) <= 0.5
    for m in _ENTITY_WORD_RE.finditer(t):
        w = m.group(0)
        if len(w) < 3:
            continue
        s, e = m.span()
        if (s > 0 and t[s - 1] == "-") or (e < len(t) and t[e] == "-"):
            continue                     # hyphen-compound fragment: phrasing
        if not w[0].isupper():
            continue
        lw = w.lower()
        if lw in stop:
            continue
        loose.add(lw)
        if (w[0].isupper() and any(c.isupper() for c in w[1:])) or w.isupper() \
                or sentence_case:
            strong.add(lw)
    return strong, loose


# Entity-duplicate ADJUDICATION caps (2026-10-25 audit Issue 8 / Rec 8, owner
# card 430f34b79179). Both bound only the RETURNED list: the O(pool^2)
# comparison runs to completion either way — measured 21-22s over an 11,043
# story store with 461 qualifying pairs (2026-11-20), identical at max_out=10
# and max_out=None — so the wider audit cap costs no wall time. At the legacy
# 10, genuine duplicates queued up behind each other on the 11k store (the
# Ukraine/Graylog pair and the four ConnectWise/ARTEX rows kept reappearing
# while newer pairs took the slots), so the daily audit runs the probe at
# AUDIT_ENTITY_DUP_CAP and publishes the true backlog size via `stats`
# ("top N of M") instead of presenting the cap as an untracked sample.
ENTITY_DUP_CAP = 10
AUDIT_ENTITY_DUP_CAP = 25


# Confidence PRIORITY on the same report-only table (2026-12-12 audit Issue 2
# / Rec 3, owner decision 7f51b4f40b1e). This is NOT a merge licence and NOT a
# jaccard floor: Woolworths (0.22), Chaos (0.15-0.20) and PhantomPulse (0.22)
# are all below 0.25 and must still be flagged. A pair is `high_confidence`
# only when (a) it has an identity anchor — a shared CVE, a canonical campaign
# alias, or a shared named actor/victim/product (`shared_ent`, the probe's
# entity anchor) — AND (b) both stories' EVENTS independently corroborate one
# incident: the same URL, the same numeric figure, or the same named figure
# (researcher/organization/actor/place) beyond words already in the two
# headlines. CISA's re-report of the JetBrains CVE shares the CVE but adds a
# new KEV development, so its events carry no such corroboration and it stays
# `advisory`. The event store is loaded lazily, once, and tests inject their
# own `events` dict; a missing event contributes no evidence, never a crash.
HIGH_CONF_EVIDENCE_NOISE = frozenset("""
    mastodon https http via amp article link post posts news blog read more
    source sources gbhackers globally trusted platform securityweek
    bleepingcomputer therecord thehackernews darkreading scmagazine
    helpnetsecurity cybersecuritynews
""".split())

# Generic single entities named by the 2026-12-17 audit (Rec 4, owner
# decision 0ea96d71d3d4): signal / samsung / server / airlines / hong kong
# were the only shared entities on 22 of the 25 surfaced advisory pairs.
# They are probe-identity NOISE for the surfacing floor only — the shared
# entity reported in each pair and the confidence labelling stay unchanged.
GENERIC_SINGLE_ENTITY = frozenset("""
    signal samsung server servers airline airlines hong kong
""".split())
_DUP_FIGURE_RE = re.compile(
    r"\b\d+(?:[.,]\d+)?\s*(?:million|billion|thousand|m|bn|percent|%|"
    r"victims?|customers?|records?|arrests?|arrested|sites?|servers?|users?|"
    r"companies|organizations|GB|TB)\b", re.I)


def _event_confidence_evidence(story, events, extra_stop):
    """(urls, figures, named figures) from a story's merged events."""
    urls, figures, names = set(), set(), set()
    for ref in story.get("events") or []:
        ev = events.get(ref.get("event_id")) if isinstance(ref, dict) else None
        if not isinstance(ev, dict):
            continue
        url = norm_url(ev.get("url") or "")
        if url:
            urls.add(url)
        text = (ev.get("title") or "") + " " + (ev.get("content_md") or "")
        for match in _DUP_FIGURE_RE.finditer(text):
            figures.add(re.sub(r"\s+", " ", match.group(0).lower()))
        strong, loose = _entity_tokens(text, extra_stop)
        names |= strong | loose
    return urls, figures, names


def _pair_confidence(shared_ent, shared_campaign, cves_a, cves_b,
                     evidence_a, evidence_b, headline_entities):
    """Return (confidence, evidence) for one surfaced pair. See the note
    above HIGH_CONF_EVIDENCE_NOISE: the anchor plus event corroboration."""
    if not ((cves_a & cves_b) or shared_campaign or shared_ent):
        return "advisory", []
    urls = evidence_a[0] & evidence_b[0]
    figures = evidence_a[1] & evidence_b[1]
    names = (evidence_a[2] & evidence_b[2]) - headline_entities
    evidence = []
    if urls:
        evidence.append("shared_event_urls")
    if figures:
        evidence.append("shared_figures")
    if names:
        evidence.append("shared_named_figures")
    return ("high_confidence" if evidence else "advisory"), evidence


def entity_dup_suspects(stories, now, *, exclude=None, exclusions=None,
                        max_out=ENTITY_DUP_CAP, max_age_days=45,
                        window_days=10, stats=None, events=None):
    """Entity-based near-duplicate LIVE story pairs, REPORT-ONLY (2026-10-20
    owner decision eda9f1100d5d, audit Issue 3 / Rec 2): the pairs the
    title-jaccard probe (duplicate_suspects, floor 0.5) cannot see because the
    headlines were reworded past it. It NEVER merges anything.

    `max_out` is an ADJUDICATION cap, not a scan cap (2026-10-25 audit Issue 8
    / Rec 8, owner card 430f34b79179): the O(pool^2) scan runs to completion
    either way — measured 21-22s over an 11,043-story store with 461
    qualifying pairs (2026-11-20), so raising it costs no wall time — it only
    bounds how many pairs the audit section has to adjudicate. The daily audit
    runs it at AUDIT_ENTITY_DUP_CAP (25, not this default 10) so genuine
    duplicates stop queuing behind each other, and passes `stats`
    to publish the true qualifying count (the section can then report
    "top N of M" instead of presenting the cap as a sample of unknown depth).

    A pair surfaces only when ALL hold (the audit's Rec 2 predicate):
      - both stories LIVE (not merged_into, have events) and recently active
        (last_seen within max_age_days — the duplicate_suspects pool),
      - they share a victim/actor entity: a named entity both headlines
        capitalize (_entity_tokens) or a known threat-actor token
        (ACTOR_TOKENS, leading-'the' normalized),
      - >= 2 shared DISTINCTIVE title tokens — non-generic (the same
        SUSPECT_GENERIC strip duplicate_suspects applies), counting
        discriminator tokens AND shared named entities (tokens() drops
        sub-4-char words like 'api', so the entity set is what lets the
        reworded OpenCode pair reach the bar),
      - first_seen within `window_days` of each other (the audit's ~10 days),
        EXCEPT when both titles name the same aliased campaign (the alias is
        a durable identity, so a 2025 GhostAction story and a 2026 wfx-loot
        re-report are still one pair); that alias also satisfies the
        distinctive-token bar on its own,
      - NOT distinct CVE sets: both empty or intersecting. Pairs where BOTH
        sides carry disjoint CVE sets are different disclosures, exonerated;
      - distinct advisory/series codes or disjoint report periods exonerate
        (the same recurring-series guards duplicate_suspects applies).

    `exclude` is the set of already-surfaced pair keys (frozenset of the two
    story ids) — audit.py passes the title probe's output so the adjudication
    section shows each pair once. Shared-event pairs keep surfacing via
    duplicate_suspects exactly as today.

    `exclusions` is the adjudicated-dismissal set (load_sweep_exclusions):
    a pair an earlier audit read and rejected is settled, so it must not be
    re-reported every day (2026-11-01 audit: six pairs dismissed on 10-21,
    10-25, 10-26, 10-31 were still in today's list because this probe
    ignored the file the sweep honors).

    Every surfaced pair carries `confidence` (`high_confidence` or `advisory`)
    plus the evidence keys that made it high. `events` is an optional injected
    event dict for offline fixtures; production callers read the merged event
    store lazily. Confidence NEVER changes the predicate, cap, stats or merge
    behaviour — it only lets audit.py promote corroborated pairs into the
    title-probe adjudication payload."""
    from audit_checks import SUSPECT_GENERIC   # lazy: audit_checks imports merge
    generic_stop = GENERIC | SUSPECT_GENERIC
    evidence_stop = (generic_stop | ENTITY_BOILERPLATE | BR_STOP
                     | BR_CYBER_STOP | HIGH_CONF_EVIDENCE_NOISE)
    aliases = load_campaign_aliases()
    settled = exclusions or frozenset()
    cutoff = (now - timedelta(days=max_age_days)).strftime("%Y-%m-%dT%H:%M:%S")
    pool = sorted((s for s in stories.values()
                   if not s.get("merged_into") and s.get("events")
                   and s.get("last_seen", "") >= cutoff),
                  key=lambda s: s["id"])
    titles = [s.get("title", "") for s in pool]
    # Campaign aliases are identity, not phrasing: 'wfx-loot' and
    # 'GhostAction' contribute the SAME discriminator, so a long-running
    # campaign's re-reports can clear the 2-distinctive-token bar.
    campaigns = [campaign_tokens(t, aliases) for t in titles]
    disc = [title_discriminators(t) | campaigns[k] for k, t in enumerate(titles)]
    ents = [_entity_tokens(t, generic_stop) for t in titles]
    strong = [e[0] for e in ents]
    loose = [e[1] for e in ents]
    story_cves = [{str(c).upper() for c in (s.get("cves") or [])}
                  for s in pool]
    out = []
    event_store = None
    evidence_cache = {}
    for i in range(len(pool)):
        for j in range(i + 1, len(pool)):
            pair = frozenset((pool[i]["id"], pool[j]["id"]))
            if exclude and pair in exclude:
                continue
            if pair in settled:
                continue
            actor = ((_actor_norm(disc[i]) & ACTOR_TOKENS)
                     & (_actor_norm(disc[j]) & ACTOR_TOKENS))
            # shared victim/actor entity: capitalized on BOTH sides, strong
            # (acronym/compound or sentence-case proper noun) on at least one
            shared_ent = ((strong[i] & loose[j]) | (loose[i] & strong[j]))
            shared_ent = (shared_ent | actor)
            # Same campaign under two vendor names: a durable identity anchor
            # (the 2026-11-16 GhostAction/wfx-loot finding). A campaign can be
            # re-reported months apart, so the 10-day first_seen window does
            # NOT exonerate an alias-matched pair; max_age_days still bounds
            # the scan.
            shared_campaign = campaigns[i] & campaigns[j]
            shared_ent |= shared_campaign
            if not shared_ent:
                continue
            oi = set(_DAY_ORDINAL_RE.findall(titles[i]))
            oj = set(_DAY_ORDINAL_RE.findall(titles[j]))
            if oi and oj and not (oi & oj):
                continue              # recurring series, different installments
            shared_tok = (disc[i] & disc[j]) - SUSPECT_GENERIC
            # 2026-12-17 audit Rec 4 (owner decision 0ea96d71d3d4): a pair
            # WITHOUT a shared campaign alias needs 3 distinctive shared
            # tokens, not 2, plus one shared entity outside SUSPECT_GENERIC
            # / HIGH_CONF_EVIDENCE_NOISE (and the audit's generic single
            # entities above). A named entity counts once as a shared
            # discriminator AND once as the identity anchor, so the genuine
            # low-jaccard fixtures still clear the bar while a pair whose
            # only anchor is 'signal' / 'samsung' / 'server' / 'airlines' /
            # 'hong kong' does not.
            noise = (SUSPECT_GENERIC | HIGH_CONF_EVIDENCE_NOISE
                     | GENERIC_SINGLE_ENTITY)
            distinctive_ent = shared_ent - noise
            distinctive = (shared_tok | shared_ent) - noise
            # A named campaign is itself the identity: 'GhostAction Returns'
            # and 'wfx-loot: CI stealer' may share only that alias token.
            if not shared_campaign and (
                    len(shared_tok - noise) + len(distinctive) < 3
                    or not distinctive_ent):
                continue
            ci, cj = story_cves[i], story_cves[j]
            if ci and cj and not (ci & cj):
                continue              # both sides carry disjoint CVE sets
            ta, tb = titles[i], titles[j]
            if distinct_series_codes(ta, tb) or distinct_periods(ta, tb):
                continue
            try:
                gap = abs((parse_utc(pool[i]["first_seen"])
                           - parse_utc(pool[j]["first_seen"])).days)
            except (KeyError, ValueError, TypeError):
                continue
            if gap > window_days and not shared_campaign:
                continue
            inter = len(disc[i] & disc[j])
            jj = inter / len(disc[i] | disc[j]) if (disc[i] | disc[j]) else 0.0
            newest = max(pool[i]["first_seen"], pool[j]["first_seen"])
            # Confidence is derived only for pairs that SURFACE. The event
            # store is read once per invocation (warm cache ~0.4 s) and only
            # when at least one pair qualifies; injected fixtures stay offline.
            if events is None:
                if event_store is None:
                    event_store = load_events()
                source_events = event_store
            else:
                source_events = events
            for k in (i, j):
                if k not in evidence_cache:
                    evidence_cache[k] = _event_confidence_evidence(
                        pool[k], source_events, evidence_stop)
            ent_i = _entity_tokens(ta, evidence_stop)
            ent_j = _entity_tokens(tb, evidence_stop)
            headline_entities = ent_i[0] | ent_i[1] | ent_j[0] | ent_j[1]
            confidence, confidence_evidence = _pair_confidence(
                shared_ent, shared_campaign, ci, cj,
                evidence_cache[i], evidence_cache[j], headline_entities)
            out.append({"a": pool[i]["id"], "b": pool[j]["id"],
                        "jaccard": round(jj, 2),
                        "title_a": ta[:70], "title_b": tb[:70],
                        "shared_entities": sorted(shared_ent),
                        "shared_campaigns": sorted(shared_campaign),
                        "shared_tokens": len(shared_tok),
                        "first_seen_gap_days": gap,
                        "newest_first_seen": newest,
                        "confidence": confidence,
                        "confidence_evidence": confidence_evidence})
    # Newest pair first: the probe exists to catch reworded duplicates BEFORE
    # the digest links them, so today's pairs outrank the deep backlog (which
    # the score-0 sweep and the daily merge budget drain over time). Entity
    # count breaks ties (stronger identity anchor first), then jaccard.
    out.sort(key=lambda x: (x["newest_first_seen"],
                            -len(x["shared_entities"]),
                            -x["jaccard"], x["a"], x["b"]), reverse=True)
    qualifying = len(out)
    kept = out if max_out is None else out[:max_out]
    if stats is not None:
        # TRUE backlog size, so the audit section can report "top N of M"
        # rather than presenting the cap as a sample of unknown depth.
        stats.clear()
        stats.update({"qualifying": qualifying, "returned": len(kept),
                      "capped": len(kept) < qualifying,
                      "store_pool": len(pool), "max_out": max_out,
                      "max_age_days": max_age_days,
                      "window_days": window_days})
    return kept


# ── score-0 duplicate backlog sweep (2026-10-20 owner decision eda9f1100d5d,
# audit Rec 3). Trezor (3 live stories), BambooToken (3) and NightmareStresser
# (2) are all score 0.0, flagged by the probe on consecutive days, never
# merged because the human 2-merge/day budget goes to visible pairs. The
# sweep auto-merges ONLY predicate-meeting pairs, is capped per invocation
# and idempotent; the daily audit invokes it before adjudication. The hourly
# pipeline NEVER does.
SCORE0_SWEEP_CAP = 10
SCORE0_SWEEP_MAX_AGE_DAYS = 45

# Digest-reference scan: markdown slate links (](stories/<slug>/)) in the
# published .md, plus the .json sidecars' `stories` (the linked slate) and
# `overrides[].slug` (the digest agent's promote/demote edits). Anything the
# digest machinery ever touched is off-limits to an unattended merge.
DIGEST_LINK_RE = re.compile(r"stories/([a-z0-9-]+)/")


def digest_referenced_slugs(digest_dir=None):
    """Every story slug any published digest references (md links + json
    slate/overrides). Missing/corrupt sidecars contribute nothing."""
    digest_dir = digest_dir or os.path.join(DATA, "digests")
    out = set()
    for f in glob.glob(os.path.join(digest_dir, "*.md")):
        try:
            with open(f) as fh:
                out |= set(DIGEST_LINK_RE.findall(fh.read()))
        except OSError:
            continue
    for f in glob.glob(os.path.join(digest_dir, "*.json")):
        d = _load_json_or_default(f, {})
        if not isinstance(d, dict):
            continue
        out |= {str(x) for x in d.get("stories", []) if isinstance(x, str)}
        out |= {str(o["slug"]) for o in d.get("overrides", [])
                if isinstance(o, dict) and o.get("slug")}
    return out


def load_sweep_exclusions(path=None):
    """Pair exclusions the unattended score-0 sweep must honor (set of
    frozenset slugs).

    Committed code-side (engine/sweep_exclusions.json), so it survives data
    churn: each entry is a pair a daily audit DISMISSED — e.g. the DDoSia
    witha.name host-list releases are successive installments of one actor
    feed, not one story. Without this, an unattended sweep re-litigates the
    auditor's adjudication and merges what a human rejected three times.
    The audit followup appends on each new dismissal, so dismissals become
    durable automatically. Missing/corrupt file = no exclusions.
    """
    path = path or os.path.join(ENGINE, "sweep_exclusions.json")
    raw = _load_json_or_default(path, [])
    out = set()
    for x in raw if isinstance(raw, list) else []:
        if isinstance(x, dict) and x.get("a") and x.get("b"):
            out.add(frozenset((str(x["a"]), str(x["b"]))))
    return out


def score0_sweep_candidates(stories, *, analysis_dir=None, digest_dir=None,
                            max_age_days=SCORE0_SWEEP_MAX_AGE_DAYS, now=None,
                            exclusions=None):
    """Score-0.0 duplicate pairs meeting EVERY sweep predicate, merge-ready.

    Pool: LIVE stories (not merged_into, have events) whose current score is
    0.0 and whose last_seen is recent (bounded scan, same 45-day window as
    duplicate_suspects). A pair is a candidate only when title jaccard >= 0.5,
    NEITHER side has an analysis file (data/analysis/<id>.md), NEITHER is
    referenced by any published digest (see digest_referenced_slugs), the CVE
    sets are not distinct (both empty or intersecting), BOTH sides share a
    victim/actor entity anchor (the entity probe's strong/loose token sets or
    a known actor token — without it, unrelated victims collide on
    boilerplate at exactly the 0.5 floor: the DDoSia host-list releases,
    Adapthealth-vs-Ampath), the recurring-series guards (distinct series
    codes / report periods / slug advisory ids) do not fire, and >= 2 shared
    distinctive (non-generic) tokens overlap. Returns [{a, b, jaccard}]
    sorted by (-jaccard, a, b).
    """
    from audit_checks import SUSPECT_GENERIC   # lazy: audit_checks imports merge
    now = now or datetime.now(timezone.utc)
    if exclusions is None:
        exclusions = load_sweep_exclusions()
    cutoff = (now - timedelta(days=max_age_days)).strftime("%Y-%m-%dT%H:%M:%S")
    analysis_dir = analysis_dir or ANALYSIS_DIR
    referenced = digest_referenced_slugs(digest_dir)
    pool = []
    for s in stories.values():
        if s.get("merged_into") or not s.get("events"):
            continue
        if float(s.get("score") or 0.0) != 0.0:
            continue
        if s.get("last_seen", "") < cutoff:
            continue
        if s["id"] in referenced:
            continue
        if os.path.exists(os.path.join(analysis_dir, s["id"] + ".md")):
            continue
        pool.append(s)
    pool.sort(key=lambda s: s["id"])
    titles = [s.get("title", "") for s in pool]
    disc = [title_discriminators(t) for t in titles]
    ents = [_entity_tokens(t, GENERIC | SUSPECT_GENERIC) for t in titles]
    cves = [{str(c).upper() for c in (s.get("cves") or [])} for s in pool]
    out = []
    for i in range(len(pool)):
        for j in range(i + 1, len(pool)):
            inter = len(disc[i] & disc[j])
            union = len(disc[i] | disc[j])
            jj = inter / union if union else 0.0
            if jj < 0.5:
                continue
            if not ((ents[i][0] & ents[j][1]) or (ents[i][1] & ents[j][0])) \
                    and not ((_actor_norm(disc[i]) & ACTOR_TOKENS)
                             & (_actor_norm(disc[j]) & ACTOR_TOKENS)):
                continue              # no shared victim/actor entity anchor
            if (cves[i] | cves[j]) and not (cves[i] & cves[j]):
                continue              # distinct CVE sets: different disclosures
            ta, tb = titles[i], titles[j]
            if distinct_series_codes(ta, tb) or distinct_periods(ta, tb) \
                    or distinct_advisory_ids(pool[i]["id"], pool[j]["id"]):
                continue
            if len((disc[i] & disc[j]) - SUSPECT_GENERIC) < 2:
                continue              # boilerplate-only overlap, no real signal
            if frozenset((pool[i]["id"], pool[j]["id"])) in exclusions:
                continue              # audit-dismissed pair (sweep_exclusions)
            out.append({"a": pool[i]["id"], "b": pool[j]["id"],
                        "jaccard": round(jj, 2)})
    out.sort(key=lambda x: (-x["jaccard"], x["a"], x["b"]))
    return out


def absorb_cti_on_merge(stories, frm, into, *, cti_dir=None,
                        archive_dir=None, log=None):
    """Absorb the merged-away story's CTI record into the canonical's
    (2026-10-21 audit Rec 2 second half / owner decision 0c60f8480897).

    A story merge moves the events and marks the loser shell, but a CTI
    record is a SEPARATE authored artefact: after the merge both records
    still render (/cti/<slug>/ each) and both are listed as cases for the
    same techniques, for one incident.

    The naive fix — repointing the loser's story_id at the canonical — is
    UNSAFE: cti.load_records() keys records by story_id, so two records under
    one key collapse nondeterministically (glob order decides, and the
    10-reference record can lose to the 3-reference one).

    So the helper acts only when BOTH stories own a record:
      - the canonical (INTO) record keeps its story_id/title/actors/malware/
        campaigns/cves/attack/victim_sectors/geography (and detections), and
        its `references` are UNIONed with the loser's, deduped by URL in
        canonical-first order (the canonical's evidence leads, nothing the
        loser contributed is dropped);
      - the loser (FROM) record is ARCHIVED — moved to cti/.archive/ — never
        deleted and never left under cti/*.json, so the history is preserved
        while exactly one case page survives for the incident. Every consumer
        globs cti/*.json (non-recursive), so the archive is invisible to the
        build without any change (same shape as data/analysis/.rejects/).

    One-sided ownership is deliberately left alone (status quo): retiring a
    lone record would take down a live /cti/<slug>/ page, which is a policy
    decision this card does not make. Returns a log line, or None.
    """
    cti_dir = cti_dir or CTI_DIR
    archive_dir = archive_dir or os.path.join(cti_dir, ".archive")
    if frm == into:
        return None
    loser_path = os.path.join(cti_dir, f"{frm}.json")
    canon_path = os.path.join(cti_dir, f"{into}.json")
    if not (os.path.exists(loser_path) and os.path.exists(canon_path)):
        return None                   # neither side, or one-sided: no-op
    try:
        loser = json.load(open(loser_path))
        canon = json.load(open(canon_path))
    except Exception as e:            # corrupt record: never block the merge
        print(f"  WARN: cti absorb {frm} -> {into} skipped: {e}")
        return None
    if not isinstance(loser, dict) or not isinstance(canon, dict):
        return None
    refs, seen = [], set()
    for u in list(canon.get("references") or []) + list(loser.get("references") or []):
        if not isinstance(u, str) or u in seen:
            continue
        seen.add(u)
        refs.append(u)
    canon["references"] = refs
    write_json(canon_path, canon)
    os.makedirs(archive_dir, exist_ok=True)
    os.replace(loser_path, os.path.join(archive_dir, f"{frm}.json"))
    line = (f"cti {frm} absorbed into {into}: {len(refs)} references kept "
            f"(loser record archived to {os.path.basename(archive_dir)}/)")
    if log is not None:
        log.append(line)
    print(f"  {line}")
    return line


def absorb_analysis_on_merge(stories, frm, into, *, analysis_dir=None,
                             archive_dir=None, log=None):
    """Apply the analysis counterpart of absorb_cti_on_merge on a story merge.

    A CTI record has an absorption path, but the authored analysis at
    ``analysis/<id>.md`` did not: merging a documented story left the loser's
    file live in the ``analysis/*.md`` glob (it renders nowhere — shells are
    redirects — while inflating the coverage count), and the canonical kept
    whichever write-up it happened to have. The CA v. OpenAI pair needed a
    human to work out which analysis survived (2026-11-17 audit Rec 6).

    Winner rule, explicit and deterministic:
      * canonical has a file -> its prose and marker WIN; a loser file is
        ARCHIVED to ``analysis/.archive/`` (never deleted, and outside every
        consumer's non-recursive glob).
      * only the loser has a file -> the file is PROMOTED to the canonical
        id and the canonical story's ``analysis`` marker is replaced by the
        loser's (or stamped from the file mtime when no marker exists).
      * neither has a file -> no-op.

    The loser is a redirect shell after the merge, so its own marker is
    always cleared. ``stories`` is mutated in place; callers persist it.
    Returns a log line, or None. Existing orphan files are a separate
    background backfill (cleanup_ghosts.py), not part of this path.
    """
    analysis_dir = analysis_dir or ANALYSIS_DIR
    archive_dir = archive_dir or os.path.join(analysis_dir, ".archive")
    if frm == into:
        return None
    loser_path = os.path.join(analysis_dir, f"{frm}.md")
    canon_path = os.path.join(analysis_dir, f"{into}.md")
    loser_exists, canon_exists = os.path.exists(loser_path), os.path.exists(canon_path)
    if not (loser_exists or canon_exists):
        return None
    stories = stories if isinstance(stories, dict) else {}
    loser_story = stories.get(frm)
    canon_story = stories.get(into)

    if canon_exists:
        if loser_exists:
            os.makedirs(archive_dir, exist_ok=True)
            dest = os.path.join(archive_dir, f"{frm}.md")
            n = 1
            while os.path.exists(dest):
                dest = os.path.join(archive_dir, f"{frm}.{n}.md")
                n += 1
            os.replace(loser_path, dest)
        line = (f"analysis {frm} -> {into}: canonical write-up kept"
                + ("; loser archived to " + os.path.basename(archive_dir) + "/"
                   if loser_exists else ""))
    else:
        # Loser-only: the only authored write-up must survive under the
        # canonical id, and the canonical marker must describe that file.
        os.replace(loser_path, canon_path)
        marker = dict((loser_story or {}).get("analysis") or {})
        if not marker.get("updated_at"):
            marker["updated_at"] = datetime.fromtimestamp(
                os.path.getmtime(canon_path), timezone.utc).isoformat().replace("+00:00", "Z")
        if canon_story is not None:
            canon_story["analysis"] = marker
        line = (f"analysis {frm} promoted to {into}: canonical marker updated "
                f"({marker['updated_at']})")

    if loser_story is not None:
        loser_story.pop("analysis", None)
    if log is not None:
        log.append(line)
    print(f"  {line}")
    return line


def clear_shell_score(story):
    """A merged-away redirect shell owns no events, so its pre-merge score
    and breakdown must not survive the merge (2026-11-16 audit Issue 5,
    decision 92a620349a94). Every path that sets ``merged_into`` calls this:
    repair_dedupe.merge_story (the mechanical/sweep path), its other shell
    creations, and triage.apply's keep-reassignment/merge paths. A shell
    renders only a redirect, so an empty breakdown is safe here; live stories
    are rescored and backfilled by their normal write path.
    """
    story["score"] = 0.0
    story["score_breakdown"] = {}


def sweep_score0_merges(stories, events=None, *, stories_dir=None,
                        analysis_dir=None, digest_dir=None,
                        cap=SCORE0_SWEEP_CAP, reddit_posts=None,
                        now=None, log=None, exclusions=None):
    """Unattended, bounded, idempotent merge sweep for the score-0 duplicate
    backlog (2026-10-20 owner decision eda9f1100d5d, audit Rec 3). Merges at
    most `cap` candidate pairs (see score0_sweep_candidates) via the SAME
    mechanical path repair_dedupe/triage use: the loser keeps its json with
    merged_into + empty events so the old URL redirects, the winner absorbs
    the events, then the derived-fields sweep (last_seen/cves/sources rolled
    onto the current event set) and a rescore run on the winners. needs-
    analysis is NOT re-emitted here — the next hourly run re-queues any
    winner that crossed the analysis gate. Idempotent: merged shells drop out
    of the candidate pool, so an immediate second run merges nothing.
    Returns the merge log (one line per merge)."""
    from repair_dedupe import canon, merge_story, recompute_derived_fields
    log = log if log is not None else []
    events = load_events() if events is None else events
    stories_dir = stories_dir or STORIES
    candidates = score0_sweep_candidates(
        stories, analysis_dir=analysis_dir, digest_dir=digest_dir, now=now,
        exclusions=exclusions)
    for c in candidates:
        if len(log) >= cap:
            break
        a, b = stories.get(c["a"]), stories.get(c["b"])
        if not a or not b:
            continue
        if a.get("merged_into") or b.get("merged_into"):
            continue                  # already merged earlier in this sweep
        ca = {str(x).upper() for x in (a.get("cves") or [])}
        cb = {str(x).upper() for x in (b.get("cves") or [])}
        if (ca | cb) and not (ca & cb):
            continue                  # winner absorbed CVEs mid-sweep
        group = canon([a, b])
        loser = b if group["id"] == a["id"] else a
        merge_story(stories, loser["id"], group["id"], log)
        absorb_cti_on_merge(stories, loser["id"], group["id"], log=log)
    merged_ids = set()
    for line in log:
        parts = line.split()
        if len(parts) >= 4 and parts[0] == "merge":
            merged_ids.update((parts[1], parts[3]))
    if not merged_ids:
        return log
    recomputed = recompute_derived_fields(stories, events, only=merged_ids)
    if recomputed:
        log.append(f"derived fields recomputed on {recomputed} swept stories")
    if reddit_posts is None:
        from store import load_social_posts
        reddit_posts = load_social_posts()
    for sid in sorted(merged_ids):
        s = stories[sid]
        try:
            write_json(os.path.join(stories_dir, sid + ".json"), s)
            if s.get("merged_into"):
                continue              # shell: redirect json only
            sc = hot_score(s, events, reddit_posts)
            s["score"] = sc["score"]
            s["score_breakdown"] = {k: v for k, v in sc.items() if k != "score"}
        except Exception as e:
            # One story's scoring failure must not wipe a valid breakdown or
            # write an empty one (same fallback as the hourly merge).
            print(f"  WARN: score {sid}: {e}")
            s.setdefault("score", 0.0)
        backfill_score_breakdown(s)
        s.setdefault("score", 0.0)
        write_json(os.path.join(stories_dir, sid + ".json"), s)
    return log


def load_confirmed_campaign_merges(path=None):
    """Adjudicated campaign pairs the HOURLY may merge without the audit's
    two-merge budget (2026-11-16 audit Issue 4 / Rec 4, owner decision
    16a609e24bf1). Explicit, code-side rows only: the unattended path never
    guesses a duplicate from the entity probe alone.
    """
    raw = _load_json_or_default(
        path or CONFIRMED_CAMPAIGN_MERGES_PATH, {"merges": []})
    out = []
    if not isinstance(raw, dict):
        return out
    for m in raw.get("merges", []):
        if (isinstance(m, dict) and m.get("from") and m.get("into")
                and m.get("campaign")):
            out.append(m)
    return out


def sweep_confirmed_campaign_merges(stories, *, path=None, aliases=None,
                                     events=None, reddit_posts=None,
                                     stories_dir=None, log=None):
    """Hourly, idempotent application of confirmed campaign-alias merges.

    A row fires only when BOTH stories are live and actually name the row's
    campaign alias. The loser keeps its json with merged_into + 0 events (old
    URLs still redirect); its CTI record is absorbed/archived; the canonical
    keeps its own identity and is rescored with the moved events. No story
    file is deleted. Returns the merge log (one line per applied row).
    """
    from repair_dedupe import merge_story, recompute_derived_fields
    log = log if log is not None else []
    aliases = load_campaign_aliases() if aliases is None else aliases
    touched = set()
    for m in load_confirmed_campaign_merges(path):
        frm, into, campaign = m["from"], m["into"], m["campaign"]
        loser, winner = stories.get(frm), stories.get(into)
        if not loser or not winner:
            continue
        if loser.get("merged_into") or winner.get("merged_into"):
            continue                  # already applied (idempotent)
        # One side is enough: an explicit row is the adjudication ('Attacker
        # Targets 60,000 GitHub Repositories...' does not name its campaign in
        # the headline). If NEITHER side matches, the alias table changed and
        # the row must never fire on a guess.
        names = (campaign_tokens(loser.get("title"), aliases)
                 | campaign_tokens(winner.get("title"), aliases))
        if campaign not in names:
            continue
        merge_story(stories, frm, into, log)
        # The deterministic merge path zeroes the shell (decision 92a620349a94);
        # keep this sweep safe when it runs before that fix ships.
        loser["score"] = 0.0
        loser["score_breakdown"] = {}
        absorb_cti_on_merge(stories, frm, into, log=log)
        touched.update((frm, into))
    if not touched:
        return log
    events = load_events() if events is None else events
    recompute_derived_fields(stories, events, only=touched)
    if reddit_posts is None:
        from store import load_social_posts
        reddit_posts = load_social_posts()
    stories_dir = stories_dir or STORIES
    for sid in sorted(touched):
        s = stories[sid]
        if s.get("merged_into"):
            write_json(os.path.join(stories_dir, sid + ".json"), s)
            continue
        try:
            sc = hot_score(s, events, reddit_posts)
            s["score"] = sc["score"]
            s["score_breakdown"] = {k: v for k, v in sc.items() if k != "score"}
            update_peak(s, sc)
        except Exception as e:
            print(f"  WARN: score {sid}: {e}")
            s.setdefault("score", 0.0)
        backfill_score_breakdown(s)
        write_json(os.path.join(stories_dir, sid + ".json"), s)
    return log


def _advisory_id_codes(story_id):
    """Series codes carried by a story id/slug, but only when the code's
    prefix itself contains a digit (av26-891, cve-2024-37079). A bare slug
    index suffix (foo-5000) is NOT an advisory: its prefix is letters only,
    so genuine same-base duplicates still merge."""
    out = set()
    for m in SERIES_RE.finditer(story_id or ""):
        code = m.group(0).upper()
        if any(ch.isdigit() for ch in code.rsplit("-", 1)[0]):
            out.add(code)
    return out


def distinct_advisory_ids(a_id, b_id):
    """Both story ids carry an advisory-series code and none are shared ->
    different advisories, never duplicates. Catches the JetBrains
    av26-891 / av26-825 false positive, where the advisory number lives only
    in the slug and one of the two titles omits it entirely, so the title
    guard (distinct_series_codes) cannot see it."""
    ca, cb = _advisory_id_codes(a_id), _advisory_id_codes(b_id)
    return bool(ca and cb and not (ca & cb))


def _actor_norm(tokens_set):
    """Normalize actor tokens across title forms: 'thegentlemen' == 'gentlemen'.
    (bare 'the' never survives tokens(), so only a leading-'the' strip is needed)"""
    return {(t[3:] if t.startswith("the") and len(t) > 4 else t) for t in tokens_set}


def _is_claim(title):
    """Victim-claim phrasing (ransomware/extortion/breach signal + a claim verb),
    order-independent — both halves must be present for a series merge."""
    t = title or ""
    return bool(RANSOM_SIGNAL_RE.search(t) and CLAIM_VERB_RE.search(t))


def _actor_series_score(ev, story, ev_disc, st_disc):
    """Same threat actor + both titles are victim claims + temporally near ->
    one series story (45.0, decaying with the gap so the freshest series wins).
    Never into a redirect shell; distinct advisory/vuln series codes still block."""
    if story.get("merged_into"):
        return 0.0
    actor = _actor_norm(ev_disc) & _actor_norm(st_disc) & ACTOR_TOKENS
    if not actor:
        return 0.0
    if not (_is_claim(ev["title"]) and _is_claim(story.get("title", ""))):
        return 0.0
    ev_codes = _series_codes(ev["title"])
    st_codes = _series_codes(story.get("title", ""))
    if ev_codes and st_codes and not (ev_codes & st_codes):
        return 0.0
    try:
        gap = max(0, (parse_utc(ev["published_at"]) -
                      parse_utc(story.get("last_seen", ev["published_at"]))).days)
    except Exception:
        return 0.0
    if gap > ACTOR_WINDOW_DAYS:
        return 0.0
    return 45.0 - gap


def match_scores(ev, story):
    """Score how strongly this event belongs to this story (0 = no match)."""
    nu = norm_url(ev["url"])
    if nu and nu in story_url_cache.get(story["id"], set()):
        return 100.0
    ev_title_cves = {c.upper() for c in CVE_RE.findall(ev["title"])}
    # metadata CVEs (ingest/backfill) stand in only when the title names none
    ev_cves = ev_title_cves or {c.upper() for c in (ev.get("cves") or [])}
    if ev_cves and story.get("cves") and len(ev_cves) <= 2:
        # story cves are a DERIVED union and can carry a CVE from an event
        # that was since reassigned (2026-09-16: the N-central July story
        # held 86218). Disjoint advisory codes in the titles block even CVE
        # overlap, same as the title path below.
        ev_codes = _series_codes(ev["title"])
        st_codes = _series_codes(story.get("title", ""))
        if not (ev_codes and st_codes and not (ev_codes & st_codes)):
            if ev_cves & set(story["cves"]):
                return 50.0
    # Advisory-code catch-all guard (2026-10-17 owner decision 584241d6a901):
    # a focused single-advisory disclosure (exactly one AV id, CVEs disjoint
    # from the story's) never absorbs into a "patches N vulnerabilities"
    # catch-all — the PAN-OS AV26-905/CVE-2026-0310 story must not merge into
    # the CVE-2026-0322 catch-all. Genuine multi-advisory roundups (several
    # AV ids, or CVEs overlapping the story's) still merge, as does a
    # same-CVE focused event (handled by the 50.0 path above).
    ev_av = {m.group(0).upper() for m in AV_CODE_RE.finditer(ev["title"])}
    if len(ev_av) == 1 and CATCHALL_RE.search(story.get("title", "")):
        st_av = ({m.group(0).upper()
                  for m in AV_CODE_RE.finditer(story.get("title", ""))}
                 | _advisory_id_codes(story.get("id", "")))
        if not (ev_av & st_av) and not (ev_cves & set(story.get("cves") or [])):
            return 0.0
    ev_disc = _norm_tokens(ev["title"]) - GENERIC - DATE_STOP
    st_disc = _norm_tokens(story.get("title", "")) - GENERIC - DATE_STOP
    if len(ev_disc) >= 2 and len(st_disc) >= 2:
        shared = ev_disc & st_disc
        if len(shared) >= 2:                      # need >= 2 real discriminators
            # distinct advisory/vuln series codes (AV26-797 vs AV26-791) block merging
            ev_codes = _series_codes(ev["title"])
            st_codes = _series_codes(story.get("title", ""))
            if ev_codes and st_codes and not (ev_codes & st_codes):
                return 0.0
            j = len(shared) / len(ev_disc | st_disc)
            if j >= 0.4:
                return j * 10.0
    return _actor_series_score(ev, story, ev_disc, st_disc)


def match_story(ev, stories):
    """Best-match across ALL stories (not first-match-wins); None if no real match.
    Ties break toward the newer / more complete story so actor-series events
    converge on one canonical story deterministically."""
    best, best_score, best_key = None, 0.0, None
    for sid in list(stories.keys()):
        s = stories[sid]
        if s.get("merged_into"):
            continue               # never deposit events into a redirect shell
        sc = match_scores(ev, s)
        if sc <= 0:
            continue
        key = (s.get("last_seen", ""), len(s.get("events", [])))
        if sc > best_score or (sc == best_score and key > best_key):
            best, best_score, best_key = sid, sc, key
    return best


def real_score(s):
    """CVSS-inspired hot score (see score.py) — real CVSS severity, KEV status,
    content signals, pickup speed, velocity, breadth, authority, recency, reddit."""
    return hot_score(s, events, reddit_posts)


def emit_needs(stories, exclude=None):
    """Analysis-queue emit. `exclude` is the frozen set: a cold-tier story
    never queues analysis work (its peak never crossed the bar anyway, but
    the explicit filter keeps the freeze contract local and testable).

    Merged-away shells are never queued: even though merge_story now zeroes
    the loser's score (and score_breakdown) on the redirect json, this filter
    keeps the contract explicit — without it a duplicate with a stale score
    still clears
    HOT_THRESHOLD and is handed to the hourly agent as analysis work on a
    story that has ZERO events to ground an analysis in (2026-11-14 audit:
    12 of 13 queued ids were merged redirect shells, burning a full
    free-rung agent run every hour). triage.apply's own queue loop already
    skips them; this is the same contract for the mechanical merge path.

    RETRY FLOOR (2026-11-30 owner decision 813337214ed0, option (b)): a story
    queued again after a rejection carries ANALYSIS_RETRY_FLOOR in the payload
    under "retry_floor", so the retry instruction states the floor explicitly
    (900 characters / three paragraphs) and a shorter second attempt is
    refused — prose_lint's depth-floor rescue keeps the LONGEST attempt, so a
    shorter rewrite can never displace the fuller text."""
    exclude = exclude or set()
    queue = []
    retry = []
    for s in stories.values():
        if s["id"] in exclude:
            continue
        if s.get("merged_into"):
            continue                  # redirect shell: no events to analyse
        if s["score"] < HOT_THRESHOLD:
            continue
        # 2026-09-25: a story that failed the analysis gate MAX times carries
        # a .capped marker — requeuing it hourly just burns an agent run on a
        # structurally unpassable analysis (a no-CVE research story under the
        # old grounding rule thrashed 10+ times). Flagged for drop review.
        if os.path.exists(os.path.join(ANALYSIS_DIR, ".rejects",
                                       s["id"] + ".capped")):
            continue
        analysis_path = os.path.join(ANALYSIS_DIR, s["id"] + ".md")
        # 2026-10-02: a quarantined analysis must not requeue on every new
        # event for the same story (the zammad story burned an agent run per
        # hour for 7 hours: new X posts kept arriving, each re-queued a
        # structurally unpassable analysis). Retry only when genuinely new
        # material arrived AFTER the last rejection.
        prior_rejects = glob.glob(os.path.join(ANALYSIS_DIR, ".rejects",
                                               s["id"] + "-*.md"))
        if prior_rejects and not os.path.exists(analysis_path):
            newest_evt = max((events.get(ref["event_id"])["published_at"]
                              for ref in s.get("events", [])
                              if ref["event_id"] in events), default="")
            last_reject = max(os.path.getmtime(r) for r in prior_rejects)
            newest_dt = parse_utc(newest_evt) if newest_evt else None
            if not newest_dt or newest_dt.timestamp() <= last_reject:
                continue
        marker = (s.get("analysis") or {}).get("updated_at", "")
        if prior_rejects:
            retry.append(s["id"])
        if not os.path.exists(analysis_path):
            queue.append(s["id"])
            continue
        if not marker:                       # analysis file exists but no marker: use mtime
            marker = datetime.fromtimestamp(os.path.getmtime(analysis_path),
                                             tz=timezone.utc).isoformat()
        newest = max((events.get(ref["event_id"])["published_at"]
                      for ref in s.get("events", []) if ref["event_id"] in events), default="")
        if newest and parse_utc(newest) > parse_utc(marker):
            queue.append(s["id"])
    payload = {"updated_at": datetime.now(timezone.utc).isoformat(),
               "stories": queue}
    if retry:
        # Retry instruction floored explicitly (2026-11-30 owner decision
        # 813337214ed0, option (b)): the hourly prompt states the same floor,
        # and this machine-readable note makes it visible per queued id.
        payload["retry_floor"] = {
            "slugs": sorted(set(retry) & set(queue)),
            "instruction": ANALYSIS_RETRY_FLOOR,
        }
    write_json(NEEDS, payload)
    return len(queue)


def _load_pending():
    """Parked social events: [{id, since}]. Missing/corrupt file -> empty
    (they just stop retrying; the events stay on disk for triage)."""
    if not os.path.exists(PENDING):
        return []
    return _load_json_or_default(PENDING, [])


def _save_pending(pending):
    write_json(PENDING, pending)


def _iso(s):
    return datetime.fromisoformat((s or "").replace("Z", "+00:00"))


def _social_revive_blocked(ev, s):
    """True when a social event would mechanically revive a story that was
    already cold when the post was published. Social amplifies active
    coverage; it does not resurrect archived stories (2026-09-27: a single
    tweet re-sharing Rapid7's May analysis bumped the 130-day-cold Cisco
    SD-WAN story to score 8.7 and onto the digest slate as fresh). The gap
    is measured from the story's newest NON-social event; editorial triage
    keeps bypass this via apply()'s own attach path."""
    if not str(ev.get("id", "")).startswith(SOCIAL_PREFIXES):
        return False
    gap = int(os.environ.get("TIA_SOCIAL_REVIVE_GAP_DAYS", "3"))
    newest_feed = ""
    for r in s.get("events", []):
        e = (events or {}).get(r["event_id"])
        if e and not str(e.get("id", "")).startswith(SOCIAL_PREFIXES):
            newest_feed = max(newest_feed, e.get("published_at", ""))
    if not newest_feed:
        return False          # no feed coverage yet — nothing to revive from
    try:
        cold = (_iso(ev["published_at"]) - _iso(newest_feed)).days
    except (KeyError, ValueError):
        return False
    return cold > gap


def event_owner(stories, eid, exclude=None):
    """The ACTIVE story already referencing event id `eid` (other than
    `exclude`), or None. The write-time double-reference guard (2026-10-13
    owner decision 3937e99cf1aa): the merge/backfill writers used to append a
    ref after checking only the TARGET story, so a stale queue entry or a
    sidecar URL collision could put one event into two active stories — the
    dedup_invariants multi-ref class repair_dedupe cleans up after the fact.
    Merged-away shells are not active owners (their refs belong to the
    canonical story); repair_dedupe stays the historical cleanup path."""
    for sid, s in stories.items():
        if sid == exclude or s.get("merged_into"):
            continue
        if any(r.get("event_id") == eid for r in s.get("events", [])):
            return sid
    return None


# ── story-title hygiene (2026-10-18 owner decision 6cb97b2fc92b, audit
# Issue 3 / Rec 5). A story's title was pinned to the FOUNDING event's raw
# headline, so `we-ve-just-released-freerdp-3-32-0-…` rendered — on the story
# page AND its CTI case page — as "We've just released # FreeRDP 3.32.0 …
# Check it out at https:// fre" while the story's newer threataft.com event
# carried a clean, specific title. Raw debris never renders as a story title
# when a clean candidate exists.
TITLE_URL_DEBRIS_RE = re.compile(r"https?://\s*\S*")        # URL / cut-off URL
# 2026-11-26 audit Issue 2 / Rec 2 (owner decision c30c0d52ff28): a URL split
# across Mastodon/X spans has `https:// ` followed by space-separated chunks;
# TITLE_URL_DEBRIS_RE removes only the first chunk, so a later split URL could
# still become a canonical story title. Treat the split shape as raw debris.
SPLIT_URL_RE = re.compile(r"https?://\s", re.I)
TITLE_HASHTAG_DEBRIS_RE = re.compile(r"(?<![A-Za-z0-9])#\s*(?=\w)")
# clean_title's emoji strip can leave zero-width residue behind: the
# FreeRDP toot's "\U0001F5A5\uFE0F" is a pictograph + U+FE0F and only the
# pictograph matches EMOJI_RE. A published title must not start with an
# invisible variation selector.
TITLE_ZW_RESIDUE = "\ufe0f\u200b\u200c\u200d\u2060\ufeff"

# ── social-commentary headline hygiene (2026-11-14 owner decision
# 15b8072c02e6, audit Issue 5 / Rec 5). The 10-18/10-19 debris rules keyed on
# MARKUP (# markers, truncated URLs), so a clean-reading social post still
# became a published headline: the Glow PixelLeak story was titled with the
# founding Reddit AMA invitation. Detect the COMMENTARY shape instead, and
# never prefer it over a real outlet headline. The marker list is explicit and
# narrow; a legitimate question-form outlet headline is not a promo.
_SOCIAL_PROMO_MARKERS = (
    r"\bama\s+about\b",
    r"\bask\s+me\s+anything\b",
    r"\bpretty\s+much\s+anything\s+about\b",
    r"\b(?:what|who)\s+do\s+you\s+(?:think|use|run)\b[^.?!]*\?",
    r"\b(?:any|anyone|everyone)\s+(?:else\s+)?(?:thoughts|ideas|questions)\b",
    r"\b(?:do|does)\s+anyone\s+else\b[^.?!]*\?",
    r"\b(?:we|i)(?:'ve)?\s+just\s+(?:released|launched|shipped|published)\b",
    r"\bour\s+(?:new\s+)?(?:post|article|write[\s-]?up)\b\s*"
    r"(?:[:,]|about\b|on\b|explains?\b|details?\b|covers?\b)",
)
SOCIAL_PROMO_RE = re.compile("|".join(_SOCIAL_PROMO_MARKERS), re.I)
# The trailing invitation / first-person promo, including the sentence that
# introduces it, is the part to discard; the preceding claim stays verbatim.
SOCIAL_PROMO_TAIL_RE = re.compile(
    r"[.!?;:]\s*(?:" + "|".join(_SOCIAL_PROMO_MARKERS) + r").*$", re.I)
SOCIAL_PROMO_LEAD_RE = re.compile(
    r"^\s*(?:(?:we|i)(?:'ve)?\s+just\s+(?:released|launched|shipped|published)\b"
    r"\s*[:,;\-–—]?\s*"
    r"|our\s+(?:new\s+)?(?:post|article|write[\s-]?up)\b\s*"
    r"(?:[:,;\-–—]|explains?\b|details?\b|covers?\b|about\b|on\b)\s*)",
    re.I)


def strip_title_debris(title):
    """Remove raw toot/aggregator debris from a headline: `#` hashtag MARKERS
    (the word stays — dropping it mangles the headline, "a huge # feature"
    must not become "a huge") and `https://` fragments, including the
    truncated `https:// fre` shape a cut-off toot leaves."""
    t = TITLE_URL_DEBRIS_RE.sub("", title or "")
    t = TITLE_HASHTAG_DEBRIS_RE.sub("", t)
    # A second split URL in the same headline survives the single-URL strip:
    # truncate from the first remaining `https?:// ` so no canonical title
    # can ever render a space-split URL.
    if SPLIT_URL_RE.search(t):
        t = re.sub(r"https?://\s.*$", "", t, flags=re.I)
    return re.sub(r"\s+", " ", t).strip()


def sentence_case_lower_title(title):
    """Capitalise the first alphabetic character of an all-lowercase headline.

    2026-11-06 audit Issue 4: ingest stored the source headline verbatim, so
    the OpenSSH lead rendered as an all-lowercase H1 and CTI case title.
    Rule (owner decision e34a2e86cded): touch ONLY titles with no uppercase
    letter at all, and change ONLY the first alphabetic character. A title
    carrying any capital (macOS, miniOrange, iPhone, FreeRDP, a sentence-case
    headline) is already deliberate and must never be rewritten. Digits and
    punctuation before the first letter are preserved.
    """
    t = title or ""
    if not re.search(r"[A-Za-z]", t) or any(c.isupper() for c in t):
        return t
    m = re.search(r"[^\W\d_]", t)
    if not m:
        return t
    return t[:m.start()] + m.group(0).upper() + t[m.end():]


def _display_title(title):
    """A story title fit to publish: emoji/marker-stripped, debris-stripped,
    no leading/trailing zero-width residue, all-lowercase headlines sentence
    -cased."""
    return sentence_case_lower_title(
        clean_title(strip_title_debris(title)).strip(TITLE_ZW_RESIDUE).strip())


def _raw_title(title):
    """True when a headline carries raw toot/aggregator debris (a hashtag
    marker or a URL / truncated-URL fragment) — see strip_title_debris."""
    t = title or ""
    return bool(TITLE_URL_DEBRIS_RE.search(t)
                or SPLIT_URL_RE.search(t)
                or TITLE_HASHTAG_DEBRIS_RE.search(t))


def _social_promo_title(title):
    """True when a headline is social commentary framing (AMA invitation,
    ask-me-anything, audience-addressed question, first-person promo), not a
    publishable headline — 2026-11-14 owner decision 15b8072c02e6."""
    return bool(SOCIAL_PROMO_RE.search(title or ""))


def _strip_social_promo_framing(title):
    """Drop only the social framing; keep the claim the post already made.

    Used when no clean outlet headline exists, so the fallback never invents
    a headline or adds a claim. An empty result (an AMA-only post) keeps the
    original text.
    """
    t = (title or "").strip()
    m = SOCIAL_PROMO_TAIL_RE.search(t)
    if m:
        t = t[:m.start()].strip()
    t = SOCIAL_PROMO_LEAD_RE.sub("", t).strip(" \t-–—:;,")
    return t or (title or "").strip()


# ── duplicated/truncated Mastodon-signal headline gate (2026-12-13 audit
# Issue 2 / Rec 2, owner decision 9fef6a6483c6). social_collector.masto_signal
# slices raw toot text at `[:140]`, so a toot that concatenates its own
# headline with the linked article's opening sentence publishes a 140-char
# title of two claims glued together without punctuation, cut off mid-phrase
# ("... CISA added a PAN-OS flaw in SAML sign-in handling to its exploited").
# Reject that SHAPE only — a long but complete single headline stays valid —
# and fall back to a clean linked-article event title or the existing story
# title. Raw Mastodon signals and telemetry are never rewritten.
MASTO_SIGNAL_TITLE_CAP = 140
_TITLE_END_PUNCT = ".!?…\"')”’"
_TITLE_SENTENCE_PUNCT_RE = re.compile(r"[.!?;:—–…]")
_TITLE_LEAD_STOP = frozenset((
    "the a an new how why what when where who which this that these those "
    "in on at by for from with into over about after before during as is are "
    "was were has have had and or but not its their our we i you it of to"
).split())
# Dangling determiner/preposition tail (e.g. "to its exploited") left by a
# mid-phrase cut at the display cap.
_TITLE_DANGLING_TAIL_RE = re.compile(
    r"\b(?:to|of|in|on|at|by|for|from|with|into|over|about|against|through|"
    r"after|before|during|and|or|but|that|which|whose|who|while|when|as|is|"
    r"are|was|were|has|have|had|its|the|a|an|their|this|these|those)\s+"
    r"(?:(?:its|the|a|an|their|this|these|those|to|of|in|on|for|with|and|"
    r"is|was|has|have)\s+)?[A-Za-z0-9'-]+$", re.I)


def _repeated_leading_clause(words):
    """True when the opening 4-6 words reappear verbatim later in the title."""
    for n in (6, 5, 4):
        prefix = words[:n]
        if len(words) >= 2 * n and any(words[i:i + n] == prefix
                                       for i in range(n, len(words) - n + 1)):
            return True
    return False


def _concatenated_signal_title(title):
    """True for a 140-char masto_signal cut that glues two claims together:
    no sentence punctuation, the leading subject/entity restated in a second
    clause, and an end mid-word or mid-phrase (e.g. "... to its exploited").
    This is the narrow retroactive-detection shape; a long but complete
    single headline is never caught."""
    t = (title or "").strip()
    if len(t) != MASTO_SIGNAL_TITLE_CAP:
        return False
    words = re.findall(r"[^\W\d_]+|\d+", t.lower(), re.UNICODE)
    if len(words) < 8 or _TITLE_SENTENCE_PUNCT_RE.search(t):
        return False
    if t[-1] in _TITLE_END_PUNCT:
        return False
    if not (_repeated_leading_clause(words) or _restated_leading_subject(t, words)):
        return False
    return bool(_TITLE_DANGLING_TAIL_RE.search(t) or not t[-1].isalnum())


def _restated_leading_subject(t, words):
    """True when an unpunctuated title restates its leading subject/entity in
    a later clause ("CISA flags ... CISA added ...")."""
    if _TITLE_SENTENCE_PUNCT_RE.search(t):
        return False
    lead = next((w for w in words if len(w) >= 3
                 and w not in _TITLE_LEAD_STOP), None)
    return bool(lead and lead in words[6:])


def _malformed_signal_title(title):
    """Full rejection gate: repeats its leading clause verbatim, restates its
    leading claim and ends mid-word/phrase at the 140-char masto_signal cap,
    or exceeds that display cap."""
    t = (title or "").strip()
    if len(t) > MASTO_SIGNAL_TITLE_CAP:
        return True
    words = re.findall(r"[^\W\d_]+|\d+", t.lower(), re.UNICODE)
    if len(words) < 8:
        return False
    return _repeated_leading_clause(words) or _concatenated_signal_title(t)


def preferred_title(story, events_by_id=None):
    """The story's display title after an event attaches, or None to keep it.

    Deterministic rule (2026-10-18 owner decision 6cb97b2fc92b, audit Issue 3 /
    Rec 5): a CLEAN story title — including triage's analyst-set
    `story_title` — is never touched. When the story title is a raw founding
    toot/aggregator headline, prefer the newest clean event title, non-social
    routes first (an outlet's clean headline beats a social repost of it); if
    no event has a clean title, strip the raw debris so it never renders.
    The 2026-11-14 extension (owner decision 15b8072c02e6) additionally treats
    clean-reading SOCIAL commentary framing as non-preferred: a newest clean
    non-social event title wins, else the framing is stripped from the current
    title without inventing a claim. The 2026-12-13 extension (owner decision
    9fef6a6483c6) rejects duplicated/truncated Mastodon-signal headlines the
    same way, falling back to a clean linked-article title or keeping the
    existing story title.
    """
    if events_by_id is None:
        events_by_id = globals().get("events") or {}
    cur = (story.get("title") or "").strip()
    if not cur:
        return None
    social = _social_promo_title(cur)
    malformed = _concatenated_signal_title(cur)
    if not _raw_title(cur) and not social and not malformed:
        # A clean headline with NO capitals is the 2026-11-06 defect: the
        # old heal returned None here, so an all-lowercase title survived
        # forever. Sentence-case it; mixed-case brands stay untouched.
        t = sentence_case_lower_title(cur)
        return t if t != cur else None
    cands = [events_by_id[r["event_id"]]
             for r in story.get("events", [])
             if r.get("event_id") in events_by_id
             and (events_by_id[r["event_id"]].get("title") or "").strip()]
    cands = [e for e in cands
             if not _raw_title(e["title"])
             and not SPLIT_URL_RE.search(e["title"])
             and not _social_promo_title(e["title"])
             and not _malformed_signal_title(e["title"])]
    cands.sort(key=lambda e: e.get("published_at") or "", reverse=True)
    for e in cands:                       # newest non-social clean title
        if not str(e.get("id", "")).startswith(SOCIAL_PREFIXES):
            return _display_title(e["title"])
    for e in cands:                       # then any route's clean title
        return _display_title(e["title"])
    if malformed and not _raw_title(cur) and not social:
        return None                       # no clean linked title; invent nothing
    t = _display_title(_strip_social_promo_framing(cur) if social else cur)
    if SPLIT_URL_RE.search(t or ""):
        t = _display_title(re.sub(r"https?://\s.*$", "", t, flags=re.I))
    return t if t and t != cur and not _concatenated_signal_title(t) else None


def heal_raw_titles(stories, events_by_id=None, stories_dir=None, cti_dir=None):
    """Retroactive title heal for stories that predate the attach-time rule
    (2026-10-19 owner decision ad4c5d039830, completing 6cb97b2fc92b): the
    2026-10-18 title rule ran ONLY inside _attach_event, so a story that
    received no new event after it landed (e.g. the Chrome 153 story, newest
    event 2026-10-18T02:19Z, before the 14:40Z merge) kept its raw founding
    toot headline forever — the audit's 236 live debris titles on 10-19.

    `preferred_title` is applied to EVERY live story here, not only at attach
    time (a clean or analyst-set title returns None and is never touched),
    and the healed title is written back to the story json. For a story that
    has a CTI record, a record title that is itself raw debris is healed to
    the story's title: the CTI case page renders the record title verbatim,
    so leaving it would keep the debris published. Clean social-commentary
    framing is healed on both the story and its CTI case title too (the
    2026-11-14 extension of the same rule). Returns
    (stories_healed, cti_records_healed); pure except for the file writes.
    """
    if events_by_id is None:
        events_by_id = globals().get("events") or {}
    stories_dir = stories_dir or STORIES
    if cti_dir is None:
        cti_dir = CTI_DIR
    healed = cti_healed = 0
    for s in stories.values():
        if s.get("merged_into"):
            continue               # redirect shells render nothing to heal
        t = preferred_title(s, events_by_id)
        if t:
            s["title"] = t
            write_json(os.path.join(stories_dir, s["id"] + ".json"), s)
            healed += 1
        p = os.path.join(cti_dir, s["id"] + ".json")
        if not os.path.exists(p):
            continue
        try:
            r = json.load(open(p))
        except (json.JSONDecodeError, ValueError, OSError):
            continue
        # Raw CTI debris still heals to the story title (the older contract);
        # a social-promo or duplicated/truncated signal case title heals to it
        # too. An otherwise clean all-lowercase case title is sentence-cased
        # in place, so the CTI case page cannot keep an all-lowercase H1.
        r_title = r.get("title") or ""
        new_title = (sentence_case_lower_title(s["title"])
                     if (_raw_title(r_title) or _social_promo_title(r_title)
                         or _malformed_signal_title(r_title))
                     else sentence_case_lower_title(r_title))
        if new_title != r_title:
            r["title"] = new_title
            write_json(p, r)
            cti_healed += 1
    return healed, cti_healed


def _attach_event(eid, ev, s, stories=None):
    """Merge an event into an existing story as an update. Shared by the
    new-event queue and the social-pending replay (identical semantics:
    never touch kind of an already-placed event). Returns False when the
    event was already in the story, is a cold-story social revival, or —
    when `stories` is passed (the hourly does) — another ACTIVE story
    already references it (write-time double-reference guard)."""
    refs = [r["event_id"] for r in s["events"]]
    if eid in refs:                      # already processed — never touch kind
        return False
    if stories is not None:
        owner = event_owner(stories, eid, exclude=s["id"])
        if owner:
            print(f"  WARN: attach rejected: {eid} already referenced by "
                  f"story {owner} (double-reference guard)")
            return False
    if _social_revive_blocked(ev, s):
        return False
    ev["kind"] = "update"
    s["events"].append({"event_id": eid, "label": "update"})
    if ev["published_at"] > s.get("last_seen", ""):
        s["last_seen"] = ev["published_at"]
    # Unverified low-trust events attach (amplify) but never credit their
    # domain as a story source; verified provenance credits the primary.
    if ev.get("low_trust") and not ev.get("provenance"):
        domains = []
    else:
        domains = [domain_of(ev["url"])] if ev["url"] else []
    s["sources"] = list(dict.fromkeys(s.get("sources", []) + [d for d in domains if d]))
    s["n_sources"] = len(s["sources"])
    s["cves"] = sorted(set(s.get("cves", [])) | set(ev["cves"]))
    s["first_seen"] = min(s.get("first_seen", ev["published_at"]), ev["published_at"])
    if ev["url"]:
        story_url_cache.setdefault(s["id"], set()).add(norm_url(ev["url"]))
    # Title hygiene (2026-10-18 owner decision 6cb97b2fc92b, audit Issue 3 /
    # Rec 5): the story title was pinned to the FOUNDING event's headline, so
    # `we-ve-just-released-freerdp-3-32-0-…` rendered — on the story page and
    # its CTI case page — as "We've just released # FreeRDP 3.32.0 … Check it
    # out at https:// fre" while a newer event carried a clean title.
    t = preferred_title(s)
    if t:
        s["title"] = t
    return True


def main():
    global events, reddit_posts, story_url_cache
    events = load_events()
    stories = load_stories()
    from store import load_social_posts
    reddit_posts = load_social_posts()
    manifest = (_load_json_or_default(MANIFEST, {"stories_per_day": {}})
                if os.path.exists(MANIFEST) else {"stories_per_day": {}})
    story_url_cache = {sid: story_event_urls(s) for sid, s in stories.items()}
    # Cold tier, loaded once per run: frozen stories are invisible to
    # matching/needs/rescoring below. unfreeze_strong thaws on strong event
    # evidence and writes through to frozen.json, so the local set mirrors it.
    frozen = lifecycle.frozen_ids()

    queue = (_load_json_or_default(QUEUE, {"events": []})
             if os.path.exists(QUEUE) else {"events": []})
    new_ids = queue.get("events", [])
    created = merged = parked = expired = 0
    pending = _load_pending()
    cutoff = (datetime.now(timezone.utc)
              - timedelta(hours=SOCIAL_TTL_H)).strftime("%Y-%m-%dT%H:%M:%SZ")

    # Replay parked social events before today's queue (oldest first): attach
    # when a corroborating story now exists, expire them past the TTL. An
    # attach here is exactly the feed-corroboration the mint bar demands.
    still = []
    for p in pending:
        eid = p.get("id")
        ev = events.get(eid)
        if not ev or ev.get("excluded"):
            continue                   # gone, or triage already decided
        if ev.get("published_at", "") < cutoff:
            ev["excluded"] = True
            ev["exclude_reason"] = (f"social: no feed corroboration "
                                    f"within {SOCIAL_TTL_H}h")
            write_json(os.path.join(EVENTS, eid + ".json"), ev)
            expired += 1
            continue
        frozen -= lifecycle.unfreeze_strong(ev, stories)
        target = match_story(ev, stories)
        if target in frozen:
            target = None       # still frozen = weak similarity: park, don't thaw
        if target and _attach_event(eid, ev, stories[target], stories):
            merged += 1
            day = ev["published_at"][:10]
            manifest.setdefault("stories_per_day", {}).setdefault(day, [])
            if target not in manifest["stories_per_day"][day]:
                manifest["stories_per_day"][day].append(target)
            continue
        still.append(p)
    pending = still

    for eid in new_ids:
        ev = events.get(eid)
        if not ev:
            continue
        frozen -= lifecycle.unfreeze_strong(ev, stories)
        target = match_story(ev, stories)
        if target in frozen:
            # unfreeze_strong already ran for THIS event, so a still-frozen
            # target is weak similarity only — never thaw a cold story by
            # accident; fall through to the mint/park logic.
            target = None
        day = ev["published_at"][:10]
        if target:
            if not _attach_event(eid, ev, stories[target], stories):
                continue
            merged += 1
        elif eid.startswith(SOCIAL_PREFIXES):
            # Social amplifies, feeds create: park it instead of minting.
            # The event file is still written so the triage collect window
            # can see it (an explicit LLM keep materializes the story).
            ev.setdefault("kind", "original")
            write_json(os.path.join(EVENTS, eid + ".json"), ev)
            if not any(p.get("id") == eid for p in pending):
                pending.append({"id": eid, "since": ev["published_at"]})
                parked += 1
            continue
        elif ev.get("low_trust") and not ev.get("provenance"):
            # Low-trust feeds amplify, never create (2026-09-27 threadlinqs
            # incident: an AI-drafted repost minted a single-source story the
            # digest headlined as "added to KEV today" 5 days late). Social
            # events already park above; non-social low-trust events stay
            # unattached for the triage window (triage can attach them to an
            # existing story but cannot mint from one either). VERIFIED
            # provenance (primary source confirmed by triage) exempts.
            continue
        else:
            owner = event_owner(stories, eid)
            if owner:
                # write-time guard: the event already lives in an active
                # story (stale queue entry / earlier placement) — never mint
                # a second story around it.
                print(f"  WARN: mint rejected: {eid} already referenced by "
                      f"story {owner} (double-reference guard)")
                continue
            slug = build_slug(ev["title"], stories)
            if not slug:
                # 2026-11-18 audit Issue 6 / Rec 5: the mechanical mint is
                # the FIRST place a `11 ... Buyer's Verdict Guide` headline
                # became a /stories/ slug. Refuse here as well as in triage,
                # leaving the event for triage to attach to a source story.
                print(f"  SKIP: mint rejected: {eid} has an unusable slug "
                      f"({ev.get('title', '')[:80]!r})")
                continue
            ev["kind"] = "original"
            s = {"id": slug, "title": _display_title(ev["title"]),
                 "first_seen": ev["published_at"], "last_seen": ev["published_at"],
                 "sources": [domain_of(ev["url"])] if ev["url"] else [],
                 "n_sources": 1 if ev["url"] else 0,
                 "cves": ev["cves"], "score": 0.0,
                 "reddit_signal": {"posts": 0, "best_score": 0},
                 "events": [{"event_id": eid, "label": "original"}]}
            stories[slug] = s
            story_url_cache[slug] = {norm_url(ev["url"])} if ev["url"] else set()
            created += 1
        write_json(os.path.join(EVENTS, eid + ".json"), ev)
        manifest.setdefault("stories_per_day", {}).setdefault(day, [])
        target_slug = target or (next(s for s in stories.values() if s["events"] and s["events"][-1]["event_id"] == eid)["id"])
        if target_slug not in manifest["stories_per_day"][day]:
            manifest["stories_per_day"][day].append(target_slug)

    # Entity-confirmed campaign merges move out of the audit's 2-merge budget
    # into the hourly (2026-11-16 audit Issue 4 / Rec 4, owner decision
    # 16a609e24bf1): only explicit alias-confirmed rows in the code-side table
    # fire, and only while both stories still carry the campaign name.
    confirmed_log = sweep_confirmed_campaign_merges(stories)
    if confirmed_log:
        print(f"campaign merges: {len([x for x in confirmed_log if x.startswith('merge ')])} "
              f"({'; '.join(x for x in confirmed_log if x.startswith('merge '))})")

    for s in stories.values():
        if s["id"] in frozen:
            continue    # frozen: score/peak stay as frozen — skips the bulk of hourly CPU
        if s.get("merged_into"):
            continue    # redirect shell: renders a redirect, not a story — never
                        # score it (triage's rescore skips shells for the same
                        # reason; a shell that kept a stray event was rescored
                        # to 4.1 on 2026-11-03 and re-peaked on a page that
                        # publishes nothing)
        try:
            sc = real_score(s)
            s["score"] = sc["score"]
            s["score_breakdown"] = {k: v for k, v in sc.items() if k != "score"}
            update_peak(s, sc)
        except Exception as e:
            # One story's scoring failure must not abort the whole merge nor
            # leave an empty score_breakdown (which crashes the SSG render and
            # blocks the publish). Preserve the existing breakdown/score; else
            # fall back to a safe zero breakdown with every template key.
            print(f"  WARN: score {s['id']}: {e}")
            s.setdefault("score_breakdown", dict(_SB_DEFAULTS))
            s.setdefault("score", 0.0)
        # Crash-safety: guarantee every template key exists, so a stale or
        # missing-key breakdown can never take down the build.
        backfill_score_breakdown(s)
        s.setdefault("score", 0.0)
        write_json(os.path.join(STORIES, s["id"] + ".json"), s)

    # Retroactive title heal (2026-10-19 owner decision ad4c5d039830):
    # reconcile EVERY live story (and its CTI record title) after scoring, so
    # a story that received no new event since the 2026-10-18 rule landed
    # still heals and no raw toot/aggregator debris renders. Idempotent —
    # preferred_title returns None for an already-clean title.
    _healed, _cti_healed = heal_raw_titles(stories, events)
    if _healed or _cti_healed:
        print(f"title heal: {_healed} stories, {_cti_healed} CTI records")

    _save_pending(pending)
    write_json(MANIFEST, manifest)
    needs = emit_needs(stories, exclude=frozen)
    write_json(QUEUE, {"date": queue.get("date", ""), "events": []})
    print(f"new events: {len(new_ids)} | merged: {merged} | created: {created} "
          f"| social parked: {parked} | social expired: {expired} "
          f"| needs analysis: {needs}")
    print(f"stories total: {len(stories)}")
    # Cold-tier sweep LAST (after persist): anything that never mattered now
    # leaves the paid set — next run's matching/rescoring/rendering skips it.
    lifecycle.freeze_sweep(stories)


def build_slug(title, stories):
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:64].rstrip("-")
    if reject_mint_slug(title, slug):
        return ""
    if slug in stories:
        slug = slug + "-" + str(len(stories) + 1)
    return slug


if __name__ == "__main__":
    main()
