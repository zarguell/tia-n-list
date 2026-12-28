#!/usr/bin/env python3
"""Tia Storyline — CVSS-inspired hot scoring.

Each factor is explicit with a defined range; the base is multiplied by a
recency temporal factor and community signal is added, then capped to the
site's 0-10 display scale. Bands (aligned to the heat classes in ssg.py):
0-3.2 new | 3.3-4.9 warm | 5.0-7.4 hot | 7.5+ hottest.

Severity is the dominant axis: a story gets hot on how bad it is, not on
how many outlets mention it (2026-08-13 rebalance — traction-only stories
used to cross the hot line at severity's 0.5 floor).

Factors:
  breadth   0.5-2.0  distinct sources (capped low; repetition != significance)
  authority 1.0-2.0  best outlet weight (reuters > securityweek/thn/bleeping ...)
  severity  0.5-5.0  real CVSS base score (kevrichment NVD store, falling back
                     to the engine NVD cache), KEV status, content signals
                     (zero-day, ransomware, OT/ICS, APT, actively exploited,
                     supply chain, security-control bypass, breach scale)
  velocity  0-2.0    events in the last 48h
  pickup    0-0.6    how fast the second source arrived (exp decay on hours)
  recency   temporal multiplier (half-life 36h)
  reddit    community, added post-multiplier (0.3/0.4, cap 1.5)

Zero-delta demotion (2026-10-20 owner decision ed6b7366c2ec, audit Rec 1):
when a story's only recent movement is outlet re-reports that add no new
CVE, actor, victim count, or IOC — and it has no genuine development inside
the 48h window — the score is halved and the breakdown says so (`zero_delta`
+ `zero_delta_penalty`). Re-report events already earn no velocity/recency
(2026-10-03); the demotion closes the residual slate ride (a big story's
decayed base still crossed the digest's 3.3 gate with a reddit bump) and
makes the demotion explainable instead of a daily hand-override.

Covered-advisory subject echo (2026-10-25 audit Issue 2 + Rec 2, decision
18586e7f4b21): that demotion only fired on 48h of COMPLETE silence, so a
story whose newest events merely restated an advisory it already covers kept
their velocity and decay anchor — `php-warns-admins-of-two-critical-flaws-
emergency-patches-coming` held the day's top score (9.10) while the digest
demoted it by hand for the third day running. Re-tells of that shape carry no
cve id at all, so identity now also comes from the SUBJECT the story's
already-covered titles repeat (see SUBJECT_SHARE / _covered_subject_echo).
The new-CVE/actor/victim/IOC/in-the-wild/KEV exemptions are unchanged.

Coherence (2026-10-23 audit Issue 1 + Rec 2, owner decision 065758633baa):
a title that its own event headlines never echo is a collection, not an
incident — breadth/velocity stop paying (`incoherent` +
`incoherent_penalty` in the breakdown), so a broad event sink cannot stay
hot on the size of its pile.

Cross-digest repeat demotion (2026-11-19 audit Rec 3, decision
0ecd4d1a7dc8): the legs above all judge a story from its own events. They
cannot see that the digest has already demoted the SAME story on >=2
consecutive days while its newest coverage adds no new CVE, actor, victim
or IOC (444 of 1,444 overrides are that judgment class). The digest's
override history is the missing signal: `digest_candidates.load_demote_streaks`
is reused verbatim (no second rule engine) and a bounded cut is applied,
with `demote_streak` / `repeat_demote` / `repeat_demote_penalty` in the
breakdown so the digest can still explain the rank.
"""
import glob
import json
import math
import os
import re
from datetime import datetime, timezone

AUTHORITY = {"reuters.com": 2.0, "apnews.com": 1.9, "bbc.com": 1.9, "bloomberg.com": 1.9,
             "securityweek.com": 1.8, "thehackernews.com": 1.8, "bleepingcomputer.com": 1.8,
             "krebsonsecurity.com": 1.7, "wired.com": 1.7, "arstechnica.com": 1.7,
             "theregister.com": 1.5, "darkreading.com": 1.5, "cyberscoop.com": 1.5,
             "recordedfuture.com": 1.5, "thedfirreport.com": 1.7, "gbhackers.com": 1.2,
             "malware.news": 1.2}
DEFAULT_AUTHORITY = 1.0

KEV_DIR = os.environ.get("TIA_KEV_DIR") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "kevrichment", "data", "cves")
# (was hardcoded /home/coder/workspace/... — a dead path on this host, which
# silently disabled KEV lookup: stories showed kev:false for CVEs CISA listed)

SIGNALS = [
    (re.compile(r"\bzero[- ]day\b", re.I), 0.3),
    (re.compile(r"\b(ransomware|ransom)\b", re.I), 0.3),
    (re.compile(r"\b(critical infrastructure|industrial control|scada|power plant|utility|ot network|water system)\b", re.I), 0.3),
    (re.compile(r"\b(apt\d+|state-sponsored|threat actor|hacking group)\b", re.I), 0.2),
    (re.compile(r"\bactively exploited\b", re.I), 0.3),
    (re.compile(r"\bsupply[- ]chain\b", re.I), 0.3),
    # security-control bypass research (VBS/HVCI/EDR/Defender...): defense
    # evasion is significance, but only when a control term follows within
    # 60 chars — "2FA bypass"/"captcha bypass"/"patch bypasses" never fire
    (re.compile(r"\bbypass(?:es|ing|ed)?\b.{0,60}\b(hvci|vbs|defender|edr|endpoint|antivirus|smart ?screen|uac|applocker|secure boot|bitlocker|sandbox|code integrity|integrity)\b", re.I), 0.3),
    # breach scale: optional magnitude + "+" so "2,500+ organizations" and
    # "2,488 Organizations" count (2026-08-15: LiteLLM blast radius missed)
    (re.compile(r"\b\d[\d,.]*\+?\s*(million|billion|thousand)?\s*(records?|accounts?|users?|organizations?|companies?)\b", re.I), 0.2),
]
SIGNAL_CAP = 1.5

# ── high-impact weights (2026-10-13 owner decision fc3f6e00a8d9, audit Rec 2)
# The digest agent's recurring "score under-ranks high-impact" promotes (35
# overrides, 13 since Oct 1) name two classes the proxy lets drift: confirmed
# in-the-wild exploitation and unpatched CVSS >= 9.0 flaws. Both get explicit
# extra weight in severity (outside SIGNAL_CAP so the shared signal bucket
# can't absorb them). CVSS stated in the coverage text counts too: the local
# NVD store misses research CVEs, and the underrank class is exactly that —
# erlang/OTP "CVSS 10" scored sev 1.0 from the store and landed at 2.8.
CVSS_TEXT_RE = re.compile(
    r"cvss(?:\s*v(?:3(?:\.1)?)?)?\s*[: ]?\s*(\d{1,2}(?:\.\d)?)", re.I)
IN_WILD_RE = re.compile(
    r"\b(?:in-the-wild|in the wild|actively exploited|being exploited|"
    r"exploited in the wild|exploitation (?:has been|is being|was) "
    r"(?:observed|confirmed|detected))\b", re.I)
# KEV-addition vocabulary (2026-10-23 audit Rec 3, owner decision
# 2e4fa50d91a0; EU KEV added with the two-catalogue monitor): the KEV list add
# date is the development, so an event whose text announces a CISA or EU KEV
# addition — and no prior event did — is never classified as an echo.
KEV_ADD_RE = re.compile(
    r"\b(?:known exploited vulnerabilit(?:y|ies)(?: catalog)?"
    r"|(?:cisa |eu |enisa )?kev (?:catalog|addition|add)"
    r"|added to (?:the )?(?:cisa |eu |enisa )?kev)\b", re.I)

# Post-hoc CISA KEV addition re-rank (2026-12-19 audit Recommendation 2,
# owner decision 2d0d114eb82f). KEV_ADD_RE only gates the rereport /
# zero-delta DEVELOPMENT legs; a KEV add that arrives days after an already
# covered story never lifted the parent story above the digest's 3.3 gate,
# so the digest hand-promoted it every time (Acronis, Linux TCP, Chrome KEV,
# Zimbra). The addition date is a genuine new development: give the parent a
# bounded, linearly decaying promote-side bonus, added to the pre-gate score
# where the reddit bump lives. Cap 0.7 clears the audit's 3.0 Acronis fixture
# (3.7 > 3.3) without ever exceeding +1.0. KEV-at-disclosure adds (same UTC
# date as first_seen) gain nothing — only a POST-HOC add re-ranks.
POST_HOC_KEV_BONUS_CAP = 0.7
POST_HOC_KEV_WINDOW_DAYS = 7


def _kev_added(title, body=None):
    """True when the event text announces a CISA or EU KEV addition."""
    return bool(KEV_ADD_RE.search((title or "") + " "
                                  + (body or "")[:CVE_BODY_CHARS]))


UNPATCHED_RE = re.compile(
    r"\bunpatched\b|\bno (?:patch|fix)(?:es)?\b|"
    r"\b(?:patch|fix)(?:es)? (?:is |are )?not (?:yet )?(?:available|out)\b|"
    r"\bwithout (?:a |an )?(?:patch|fix)\b|"
    r"\b(?:awaiting|pending) (?:a )?(?:patch|fix)\b", re.I)
IMPACT_IN_WILD = 0.4        # weight for confirmed in-the-wild exploitation
IMPACT_UNPATCHED_9 = 0.4    # weight for an unpatched CVSS >= 9.0 flaw

# ── novelty floor for corroborated no-CVE TTP coverage (2026-10-17 owner
# decision f5f2bc09664a, audit Rec 3): the proxy scores every no-CVE story
# at the 0.5 severity floor, so multi-source first-of-kind technique/tool
# coverage (pwn2own results, C2 loaders, signed-driver abuse) ranks WITH
# routine patch-release traction until a digest agent hand-promotes it —
# all three recent wildcards (pwn2own-ireland-2026, fake-lastpass
# authenticator, avisloader) sat at the floor. Corroboration (n_sources
# >= 2) + attacker-TTP vocabulary = genuine novelty, worth half a severity
# step outside the shared signal bucket. Traction-only stories carry no TTP
# terms, so the 2026-08-13 traction contract is untouched.
NOVELTY_TTP_RE = re.compile(
    r"\b(pwn2own|command[\s-]?and[\s-]?control|\bc2\b|loader|stealer|"\
    r"infostealer|dropper|clipper|signed[\s-]?driver|edr[\s-]?"\
    r"(killer|bypass|evasion)|defense evasion|privilege escalation|"\
    r"living[\s-]?off[\s-]?the[\s-]?land)\b", re.I)
NOVELTY_MULTI_SOURCE = 0.5  # severity bonus for corroborated no-CVE novelty

# Freshness of development for a genuinely NEW single-source story
# (2026-12-18 audit Recommendation 3, owner decision 3682d2b0dcb6). ~42
# below-gate NEW stories with a genuine same-day development were hand-
# promoted by the digest since 2026-11-05: authority weighting settled them
# just under the 3.3 gate before the day's recency was spent. This is a
# bounded promote-side term only — no change to the gate, authority weights
# or any demote-side leg. Flat +0.3, hard cap.
FRESHNESS_BUMP = 0.3

# ── zero-delta repost stubs (2026-10-18 owner decision 6aad368c1a1b, audit
# Rec 1a). `rd:` Reddit link-posts are content-free stubs: 134-138c of
# "submitted by /u/… [link] [comments]" boilerplate wrapped around the
# outlet's headline (the stub's `source` is domain_of(article_url), so a link
# post to a BleepingComputer article was even scored against
# bleepingcomputer.com). They keep landing as the NEWEST event on already
# covered stories — 26/26 of the 2026-10-18 digest demotes, 18/18 the day
# before — and resurfaced those stories on the slate. A repost stub is a
# development ONLY when it carries a new CVE (settled by is_rereport before
# this leg), a new actor attribution, a new victim count, or a new IOC;
# otherwise it scores as ZERO-DELTA: no velocity, no recency, no pickup, no
# novelty, no rank promotion.
REPOST_STUB_RE = re.compile(r"^rd:")
# "victim count" = a number attached to a victim-bearing noun. Same shape as
# SIGNALS' breach-scale rule, widened to the nouns real breach coverage names
# ("2,500+ organizations", "8.8 million records", "4,100 victims").
VICTIM_COUNT_RE = re.compile(
    r"\b\d[\d,.]*\+?\s*(?:million|billion|thousand)?\s*"
    r"(?:records?|accounts?|users?|customers?|patients?|employees?|"
    r"organizations?|organisations?|companies?|victims?|hosts?|devices?|"
    r"members?|subscribers?|people)\b", re.I)

# ── zero-delta demotion (2026-10-20 owner decision ed6b7366c2ec, audit
# Rec 1). The 2026-10-03 re-report leg stopped echoes EARNING velocity and
# recency, but a big story's decayed base still rode the digest slate (the
# hot gate sits at 3.3 and the decaying base + reddit bump crossed it for
# days) — 544 of 657 all-time digest overrides are demotes and the dominant
# reason is still "new events restate covered facts", demoted BY HAND every
# day. So: when the story's only recent movement is outlet re-reports that
# carry no delta (the _repost_delta test — new actor / new victim count /
# new IOC; a new CVE is settled by is_rereport) and there is NO genuine
# development inside the recent window, the score is halved:
# ZERO_DELTA_FACTOR is applied on top of the 36h decay, so a stale echo-only
# story lands at most ~1.5 (its recency is already <= e**(-48/36) ~= 0.26)
# — under the digest's hot gate, under the bench's near-gate flag, and
# visible in the breakdown as zero_delta + zero_delta_penalty instead of a
# daily hand-override.
# Conservative by construction: any genuine development inside the window
# (a non-re-report event — new CVE, new angle, anything is_rereport does
# not flag) leaves the story untouched; a re-report that still carries a
# delta (new actor/victim/IOC) leaves it untouched too; and rd: repost
# stubs stay exactly as pinned by 6aad368c1a1b — neutral plumbing that
# neither gains nor triggers rank (a stub-only story's score is unchanged).
# Founding events are never re-reports, so a story is always at least half
# a window old before this can fire.
VELOCITY_WINDOW_H = 48      # the velocity factor's window == the recent
                            # window the demotion trigger draws from
ZERO_DELTA_FACTOR = 0.5     # keep half the (already decayed) score

# ── stale-advisory recency anchor guard (2026-12-06 audit Issue 1 / Rec 1,
# bounded first-day guard). The per-event re-report leg (PR #155) and the
# CVE-anchored covered-subject leg (PR #215) stop ECHOES earning velocity and
# decay, but a newly assigned CVE id on an OLD advisory is a NEW CVE to
# is_rereport: radar.offseq.com's 2026-12-06 post for CVE-2026-145672 (GHSA
# disclosed 2026-10-27, last real development 2026-11-04) plus two
# habsmarthome.de /cve/<id> bot echoes reset the decay clock on day one and
# put the 32-day-old BerriAI story back at #1 (9.1, digest-demoted as a
# CATCH-UP). When the story's earliest PRIMARY advisory source is more than
# STALE_ADVISORY_MIN_AGE_DAYS older than an in-window event, low-trust
# CVE-bot/CVE-listing echoes and bare newly assigned CVE tags with no new
# fix, fixed version, IOC, actor or victim are excluded from the velocity,
# pickup and recency development anchors (`stale_advisory_echo` in the
# breakdown). A genuine patched version or IOC still earns normal recency.
STALE_ADVISORY_MIN_AGE_DAYS = 14
PRIMARY_ADVISORY_URL_RE = re.compile(
    r"security/advisories/ghsa-|/advisories/ghsa-|ghsa-[a-z0-9]{4}-"
    r"[a-z0-9]{4}-[a-z0-9]{4}|/security-advisory|/security/advisory|"
    r"/security/bulletin|/security/updates", re.I)
LOW_TRUST_CVE_ECHO_HOSTS = frozenset({"radar.offseq.com", "habsmarthome.de"})
CVE_BOT_LINK_RE = re.compile(r"/cve/cve-\d{4}-\d{4,}(?:$|[/?#&])", re.I)
BOT_CAMPAIGN_RE = re.compile(
    r"(?:^|[?&])utm_campaign=bot|cve[-_]?bot|cvss[-_]?bot", re.I)
# A genuine fix names a version it PATCHES/FIXES/UPGRADES TO; a vulnerable
# range like "before 1.103.10" in a bot CVE listing must never count.
FIXED_VERSION_RE = re.compile(
    r"\b(?:patch(?:ed|es)?|fix(?:ed|es)?|upgrad(?:e|ed|es))\s+"
    r"(?:to|in|for)\s+v?\d+(?:\.\d+){1,}"
    r"|\b(?:fixed|patched|release[ds]?)\s+(?:version\s+)?v?\d+(?:\.\d+){1,}"
    r"|\b(?:fixed version|patched version|security release)\b", re.I)

# ── cross-digest repeat-demote penalty (2026-11-19 audit Rec 3, decision
# 0ecd4d1a7dc8). Re-scoring the 39-decision logs of 2026-11-17..20 (4/6/8/9
# stories demoted on two or more consecutive digests) fires this term on
# 3/5/7/7 of that day's demotes and on ZERO stories published or promoted the
# next day, so the override history is a real signal, not noise.
# It is a WEAKER judgment than the engine's own zero-delta verdict: the fact
# set is the digest agent's, so the cut is bounded at 25% instead of another
# halving. Any new CVE / named actor / victim count / IOC in the 48h window
# disarms it (the same fact engine `_repost_delta` uses, now tracked by
# _StoryIndex), exactly as those facts disarm the per-event legs above.
REPEAT_DEMOTE_MIN_STREAK = 2
REPEAT_DEMOTE_FACTOR = 0.75   # keep >= 75% of the post-factor score
_REPEAT_DEMOTE_STREAK_CACHE = {}

# ── covered-advisory subject echo (2026-10-25 audit Issue 2 + Rec 2, decision
# 18586e7f4b21). The zero-delta leg above still only fired on 48h of COMPLETE
# silence: a story whose newest events merely restate an advisory it already
# covers was re-read as a fresh development, so the echo flood kept earning
# velocity and re-warming the decay anchor — the day's top score
# (`php-warns-admins-of-two-critical-flaws-emergency-patches-coming`, 339
# events / 159 sources, 9.10, peak 10.0) was demoted by hand on the third
# digest running while SCORE still ranked it first. The CVE-anchored identity
# leg cannot see these: the re-tells carry NO cve id at all (the advisory is
# named only by subject, e.g. "PHP2Shell"), and their headlines tokenize
# differently enough to miss the 0.55-jaccard title floors.
#
# So identity for this class is the SUBJECT the story's own coverage repeats:
# tokens taken at the coherence floor (ECHO_TOKEN_MIN, so 3-char product names
# PHP/RCE count) that appear in at least SUBJECT_SHARE of the covered event
# titles, plus the canonical headline's own tokens. An OLD story (past the
# first-day burst) that already covers one or more CVEs — i.e. a covered
# advisory, never a breach claim or a legal follow-up — and whose event names
# that subject while carrying NO delta is a restatement of covered material,
# not a disclosure.
#
# Exemptions are deliberate and unchanged from the legs above: a NEW CVE
# (settled before this leg runs), a new actor attribution, a new victim count
# or a new IOC (_repost_delta), a fresh in-the-wild confirmation, and a CISA
# KEV addition all keep the event a development worth its velocity/recency.
SUBJECT_SHARE = 0.2         # token repeated across >= 1/5 of covered titles
SUBJECT_BODY_CHARS = 600    # lede scanned for the subject, not the whole body

# ── incoherent-event-sink penalty (2026-10-23 audit Issue 1 + Rec 2, owner
# decision 065758633baa). `machine-speed-attacks-require-machine-speed-
# detection-and-respon` is a 138-event / 50-source score-8.7 sink where the
# events are unrelated stories (an Egyptian botnet writeup, a Signal RingRTC
# CVE, a GitLab advisory, a PingCAP breach claim, a DarkCore RAT research, a
# K0T FortiGate credential-theft piece, at least three jobicy job ads). The
# digest demoted it by hand, but the SITE still rendered it hot and SCORE
# still paid it breadth 2.0 + velocity 2.0 for the pile — direct evidence
# that breadth was rewarding incoherence.
#
# The test compares the story title with its event titles using the same
# title_discriminators the merge/dup probes use (its _norm_tokens + generic
# stop sets). The literal "no event title shares a discriminator" reading
# can never fire on the very story this card names: the sink's FOUNDING
# event carries the story headline verbatim ("Machine speed attacks require
# machine speed detection and response"), so the overlap is 1 event in 138.
# The rule therefore judges the event POPULATION — the breadth breadth pays
# for — and fires when fewer than INCOHERENT_MIN_SHARE of the event titles
# share ANY discriminator with the story title (sink: 1/138 = 0.7%; a
# coherent multi-outlet incident sits at 0.6-1.0: Microsoft October Patch
# Tuesday 50 events = 0.84, Zimbra RCE 26 = 0.85, Chrome 156 5 = 1.0).
# Only stories broad enough for the reward to matter are eligible
# (INCOHERENT_MIN_EVENTS); a small reworded story never trips it.
#
# ECHO_TOKEN_MIN = 3 (2026-10-24 review of this PR): the merge/dup 4-char
# floor deletes 3-char PRODUCT names, so a genuine incident drops the very
# word its coverage repeats. `php-warns-admins-of-two-critical-flaws-
# emergency-patches-coming` (327 events / 153 sources, CVE-2026-109618/-19/
# -115560, ~91% of the events on-topic PHP2Shell) reduces to {admins, coming,
# emergency, tomorrow} and scored a 0.13 echo share — i.e. the penalty would
# have pushed the highest-scoring genuine story it touches off the 5.0 hot
# gate (7.5 -> 4.6) while the card's own target sat at 3.9. Keeping 3-char
# tokens lifts it to 0.76 and leaves the sink untouched at 0.02 ("machine",
# "speed", "detection" are all >= 4 chars and its events never echo them).
# Deliberately NOT fixed by adding story.cves to the discriminator set: those
# CVEs are absorbed INTO the sink, so CVE echo lifts the sink to 0.33 as well
# (measured) and the rule stops firing on the story the card is about.
INCOHERENT_MIN_EVENTS = 8    # breadth/velocity only inflate on a pile
INCOHERENT_MIN_SHARE = 0.25  # >= 1/4 of event titles must echo the title
ECHO_TOKEN_MIN = 3           # keep 3-char product names (PHP, RCE) — see above
# ── single-source leak-site / actor-claim penalty (2026-10-23 audit
# Recommendation 3, second half — owner decision 2e4fa50d91a0). 5 of the
# 10-23 demotes were unverified single-source leak-site claims the digest
# agent caught by hand (PwC/Everest 590GB, the 153M "other/other" claim,
# CozyThemes). A claim nobody corroborated is worth less than the same
# headline from a second outlet, so it keeps LEAK_CLAIM_FACTOR of its score,
# shown as leak_claim + leak_claim_penalty.
# Conservative by construction:
#   - exactly ONE source (n_sources == 1) and no CVEs (an advisory is a
#     verifiable artefact, not a claim);
#   - NEVER an official primary source: government/military TLDs, CISA,
#     NVD, MSRC, CERT/CC, CVE.org are exempt, and so is named reporting by a
#     major outlet (authority >= SINGLE_SOURCE_SKIP_AUTHORITY) — an
#     uncorroborated vendor/post is the class this targets;
#   - the CLAIM must be in the headline (both a leak/extortion/dark-web term
#     and a claim marker): "X Allegedly Leaked", "Group Claims Attack on Y".
#     A defensive explainer whose body happens to mention extortion is not a
#     claim and is untouched.
LEAK_CLAIM_FACTOR = 0.75
SINGLE_SOURCE_SKIP_AUTHORITY = 1.8
OFFICIAL_SOURCE_RE = re.compile(
    r"(^|\.)(gov|mil)(\.[a-z]{2})?$|^cisa\.gov$|^nvd\.nist\.gov$"
    r"|^msrc\.microsoft\.com$|^cert\.org$|^cve\.org$", re.I)
LEAK_VOCAB_RE = re.compile(
    r"\b(?:leak(?:s|ed)?|extort\w*|dark[\s-]?web|ransomware|for[\s-]?sale|"
    r"stolen|hacked)\b", re.I)
CLAIM_VOCAB_RE = re.compile(
    r"\b(?:alleg\w+|claim(?:s|ed)?|reportedly|purportedly|unverified)\b",
    re.I)


def _is_leak_claim(story, authority):
    """True when the story is a single-source, uncorroborated leak-site /
    actor claim (see LEAK_CLAIM_FACTOR). Pure."""
    if story.get("n_sources") != 1 or story.get("cves"):
        return False
    sources = story.get("sources") or []
    if sources and any(OFFICIAL_SOURCE_RE.search(d or "") for d in sources):
        return False
    if authority >= SINGLE_SOURCE_SKIP_AUTHORITY:
        return False
    title = story.get("title") or ""
    return bool(LEAK_VOCAB_RE.search(title) and CLAIM_VOCAB_RE.search(title))


# ── single-source, count-only breach-notice penalty (2026-11-28 audit Rec 2,
# decision 169cc755320c). Over the nine digests 2026-11-20..28, 262 items were
# demoted by hand against 11 promotes; the largest residual cluster is a
# first-day notice from ONE outlet host whose whole reporting is a victim /
# impact count ('100,000 Potentially Impacted', '104,000 customers'), with no
# scope, CVE, IOC or ATT&CK technique. The existing legs do not see it: the
# leak-claim leg needs a claim marker in the headline, and the zero-delta /
# repeat-demote legs need echoes or a digest streak.
#
# Bounded below the digest's 3.3 gate and conservative by construction:
#   - exactly ONE distinct source host in the 48h window and no
#     corroboration anywhere in the story;
#   - no CVE id (story field OR named in coverage), no CVSS in prose,
#     no KEV, no IOC (citation hosts stripped before prose_lint._has_ioc),
#     no ATT&CK technique id, and severity below COUNT_ONLY_EXEMPT_SEV —
#     so KEV- or CVSS-grounded stories never lose rank;
#   - the event text is DOMINATED by a victim/impact count: the count phrase
#     is in the title or appears >= COUNT_ONLY_MIN_PHRASES times;
#   - at most a 25% cut (COUNT_ONLY_FACTOR), shown as count_only +
#     count_only_penalty in the breakdown. Replaying the nine days of digest
#     overrides fires on 4 demotes and ZERO promotes (5 demotes / 0 promotes
#     with a single count phrase), so the term separates the class cleanly.
COUNT_ONLY_FACTOR = 0.75
COUNT_ONLY_MIN_PHRASES = 2
COUNT_ONLY_EXEMPT_SEV = 4.5
COUNT_ONLY_PHRASE_RE = re.compile(
    r"\b\d[\d,.]*\+?\s*(?:million|billion|thousand)?[\s-]+"
    r"(?:(?:potentially|possibly|approximately|about|over|nearly|up to|"
    r"estimated)\s+)*"
    r"(?:affected|impacted|notified|records?|individuals?|customers?|"
    r"users?|people|victims?|accounts?|patients?|employees?|members?|"
    r"clients?)\b", re.I)


def _is_count_only_notice(story, events, refs, now, text, sev, kev):
    """True for a single-host, count-dominated notice with no grounded signal.

    Reuses _source_domains / _named_cves here and prose_lint's CVE_RE,
    ATTACK_RE and _has_ioc — no second rule engine.
    """
    from prose_lint import ATTACK_RE, CVE_RE, _has_ioc
    if kev or sev >= COUNT_ONLY_EXEMPT_SEV or CVSS_TEXT_RE.search(text):
        return False
    if story.get("cves") or CVE_RE.search(text):
        return False
    if (story.get("n_sources") or len(story.get("sources") or [])) > 1:
        return False
    inwin, hosts = [], set()
    for ref in refs:
        e = events.get(ref["event_id"])
        if not e:
            continue
        dt = _parse_dt(e.get("published_at") or "")
        try:
            in_window = (dt is None
                         or (now - dt).total_seconds() < VELOCITY_WINDOW_H * 3600)
        except TypeError:  # naive event timestamp: stay conservative
            in_window = True
        if in_window:
            inwin.append(e)
            hosts |= _source_domains(e)
    if not hosts:
        hosts = {h for s in (story.get("sources") or [])
                 for h in _source_domains({"source": s})}
    if len(hosts) != 1:
        return False
    parts = [story.get("title") or ""]
    for e in inwin:
        parts.append(e.get("title") or "")
        parts.append((e.get("content_md") or "")[:4000])
    notice = " ".join(parts)
    if ATTACK_RE.search(notice) or any(_named_cves(e) for e in inwin):
        return False
    clean = notice.lower()
    for h in hosts:
        clean = clean.replace(h, " ")
    if _has_ioc(clean):
        return False
    return (bool(COUNT_ONLY_PHRASE_RE.search(story.get("title") or ""))
            or len(COUNT_ONLY_PHRASE_RE.findall(notice)) >= COUNT_ONLY_MIN_PHRASES)


# Keys the SSG "Why this score" template renders from a score breakdown.
# A story missing any of these raises a jinja UndefinedError that aborts the
# whole site build, so the store writers (merge / repair_dedupe / triage)
# backfill defensively. recency is a temporal MULTIPLIER, so its neutral
# fallback is 1.0 (no decay), not 0.0 (which would zero the score).
SB_KEYS = ("base", "breadth", "authority", "severity", "velocity",
           "pickup", "recency", "reddit", "kev", "epss", "n_sources",
           "kev_add_bonus", "freshness_bonus", "stale_advisory_echo",
           "stale_advisory_excluded")
SB_DEFAULTS = {k: (1.0 if k == "recency"
             else (False if k in ("kev", "stale_advisory_echo")
             else (0 if k == "n_sources" else 0.0))) for k in SB_KEYS}


def backfill_score_breakdown(story):
    """Guarantee story['score_breakdown'] carries every key the SSG 'Why this
    score' template renders, so a stale or exception-produced breakdown can
    never raise jinja UndefinedError and abort the build. Preserves existing
    values; backfills only missing keys from SB_DEFAULTS."""
    sb = story.get("score_breakdown")
    if not isinstance(sb, dict):
        sb = {}
        story["score_breakdown"] = sb
    for k in SB_KEYS:
        if k not in sb:
            sb[k] = SB_DEFAULTS[k]
    return story


def _demote_streaks(digests_dir=None):
    """slug -> consecutive-demote streak, from the digest override history.

    Thin cached adapter around digest_candidates.load_demote_streaks (the ONE
    streak rule engine, shared with the bench/promote pool). Lazy import:
    digest_candidates imports score at module load, and a scores run touches
    thousands of stories, so loading 230 digest JSONs per story is out of the
    question. Cache key follows the newest digest file's name + mtime, so a
    newly published digest invalidates it in a long-lived process.
    """
    from digest_candidates import DIGESTS_DIR, load_demote_streaks
    digests_dir = digests_dir or DIGESTS_DIR
    files = glob.glob(os.path.join(digests_dir, "*.json"))
    newest = max(files, key=lambda f: (os.path.basename(f),
                                       os.path.getmtime(f)), default=None)
    key = (digests_dir, newest, os.path.getmtime(newest) if newest else 0)
    if key not in _REPEAT_DEMOTE_STREAK_CACHE:
        _REPEAT_DEMOTE_STREAK_CACHE.clear()
        _REPEAT_DEMOTE_STREAK_CACHE[key] = load_demote_streaks(digests_dir)
    return _REPEAT_DEMOTE_STREAK_CACHE[key]


def update_peak(story, sc):
    """High-water mark: the best score a story has ever reached.

    The published score decays with a 36h half-life, so a cooled story is
    indistinguishable from one that never mattered — nothing downstream
    (cold-tier freezing, best-of surfaces, REVISIT picks) can tell them
    apart. peak_score/peak_at are written by every store rescoring path
    (merge + triage apply) and never decrease. Callers pass the hot_score
    dict (or a bare number) on SUCCESS paths only — the exception fallbacks
    that preserve stale breakdowns must not touch the peak either.
    """
    score = float(sc.get("score", 0.0)) if isinstance(sc, dict) else float(sc)
    peak = float(story.get("peak_score") or 0.0)
    if score > peak:
        story["peak_score"] = round(min(10.0, score), 2)
        story["peak_at"] = datetime.now(timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
    elif "peak_score" not in story:
        # First touch on a pre-peak story: stamp the current (decayed) value
        # so the field exists everywhere; backfill_peaks.py raises old peaks.
        story["peak_score"] = round(min(10.0, peak), 2)


def undecayed_score(breakdown):
    """The score a breakdown would produce with recency = 1.0 (no decay).

    score = (breadth + authority + severity + velocity + pickup) * recency
    + community, and the breakdown carries `base` = the parenthesized sum,
    so the undecayed value is base + reddit. Used by the one-off peak
    backfill to give pre-existing stories an honest high-water mark.
    """
    if not isinstance(breakdown, dict):
        return 0.0
    base = breakdown.get("base")
    if base is None:
        base = sum(breakdown.get(k, 0.0) or 0.0 for k in
                   ("breadth", "authority", "severity", "velocity", "pickup"))
    reddit = breakdown.get("reddit") or 0.0
    return round(min(10.0, float(base) + float(reddit)), 2)


_cve_store = None


def _load_cve_store():
    """CVSS base score + KEV status per CVE from kevrichment's local NVD store,
    falling back to engine/data/nvd-info.json (CVSS for store CVEs not yet
    enriched by kevrichment — e.g. fresh research CVEs). KEV status is
    kevrichment-only; the fallback never asserts kev."""
    global _cve_store
    if _cve_store is not None:
        return _cve_store
    store = {}
    if os.path.isdir(KEV_DIR):
        for f in glob.glob(os.path.join(KEV_DIR, "*.json")):
            cve = os.path.basename(f)[:-5].upper()
            d = json.load(open(f))
            store[cve] = {"cvss": d.get("cvss_v3_base_score"),
                          "kev": bool(d.get("kev_date_added")),
                          "kev_date_added": d.get("kev_date_added")}
    nvd_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "data", "nvd-info.json")
    if os.path.exists(nvd_path):
        nvd = json.load(open(nvd_path))
        for cve, info in nvd.items():
            cvss = (info.get("cvss") or {}).get("score")
            if cve.upper() not in store and cvss:
                store[cve.upper()] = {"cvss": cvss, "kev": False}
    _cve_store = store
    return store


def _cvss_band(best):
    """Severity band for a CVSS base score (0.5-4.5 of the 0-5 severity
    factor). Factored out of _cvss_severity so hot_score can apply the SAME
    band to a CVSS the coverage text states but the local store lacks
    (2026-10-13 decision fc3f6e00a8d9 — see CVSS_TEXT_RE)."""
    if best >= 9.0:
        return 4.5
    if best >= 7.0:
        return 3.5
    if best >= 4.0:
        return 2.5
    if best > 0:
        return 1.5
    return 1.0            # CVE present but not in the local store


def _cvss_severity(cves):
    """(cvss-band, kev flag, epss bonus, newest KEV add date) across CVEs.

    The EPSS bonus comes from the kevrichment records (daily bulk refresh,
    kevrichment/epss.py): +0.4 at exploitation probability >= 0.5, +0.2 at
    >= 0.1 — a CVE the model expects to be exploited any day now is worth
    more attention than its CVSS alone admits. Records without an enriched
    score (not yet refreshed) contribute 0.

    The fourth value keeps the DATE instead of reducing kevrichment's
    kev_date_added to a bool (2026-12-19 audit Rec 2): hot_score needs the
    newest KEV addition across the story's CVEs to time-box its bonus.
    """
    store = _load_cve_store()
    if not cves:
        return 0.5, False, 0.0, None
    best = 0.0
    kev = False
    epss = 0.0
    kev_added = None
    for c in cves:
        info = store.get(c.upper())
        if info:
            best = max(best, info.get("cvss") or 0.0)
            kev = kev or info.get("kev")
            added = info.get("kev_date_added")
            if added and (kev_added is None or str(added) > kev_added):
                kev_added = str(added)
            e = info.get("epss")
            if isinstance(e, (int, float)):
                epss = max(epss, e)
    bonus = 0.4 if epss >= 0.5 else (0.2 if epss >= 0.1 else 0.0)
    return _cvss_band(best), kev, bonus, kev_added


# ── disclosure identity from NAMED CVEs (2026-10-23 audit Recommendation 3,
# owner decision 2e4fa50d91a0). is_rereport's CVE-anchored leg only looked at
# each event's `cves` field and title, so an outlet re-tell that names the
# already-covered CVE in its BODY — or a founding event whose body names it
# while its title does not — was read as a NEW disclosure (GitLab
# CVE-2026-110264, Node.js Brotli, Splunk SVD-2026-1001/1011, all seven of the
# 2026-10-23 demote class). The identity is whatever CVEs the coverage
# actually NAMES, in title or lede, on both sides of the comparison. Bounded
# to the first CVE_BODY_CHARS of the body so a footer/roundup link list at the
# end of an article cannot manufacture identity.
CVE_BODY_CHARS = 600


def _named_cves(ev):
    """CVE ids an event names: its `cves` field plus CVEs in its title and the
    lede of its body (bounded — see CVE_BODY_CHARS)."""
    from merge import CVE_RE
    out = {str(c).upper() for c in (ev.get("cves") or [])}
    out |= {c.upper() for c in CVE_RE.findall(ev.get("title") or "")}
    out |= {c.upper() for c in
            CVE_RE.findall((ev.get("content_md") or "")[:CVE_BODY_CHARS])}
    return out


def _victim_counts(text):
    """Normalized victim-count phrases in a text (a set, for delta compare)."""
    return {re.sub(r"\s+", " ", m.group(0).lower().strip())
            for m in VICTIM_COUNT_RE.finditer(text or "")}


def _ioc_values(text):
    """IOC values named in a text (public IPs / hosts / hashes, precision-
    filtered by engine/ioc). Lazy import: score is imported by merge and
    triage, so it must not grow a module-level dependency of its own."""
    if not text:
        return set()
    import ioc
    return set(ioc.extract_from_text(text))


def _aliased_discriminators(disc, title=None):
    """Discriminators plus canonical campaigns NAMED in the RAW title.

    The data-driven alias table (engine/campaign_aliases.json) makes
    GhostAction and wfx-loot ONE identity at the score's echo floors: a
    wfx-loot re-tell of a GhostAction story is a re-report, not a new actor.
    Aliasing must be phrase-aware on the raw title: a token set alone reduces
    'ghost action' to generic words ('ghost', 'action') and folds unrelated
    headlines ('Ghost CMS', 'class action', 'GitHub Action RCE') into the
    campaign (2026-12-11 review of #256).
    """
    from merge import campaign_tokens
    return set(disc or ()) | campaign_tokens(title or "")


def _actor_tokens(disc, title=None):
    """Known actors in a token set, plus campaigns named in the raw title."""
    from merge import ACTOR_TOKENS, _actor_norm, campaign_tokens
    out = _actor_norm(disc or ()) & ACTOR_TOKENS
    if title:
        out |= campaign_tokens(title)
    return out


def _prior_actor_tokens(prior_events):
    """Actor/campaign tokens named by the story's prior event titles."""
    from merge import title_discriminators
    out = set()
    for p in prior_events:
        p_title = p.get("title") or ""
        out |= _actor_tokens(title_discriminators(p_title), p_title)
    return out


def _source_domains(event):
    """Hosts that are the event's own CITATION, never an indicator: the
    article URL's host and the credited source domain.

    Sanitized bodies carry the citation as "https:// <host>/<path>" — a space
    after the scheme — so ioc.extract_from_text's URL strip never sees a URL
    and the HOST lands in _ioc_values as a bare domain. Every such event then
    looked like it carried a "new IOC" against every prior that did not quote
    the same outlet, which silently disabled the zero-delta leg for exactly
    the re-tells it exists to catch (2026-10-25 audit Issue 2 + Rec 2,
    decision 18586e7f4b21: the PHP2Shell re-tells from the-independent.com and
    alternativeto.net were delta-free apart from their own citation host).
    """
    out = set()
    for raw in (event.get("url") or "", event.get("source") or ""):
        host = raw.strip().lower()
        if not host:
            continue
        if "//" in host:
            host = host.split("//", 1)[1]
        host = host.split("/", 1)[0].split(":", 1)[0]
        if host.startswith("www."):
            host = host[4:]
        if host:
            out.add(host)
    return out


def _repost_delta(event, prior_events, disc, index=None):
    """True when a repost stub still carries a genuine new development: a new
    actor attribution, a new victim count, or a new IOC. A new CVE is settled
    by is_rereport before this runs. False = zero-delta echo (see
    REPOST_STUB_RE).

    `index` is hot_score's incremental _StoryIndex: the same answer, without
    re-scanning every prior event on every event (see _StoryIndex)."""
    prior_actor = (index.actor_tokens if index is not None
                   else _prior_actor_tokens(prior_events))
    if _actor_tokens(disc, event.get("title") or "") - prior_actor:
        return True
    text = (event.get("title") or "") + " " + (event.get("content_md") or "")
    if index is not None:
        prior_victims, prior_iocs = index.victim_counts, index.ioc_values
    else:
        prior_text = " ".join((p.get("title") or "") + " "
                              + (p.get("content_md") or "")
                              for p in prior_events)
        prior_victims, prior_iocs = (_victim_counts(prior_text),
                                     _ioc_values(prior_text))
    if _victim_counts(text) - prior_victims:
        return True               # a new victim count
    # The event's own citation host is not an observable (see _source_domains).
    return bool(_ioc_values(text) - prior_iocs - _source_domains(event))


def _echo_is_zero_delta(event, prior_events, index=None):
    """True when a re-report event adds NOTHING the story doesn't carry.

    is_rereport() has already settled identity (the event re-tells covered
    material); this is the delta question, answered by _repost_delta — the
    exact test the rd: stub leg uses, generalized to EVERY outlet re-report
    (2026-10-20 owner decision ed6b7366c2ec). One delta engine, two
    application points: new actor attribution, new victim count, or new IOC
    means the echo still carries a development; a new CVE is settled before
    this runs (is_rereport returns False for new-CVE events).
    """
    from merge import title_discriminators
    disc = title_discriminators(event.get("title") or "")
    return not _repost_delta(event, prior_events, disc, index=index)


def _earliest_primary_advisory(refs, events):
    """Oldest dated GHSA / vendor security-advisory event on the story.

    Backfill events count here: a desk backfill of the original GHSA is the
    primary advisory source even though kind=='backfill' (founding-date rules
    exclude backfills to protect first-day burst velocity, which is the
    opposite of what this guard needs).
    """
    dts = []
    for ref in refs:
        e = events[ref["event_id"]]
        url = e.get("url") or ""
        if not PRIMARY_ADVISORY_URL_RE.search(url):
            continue
        dt = _parse_dt(e.get("published_at") or "")
        if dt is not None:
            dts.append(dt)
    return min(dts) if dts else None


def _is_low_trust_cve_echo(event):
    """True for a CVE-bot/CVE-listing echo (radar.offseq.com, a
    /cve/<id> bot-campaign link, or an equivalent low-trust CVE listing)."""
    url = event.get("url") or ""
    return bool(_source_domains(event) & LOW_TRUST_CVE_ECHO_HOSTS
                or CVE_BOT_LINK_RE.search(url)
                or BOT_CAMPAIGN_RE.search(url))


def _stale_advisory_echo(event, prior_events, index, earliest_advisory_dt, ev_dt):
    """True when `event` only re-anchors a long-disclosed advisory via a
    low-trust CVE-bot echo or a freshly assigned CVE tag with no real delta
    (see STALE_ADVISORY_MIN_AGE_DAYS). `index` is the prior-only _StoryIndex,
    so `index.cves` is the covered CVE baseline before this event."""
    if earliest_advisory_dt is None or ev_dt is None:
        return False
    if (ev_dt - earliest_advisory_dt).total_seconds() \
            < STALE_ADVISORY_MIN_AGE_DAYS * 86400:
        return False
    new_cve_tag = bool(_named_cves(event) - index.cves)
    if not (_is_low_trust_cve_echo(event) or new_cve_tag):
        return False
    from merge import title_discriminators
    title = event.get("title") or ""
    text = title + " " + (event.get("content_md") or "")[:CVE_BODY_CHARS]
    if FIXED_VERSION_RE.search(text):
        return False          # a real fixed version: a genuine development
    disc = _aliased_discriminators(title_discriminators(title), title)
    return not _repost_delta(event, prior_events, disc, index=index)


def _parse_dt(value):
    """published_at -> aware datetime, or None when unusable."""
    try:
        return datetime.fromisoformat((value or "").replace("Z", "+00:00"))
    except ValueError:
        return None


class _StoryIndex:
    """The story's covered material, accumulated ONE event at a time.

    The per-event legs need views over everything the story already carries:
    the covered-subject token profile, the actor/victim/IOC baseline the delta
    test subtracts, and the founding date the first-day burst rule measures
    from. Recomputing those from `prior_events` inside every leg is quadratic
    and measured 5x the runtime on the 427-event PHP2Shell story (45s vs 9s),
    so hot_score maintains the same facts incrementally here and passes the
    index down. Direct callers of is_rereport/_echo_is_zero_delta may omit it;
    the legs then compute from `prior_events` and return identical answers.
    """
    __slots__ = ("n", "subject_counts", "founding_at", "cves",
                 "actor_tokens", "victim_counts", "ioc_values")

    def __init__(self):
        self.n = 0                  # covered events seen
        self.subject_counts = {}    # token -> titles carrying it
        self.founding_at = None     # oldest non-backfill published_at
        self.cves = set()           # named CVEs, for the cross-digest leg
        self.actor_tokens = set()
        self.victim_counts = set()
        self.ioc_values = set()

    def add(self, event):
        """Fold one covered event into the index.

        Returns the CVE / actor / victim-count / IOC facts it ADDED over the
        material already carried, so hot_score can tell a fresh development
        from a restatement without re-scanning all prior events. Same fact
        engine as `_repost_delta` (the citation host is never an observable).
        """
        from merge import title_discriminators
        title = event.get("title") or ""
        for t in _aliased_discriminators(
                title_discriminators(title, ECHO_TOKEN_MIN), title):
            self.subject_counts[t] = self.subject_counts.get(t, 0) + 1
        self.n += 1
        text = title + " " + (event.get("content_md") or "")
        ev_cves = _named_cves(event)
        ev_actors = _actor_tokens(title_discriminators(title), title)
        ev_victims = _victim_counts(text)
        ev_iocs = _ioc_values(text)
        added = (ev_cves - self.cves, ev_actors - self.actor_tokens,
                 ev_victims - self.victim_counts,
                 ev_iocs - self.ioc_values - _source_domains(event))
        self.cves |= ev_cves
        self.victim_counts |= ev_victims
        self.ioc_values |= ev_iocs
        self.actor_tokens |= ev_actors
        if event.get("kind") != "backfill":
            dt = _parse_dt(event.get("published_at"))
            if dt is not None and (self.founding_at is None
                                   or dt < self.founding_at):
                self.founding_at = dt
        return added

    def young(self, ev_dt, min_gap_h):
        """The first-day burst rule over the accumulated founding date."""
        if ev_dt is None or self.founding_at is None:
            return False
        return (ev_dt - self.founding_at).total_seconds() < min_gap_h * 3600

    def subject_tokens(self, story_title):
        """The covered-subject profile (see SUBJECT_SHARE)."""
        return _subject_profile(self.subject_counts, self.n, story_title)


def _young(ev_dt, prior_events, min_gap_h):
    """True while the story's own non-backfill material is younger than
    `min_gap_h`: the first-day burst rule (legitimate pickup velocity, not
    echoes). Same window for the identity floors and the covered-subject leg;
    hot_score's _StoryIndex carries the same fact incrementally."""
    if ev_dt is None:
        return False
    founding = [_parse_dt(p.get("published_at")) for p in prior_events
                if p.get("kind") != "backfill"]
    founding = [d for d in founding if d is not None]
    return bool(founding) and \
        (ev_dt - min(founding)).total_seconds() < min_gap_h * 3600


def _subject_profile(counts, n_prior, story_title):
    """Covered-subject token set from `counts` (token -> number of covered
    event titles carrying it) over `n_prior` covered events."""
    from merge import title_discriminators
    floor = max(2, int(math.ceil(n_prior * SUBJECT_SHARE)))
    out = {t for t, c in counts.items() if c >= floor}
    if story_title:
        out |= _aliased_discriminators(
            title_discriminators(story_title, ECHO_TOKEN_MIN), story_title)
    return out


def _covered_subject_tokens(prior_events, story_title):
    """The subject the story's coverage repeats: title discriminators at
    ECHO_TOKEN_MIN carried by at least SUBJECT_SHARE of the covered events,
    plus the canonical headline's own tokens (see SUBJECT_SHARE). Campaign
    aliases are folded before counting, so one name cannot hide behind the
    other."""
    from merge import title_discriminators
    counts = {}
    for p in prior_events:
        p_title = p.get("title") or ""
        for t in _aliased_discriminators(
                title_discriminators(p_title, ECHO_TOKEN_MIN), p_title):
            counts[t] = counts.get(t, 0) + 1
    return _subject_profile(counts, len(prior_events), story_title)


def _covered_subject_echo(event, prior_events, disc, prior_cves, ev_dt,
                          story_title, min_gap_h, index=None):
    """True when `event` merely restates the subject a CVE-covering story has
    already been re-reported about (see SUBJECT_SHARE / decision
    18586e7f4b21). Identity is the covered subject; every delta the other
    legs honour keeps the event a development."""
    if not prior_cves or ev_dt is None:
        return False
    if index.young(ev_dt, min_gap_h) if index is not None \
            else _young(ev_dt, prior_events, min_gap_h):
        return False          # first-day burst: legitimate pickup velocity
    if _repost_delta(event, prior_events, disc, index=index):
        return False          # new actor / victim count / IOC
    ev_title = event.get("title") or ""
    if IN_WILD_RE.search(ev_title) and not any(
            IN_WILD_RE.search(p.get("title") or "") for p in prior_events):
        return False          # fresh exploitation confirmation
    if _kev_added(ev_title, event.get("content_md")) and not any(
            _kev_added(p.get("title") or "", p.get("content_md"))
            for p in prior_events):
        return False          # CISA KEV addition
    from merge import title_discriminators
    # The event's own link slug names the subject too: sanitized bodies break
    # URLs ("https:// wiz.io/blog/php2shell-php-rce") and _norm_tokens strips
    # whole URLs, so a chatter post whose LEDE is opinion still identifies the
    # advisory it is about through its link path. Dropping only the SCHEME
    # keeps the path words as tokens (2026-10-25 audit Issue 2: the wiz.io
    # AI-bottleneck post).
    text = " ".join((ev_title,
                     (event.get("content_md") or "")[:SUBJECT_BODY_CHARS],
                     event.get("url") or ""))
    text = re.sub(r"https?://\s*", " ", text, flags=re.I)
    tokens = title_discriminators(text, ECHO_TOKEN_MIN)
    subject_tokens = (index.subject_tokens(story_title) if index is not None
                      else _covered_subject_tokens(prior_events, story_title))
    return bool(tokens & subject_tokens)


def is_rereport(event, prior_events, *, low_jaccard=0.25, high_jaccard=0.55,
                min_gap_h=24, story_title=None, story_index=None,
                subject_echo=True):
    """True when `event` re-reports coverage the story already carries.

    Two identity signals, combined to fit the two echo shapes:
      - CVE-anchored (event's CVEs all already carried by the priors): the
        CVE set IS the disclosure identity, so ANY shared discriminator
        token with a prior event settles it. Same-CVE coverage days later
        is a re-report even when fully reworded; severity keeps KEV/CVSS
        and the digest's own KEV-recap clock still surfaces genuine KEV
        developments, while editorial wildcards remain the path for same-
        CVE stories that genuinely deserve the slate.
      - CVE-less (breach/claim stories): the headline is the only identity,
        so require near-identical wording (jaccard >= high_jaccard, >= 2
        shared tokens). A new victim or new claim shares the actor tokens
        but adds its own — that is a development, not an echo.
    Plus: the matched prior must be >= min_gap_h older — the first-day
    multi-outlet burst is legitimate pickup velocity, not echoes.

    Founding events (no priors) are never re-reports. KEV-add events are
    deliberately NOT special-cased here: severity carries the KEV flag
    regardless, and digest_candidates appends the KEV add date itself, so a
    suppressed KEV echo cannot hide a KEV development from the digest.

    2026-10-03 audit (2nd day recommending): this class explains most of the
    ~340 digest demote overrides (8 slugs overridden >= 3 times) — echoes
    reset the decay clock (merge stamps last_seen on every attach) and add
    48h velocity, so echo-only stories stayed on the slate until demoted by
    hand. Still dominant on 2026-10-13 (235 re-report/no-delta demotes, 77
    since Oct 1), so two legs were added (owner decision fc3f6e00a8d9):
      - the min_gap_h skip now protects ONLY first-day stories: while the
        story's own non-backfill material is younger than min_gap_h the
        burst rule works as before; once it is older, priors within 24h of
        the event are evaluated like any other (a day-2 pickup no longer
        dodges the identity floors just because it landed within 24h of
        yesterday's re-tell),
      - `story_title`: the canonical STORY headline is also an identity — a
        reworded outlet re-tell overlapping it (>= 2 shared discriminators,
        >= high_jaccard) is an echo of covered material even when no single
        prior matches. Off unless the caller passes it (hot_score does;
        digest_candidates keeps its EVOLVED semantics unchanged).
    Plus the zero-delta repost leg (2026-10-18 owner decision 6aad368c1a1b,
    audit Rec 1a): an `rd:` Reddit link-post is judged on the DELTA it
    carries, never on title overlap — its content is boilerplate, so how its
    headline tokenizes says nothing about whether the story developed. A stub
    with no new CVE, actor, victim count, or IOC is a zero-delta echo.

    `story_index` (optional) is hot_score's incremental _StoryIndex over the
    SAME priors: it answers the founding date, the actor/victim/IOC baseline
    and the covered-subject profile without re-scanning every prior per event.
    Omitted, those legs compute from `prior_events` — identical results.

    `subject_echo` (default TRUE) is the covered-advisory subject leg
    (2026-10-25 audit Issue 2 + Rec 2 — see SUBJECT_SHARE). It is on for the
    SCORE gate, which is the consumer the decision names and whose numbers it
    was measured on. digest_candidates passes False to keep its EVOLVED /
    development-clock semantics unchanged — same precedent as `story_title`:
    the leg reclassifies ~1.2k feed events across ~235 stories, and feeding
    that into the digest's dev clock is a digest-side policy change the owner
    note does not license. The digest still uses the CVE/title/stub legs.

    Pure: both arguments are event dicts; tokenization reuses merge's
    discriminator sets (lazy import — merge imports this module).
    """
    if not prior_events:
        return False
    from merge import title_discriminators, CVE_RE
    try:
        ev_dt = datetime.fromisoformat(
            (event.get("published_at") or "").replace("Z", "+00:00"))
    except ValueError:
        ev_dt = None
    ev_cves = _named_cves(event)
    prior_cves = set()
    for p in prior_events:
        prior_cves |= _named_cves(p)
    # Delta question is PRIOR-based, and a story's own `cves` set is
    # deliberately NOT the baseline: a story's CVE list also carries the CVEs
    # of its LATER events (hot_score scrubs them onto the story), so using it
    # would call every new disclosure "covered" and erase genuine developments.
    new_cves = ev_cves - prior_cves
    if ev_cves and new_cves:
        return False              # brings a new CVE: a development, not an echo
    ev_title = event.get("title") or ""
    disc = _aliased_discriminators(title_discriminators(ev_title), ev_title)
    # Zero-delta repost stub leg (2026-10-18 owner decision 6aad368c1a1b — see
    # REPOST_STUB_RE). Placed before the title floors on purpose: the stub is
    # content-free, so it must not earn velocity/pickup/recency by resembling
    # anything, and it must not dodge the rule by tokenizing thinly either.
    if REPOST_STUB_RE.match(event.get("id") or event.get("event_id") or ""):
        if _repost_delta(event, prior_events, disc, index=story_index):
            return False          # a genuine delta: a development
        return True               # content-free stub, no delta: zero-delta echo
    floor = low_jaccard if ev_cves else high_jaccard
    min_shared = 1 if ev_cves else 2
    # Covered-advisory subject echo (2026-10-25 audit Issue 2 + Rec 2, decision
    # 18586e7f4b21 — see SUBJECT_SHARE). Placed BEFORE the title floors and
    # the min_shared bail-out on purpose: this class is exactly the re-tell
    # whose headline tokenizes thinly ("Critical Vulnerability Alert: PHP
    # Core") or names the advisory's subject instead of a cve id, so neither
    # floor can see it. Every delta exempts (new CVE is settled above; actor /
    # victim / IOC / in-the-wild / KEV inside the leg). `subject_echo=False`
    # keeps a caller on the pre-decision legs (digest_candidates' dev clock).
    if subject_echo and _covered_subject_echo(event, prior_events, disc,
                                              prior_cves, ev_dt, story_title,
                                              min_gap_h, index=story_index):
        return True
    if len(disc) < min_shared:
        return False
    if ev_cves and not new_cves:
        # No-new-delta echo condition (2026-10-17 owner decision f5f2bc09664a,
        # audit Rec 2 re-report leg): a same-CVE disclosure is an echo ONLY
        # when it brings no new CVE, no new actor attribution, and no new
        # exploitation confirmation. Attribution or in-the-wild proof
        # emerging days later is a development the dev-clock must not erase;
        # a reworded outlet re-tell with none of the three stays an echo.
        if _actor_tokens(disc, ev_title) - _prior_actor_tokens(prior_events):
            return False          # new actor attribution: a development
        if IN_WILD_RE.search(ev_title) and not any(
                IN_WILD_RE.search(p.get("title") or "")
                for p in prior_events):
            return False          # fresh exploitation confirmation: ditto
        # CISA KEV addition (2026-10-23 audit Rec 3, owner decision
        # 2e4fa50d91a0): "Added to CISA's Known Exploited Vulnerabilities
        # catalog" for a CVE the story already covers is a development, not a
        # re-tell. Without this exemption the (correct) body-named CVE
        # identity below swallowed the KEV-addition events of actively
        # exploited stories and pulled their decay anchor back to the
        # founding week.
        if _kev_added(ev_title, event.get("content_md")) and not any(
                _kev_added(p.get("title") or "", p.get("content_md"))
                for p in prior_events):
            return False          # CISA KEV addition: a development
    # First-day burst protection: priors within min_gap_h are skipped ONLY
    # while the story's own founding material (desk backfills excluded — a
    # June backfill must not age a day-old story past the window) is younger
    # than min_gap_h. An old story gets no skip: day-2+ pickups of covered
    # material must clear the identity floors below.
    young = (story_index.young(ev_dt, min_gap_h) if story_index is not None
             else _young(ev_dt, prior_events, min_gap_h))
    for p in prior_events:
        if ev_dt is not None:
            try:
                p_dt = datetime.fromisoformat(
                    (p.get("published_at") or "").replace("Z", "+00:00"))
            except ValueError:
                p_dt = None
            if p_dt is None:
                continue
            if young and (ev_dt - p_dt).total_seconds() < min_gap_h * 3600:
                continue          # same-day burst: legitimate velocity
        p_title = p.get("title") or ""
        pdisc = _aliased_discriminators(
            title_discriminators(p_title), p_title)
        shared = disc & pdisc
        if ev_cves:
            # CVE identity already settles this is the same disclosure; any
            # shared token confirms it is not a tokenization fluke.
            if shared:
                return True
            continue
        if len(shared) < min_shared:
            continue
        union = disc | pdisc
        if union and len(shared) / len(union) >= floor:
            return True
    # Canonical-headline echo leg (old stories only — a first-day pickup
    # that resembles the canonical headline is normal coverage).
    if story_title and ev_dt is not None and not young and not new_cves:
        std = _aliased_discriminators(
            title_discriminators(story_title), story_title)
        if std:
            shared_t = disc & std
            if len(shared_t) >= 2 \
                    and len(shared_t) / len(disc | std) >= high_jaccard:
                return True
    return False


def hot_score(story, events, reddit_posts, now=None, demote_streaks=None):
    """Compute the CVSS-inspired hot score for a story. Returns a dict with the
    final score and every factor, for transparent display.

    `demote_streaks` defaults to the digest override history via
    _demote_streaks; tests and one-off rescoring passes may inject it.
    """
    if now is None:
        now = datetime.now(timezone.utc)
    parse = lambda iso: datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(timezone.utc)

    # breadth (repetition is weak evidence — cap low)
    breadth = 0.5 + 0.5 * min(3, max(0, story.get("n_sources", 0) - 1))

    # authority
    authority = max((AUTHORITY.get(d, DEFAULT_AUTHORITY) for d in story.get("sources", [])),
                    default=DEFAULT_AUTHORITY)

    # severity (real CVSS + KEV + content signals) — the dominant axis
    cves = story.get("cves", [])
    sev, kev, epss_bonus, kev_added = _cvss_severity(cves)
    title = (story.get("title") or "").lower()
    # Repost stubs are excluded from the scoring text (2026-10-18 decision
    # 6aad368c1a1b): their "content" is the outlet headline wrapped in Reddit
    # boilerplate, so it must not mint severity signals or the corroborated-
    # novelty bonus for a story the stub did not develop.
    body_text = " ".join(
        events.get(r["event_id"], {}).get("content_md", "")
        for r in story.get("events", [])
        if not REPOST_STUB_RE.match(r["event_id"] or ""))[:4000].lower()
    text = title + " " + body_text
    # CVSS the coverage states but the local NVD store lacks (research CVEs
    # missing from kevrichment/nvd-info) — same band, so an "unpatched CVSS
    # 10" story can no longer sit at sev 1.0 and under-rank (2026-10-13).
    text_cvss = max((float(m) for m in CVSS_TEXT_RE.findall(text)), default=0.0)
    if text_cvss:
        sev = max(sev, _cvss_band(text_cvss))
    signals = sum(w for rx, w in SIGNALS if rx.search(text))
    # high-impact weights (2026-10-13 owner decision fc3f6e00a8d9): explicit
    # extra weight for confirmed in-the-wild exploitation and unpatched
    # CVSS >= 9.0 flaws — the classes the digest agent keeps hand-promoting
    # as "score under-ranks high-impact" (35 overrides, 13 since Oct 1).
    impact = 0.0
    if kev or IN_WILD_RE.search(text):
        impact += IMPACT_IN_WILD
    if sev >= 4.5 and UNPATCHED_RE.search(text):
        impact += IMPACT_UNPATCHED_9
    # corroborated no-CVE novelty floor (2026-10-17, audit Rec 3 — see
    # NOVELTY_TTP_RE): outside SIGNAL_CAP so the shared signal bucket can't
    # absorb it, inside the 5.0 severity cap like every other weight.
    novelty = (NOVELTY_MULTI_SOURCE
               if (not cves and story.get("n_sources", 0) >= 2
                   and NOVELTY_TTP_RE.search(text)) else 0.0)
    severity = min(5.0, sev + (0.5 if kev else 0.0) + min(SIGNAL_CAP, signals)
                   + epss_bonus + impact + novelty)

    # velocity (events in last 48h) + the decay clock: RE-REPORT events
    # don't count (2026-10-03). Outlet echoes of already-carried coverage
    # used to reset the 36h half-life and stack velocity, keeping echo-only
    # stories on the digest slate until a manual demote; the dev clock now
    # runs on genuine developments only. Every story has >= 1 development
    # (founding events are never re-reports); events missing from `events`
    # keep the old behavior (skipped entirely).
    refs = sorted(
        (r for r in story.get("events", []) if r["event_id"] in events),
        key=lambda r: events[r["event_id"]].get("published_at") or "")
    dev_dts, n_rereports, n48 = [], 0, 0
    newest_event_dt = None   # any event, echoes included (freshness gate)
    zd48 = False       # a zero-delta outlet echo inside the window
    zd_only = True     # every in-window re-report so far carried no delta
    new_facts_48 = False  # a new CVE / actor / victim / IOC inside the window
    stale_excluded = 0    # stale-advisory bot/CVE-tag echoes excluded (Rec 1)
    earliest_advisory_dt = _earliest_primary_advisory(refs, events)
    prior = []
    # Every per-event leg reads the story's covered material (founding date,
    # actor/victim/IOC baseline, covered-subject profile). Accumulated once
    # per event, not re-derived per event: see _StoryIndex (quadratic
    # otherwise — 45s vs 9s on the 427-event PHP2Shell story).
    index = _StoryIndex()
    from merge import title_discriminators
    for ref in refs:
        e = events[ref["event_id"]]
        dt = parse(e["published_at"])
        in48 = (now - dt).total_seconds() < VELOCITY_WINDOW_H * 3600
        # Stale-advisory anchor guard (2026-12-06 Issue 1 / Rec 1): an in-
        # window low-trust CVE-bot echo or bare newly assigned CVE tag on an
        # advisory disclosed >14 days ago is NOT a development. Exclude it
        # from velocity, pickup, recency and the freshness gate; keep folding
        # it into the identity index so later events compare against the same
        # covered material.
        if in48 and _stale_advisory_echo(e, prior, index,
                                         earliest_advisory_dt, dt):
            stale_excluded += 1
            prior.append(e)
            index.add(e)
            continue
        if newest_event_dt is None or dt > newest_event_dt:
            newest_event_dt = dt
        if is_rereport(e, prior, story_title=story.get("title"),
                       story_index=index):
            n_rereports += 1
            if in48:
                if REPOST_STUB_RE.match(e.get("id") or e.get("event_id") or ""):
                    pass    # stubs are neutral: pinned to neither gain nor
                            # trigger rank (6aad368c1a1b) — no delta by
                            # construction (is_rereport settled it)
                elif _echo_is_zero_delta(e, prior, index=index):
                    zd48 = True   # an outlet echo restating covered facts
                else:
                    zd_only = False   # a re-report still carrying a real
                                      # delta: leave the story alone
        else:
            dev_dts.append(dt)
            if in48:
                n48 += 1
        prior.append(e)
        # AFTER the per-event legs: they subtract against the material the
        # story carried BEFORE this event (see _StoryIndex).
        added = index.add(e)
        if in48 and any(added):
            new_facts_48 = True   # the digest's repeat-demote verdict is spent
    velocity = min(2.0, 0.5 * n48)

    # incoherence (2026-10-23 audit Issue 1 + Rec 2, owner decision
    # 065758633baa — see INCOHERENT_MIN_SHARE): the title must be echoed by
    # at least a quarter of the event headlines. Reuses the ONE tokenization
    # this function already pays for: title_discriminators over the story
    # title plus each event title, at ECHO_TOKEN_MIN so 3-char product names
    # (PHP) still count.
    incoherent = False
    std = (title_discriminators(story.get("title") or "", ECHO_TOKEN_MIN)
           if len(refs) >= INCOHERENT_MIN_EVENTS else set())
    if std:
        echoing = 0
        for ref in refs:
            e = events[ref["event_id"]]
            if title_discriminators(e.get("title") or "", ECHO_TOKEN_MIN) & std:
                echoing += 1
        incoherent = (echoing / len(refs)) < INCOHERENT_MIN_SHARE

    # zero-delta demotion (2026-10-20 owner decision ed6b7366c2ec — see
    # ZERO_DELTA_FACTOR): the story's only recent movement is delta-free
    # outlet echoes and nothing genuine happened inside the window, so the
    # decayed base no longer rides the slate at full weight. The trigger is
    # the n48==0 check; zd48 requires an echo to demote FOR; zd_only keeps
    # delta-carrying re-reports out of the trigger. n_rereports (above)
    # already counts every echo, zero-delta ones included — the breakdown
    # tells the whole story: rereports N, zero_delta true, penalty X.
    zero_delta = zd48 and zd_only and n48 == 0

    # pickup speed: hours between the first and second GENUINE development —
    # echo events earn no pickup (2026-10-18 decision 6aad368c1a1b: a
    # zero-delta repost must never promote the rank), matching the velocity
    # and decay-anchor semantics above.
    pickup = 0.0
    ts = sorted(dev_dts)
    if len(ts) >= 2:
        gap_h = max(0.0, (ts[1] - ts[0]).total_seconds() / 3600)
        pickup = 0.6 * (2.718 ** (-gap_h / 24))

    # Incoherence cancels the breadth/velocity REWARD (2026-10-23 audit
    # Issue 1 + Rec 2, owner decision 065758633baa): repetition and a pile
    # of unrelated headlines must never pay, and the amount removed is shown
    # as incoherent_penalty instead of silently vanishing.
    incoherent_penalty = round(breadth + velocity, 2) if incoherent else 0.0
    base = breadth + authority + severity + velocity + pickup
    if incoherent:
        base -= incoherent_penalty

    # recency temporal multiplier — anchored to the newest GENUINE
    # development, not the newest echo (2026-10-03 re-report penalty)
    try:
        last_dev = max(dev_dts) if dev_dts else parse(story.get("last_seen") or "")
    except ValueError:
        last_dev = parse(story.get("last_seen") or "")
    hours = max(0, (now - last_dev).total_seconds() / 3600)
    recency = 2.718 ** (-hours / 36)

    # reddit community signal
    rmatch = 0.0
    sig = story.get("reddit_signal") or {}
    matched_at = sig.get("matched_at", "")
    if matched_at:
        try:
            fresh = parse(matched_at)
            if (now - fresh).total_seconds() < 7 * 86400:
                rmatch = 0.4
        except ValueError:
            pass
    if not rmatch:
        ev_urls = {e["url"].lower() for ref in story.get("events", [])
                   if (e := events.get(ref["event_id"])) and e["url"]}
        for r in reddit_posts:
            if r.get("article_url") and r["article_url"].lower() in ev_urls:
                rmatch = 0.4
                break
    reddit = min(1.5, rmatch)

    # Same-day NEW development (2026-12-18 audit Rec 3, decision
    # 3682d2b0dcb6): first_seen and the newest event share one UTC date,
    # AND that date is the scoring day. A story first seen earlier, or
    # whose newest event is from a prior day, gains nothing. Added to the
    # same pre-gate score as reddit.
    freshness_bonus = 0.0
    if newest_event_dt is not None and story.get("first_seen"):
        try:
            first_dt = parse(story["first_seen"])
            if (first_dt.date() == newest_event_dt.date()
                    and newest_event_dt.date() == now.date()):
                freshness_bonus = FRESHNESS_BUMP  # hard-capped constant
        except (ValueError, TypeError):
            freshness_bonus = 0.0

    # Post-hoc KEV add (2026-12-19 audit Rec 2, decision 2d0d114eb82f):
    # the addition date is a development even when no event text announces
    # it. Only an add AFTER the story's first UTC date counts; one at
    # disclosure is already priced into the founding score. Decay linearly
    # to zero at day 7 and cap at 0.7, then ADD to the same pre-gate score
    # the reddit bump uses (demote-side terms below stay untouched).
    kev_add_bonus = 0.0
    if kev_added and story.get("first_seen"):
        try:
            added_dt = parse(str(kev_added)[:10] + "T00:00:00+00:00")
            first_dt = parse(story["first_seen"])
            age_days = (now - added_dt).total_seconds() / 86400.0
            if (added_dt.date() > first_dt.date()
                    and 0 <= age_days < POST_HOC_KEV_WINDOW_DAYS):
                kev_add_bonus = min(POST_HOC_KEV_BONUS_CAP,
                                    POST_HOC_KEV_BONUS_CAP * (
                                        1.0 - age_days
                                        / POST_HOC_KEV_WINDOW_DAYS))
        except (ValueError, TypeError):
            kev_add_bonus = 0.0

    pre = min(10.0, base * recency + reddit + kev_add_bonus
              + freshness_bonus)
    score = round(pre, 1)
    zero_delta_penalty = 0.0
    if zero_delta:
        zero_delta_penalty = round(pre * (1.0 - ZERO_DELTA_FACTOR), 2)
        score = round(pre * ZERO_DELTA_FACTOR, 1)
    # single-source leak-site / actor claim (2026-10-23 audit Rec 3, owner
    # decision 2e4fa50d91a0): applied to the post-factors score, after
    # zero_delta, so an echo of an uncorroborated claim pays both.
    leak_claim = _is_leak_claim(story, authority)
    leak_claim_penalty = 0.0
    if leak_claim:
        leak_claim_penalty = round(score * (1.0 - LEAK_CLAIM_FACTOR), 2)
        score = round(score * LEAK_CLAIM_FACTOR, 1)
    # Single-source count-only breach notice (2026-11-28 audit Rec 2, decision
    # 169cc755320c): a bounded below-gate cut, after zero-delta/leak-claim so
    # the displayed penalty is the real reduction. KEV/CVSS-grounded stories
    # are exempt inside _is_count_only_notice.
    count_only = _is_count_only_notice(
        story, events, refs, now, text, sev, kev)
    count_only_penalty = 0.0
    if count_only:
        count_only_penalty = round(score * (1.0 - COUNT_ONLY_FACTOR), 2)
        score = round(score * COUNT_ONLY_FACTOR, 1)
    # Cross-digest repeat demotion (2026-11-19 audit Rec 3, decision
    # 0ecd4d1a7dc8). Apply last so the displayed penalty is the real cut.
    streaks = _demote_streaks() if demote_streaks is None else demote_streaks
    demote_streak = int(streaks.get(story.get("id") or story.get("slug"), 0) or 0)
    repeat_demote = (demote_streak >= REPEAT_DEMOTE_MIN_STREAK
                     and not new_facts_48)
    repeat_demote_penalty = 0.0
    if repeat_demote:
        repeat_demote_penalty = round(score * (1.0 - REPEAT_DEMOTE_FACTOR), 2)
        score = round(score * REPEAT_DEMOTE_FACTOR, 1)
    return {
        "score": score,
        "base": round(base, 2),
        "breadth": round(breadth, 2),
        "authority": round(authority, 2),
        "severity": round(severity, 2),
        "velocity": round(velocity, 2),
        "pickup": round(pickup, 2),
        "recency": round(recency, 2),
        "rereports": n_rereports,
        "zero_delta": zero_delta,
        "zero_delta_penalty": zero_delta_penalty,
        "incoherent": incoherent,
        "incoherent_penalty": incoherent_penalty,
        "leak_claim": leak_claim,
        "leak_claim_penalty": leak_claim_penalty,
        "count_only": count_only,
        "count_only_penalty": count_only_penalty,
        "demote_streak": demote_streak,
        "repeat_demote": repeat_demote,
        "repeat_demote_penalty": repeat_demote_penalty,
        "novelty": round(novelty, 2),
        "reddit": round(reddit, 2),
        "kev": kev,
        "epss": round(epss_bonus, 2),
        "kev_add_bonus": round(kev_add_bonus, 2),
        "freshness_bonus": round(freshness_bonus, 2),
        "stale_advisory_echo": stale_excluded > 0,
        "stale_advisory_excluded": stale_excluded,
        "n_sources": story.get("n_sources", 0),
    }
