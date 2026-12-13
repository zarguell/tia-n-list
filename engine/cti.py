#!/usr/bin/env python3
"""Tia N. List — CTI & Detection tier 1: record processing + ATT&CK coverage matrix.

Deterministic layer on top of LLM-authored CTI records (engine/data/cti/<slug>.json):
validates ATT&CK ids against the framework whitelist, computes confidence, and
aggregates technique coverage for the matrix renderer.

Coverage states:
  detection  - technique has >= 1 case AND a published detection (sigma/yara) — green
  case       - technique appears in >= 1 case, no detection published yet — amber (GAP)
  none       - technique not covered by any case — gray
"""
import glob
import json
import os
import re
from urllib.parse import urlsplit

ENGINE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ENGINE, "data")
CTI_DIR = os.path.join(DATA, "cti")
STORIES_DIR = os.path.join(DATA, "stories")
EVENTS_DIR = os.path.join(DATA, "events")
ATTACK_FILE = os.path.join(DATA, "attack", "techniques.json")
GROUNDING_SYNONYMS_FILE = os.path.join(
    DATA, "attack", "grounding-synonyms.json")

TACTIC_ORDER = ["reconnaissance", "resource-development", "initial-access", "execution",
                "persistence", "privilege-escalation", "stealth", "defense-impairment",
                "credential-access", "discovery", "lateral-movement", "collection",
                "command-and-control", "exfiltration", "impact"]

# 2026-11-12 audit Issue 2 / Rec 4: rewrite mills were being counted as
# independent CTI corroboration (secquill.com sat beside Huntress's primary
# post on the clickFix-chain record). Explicit host list only — no heuristic
# scoring of outlets. A record whose refs are ALL from these hosts is flagged
# for the CTI queue instead of being silently accepted as corroborated.
REWRITE_MILL_HOSTS = frozenset({"secquill.com", "infonewscyber.fr"})

# 2026-11-19 audit Issue 3 / Rec 7 (prevention half): an ATT&CK id existing in
# the whitelist is not evidence that the technique belongs in the record. The
# Overlord RAT record carried T1542 Pre-OS Boot while none of its ten events
# mentioned boot, UEFI, MBR or firmware — the id looked plausible beside the
# actor name. The gate below requires the technique name, a curated synonym,
# or a distinctive name token in the text of the record's OWN story events.
# Staged like prose_lint.SPECIFICITY_STAGE: "warn" (default) reports the whole
# corpus without quarantining; "hard" fails only records updated on/after the
# cutoff, so historical records stay visible as a backlog instead of blocking
# every publish until they are re-authored.
GROUNDING_STAGE_ENV = "CTI_TECHNIQUE_GROUNDING_STAGE"
GROUNDING_STAGE = (os.environ.get(GROUNDING_STAGE_ENV) or "warn").strip().lower()
GROUNDING_HARD_AFTER = "2026-11-19"
# Name tokens too generic to ground a technique on their own. The full name
# phrase and the curated synonyms still count.
GENERIC_TECHNIQUE_TOKENS = frozenset({
    "access", "account", "accounts", "application", "command", "component",
    "compromise", "control", "credential", "credentials", "data", "defense",
    "discovery", "execution", "external", "file", "files", "information",
    "local", "malicious", "modify", "process", "remote", "scripting",
    "service", "services", "software", "system", "tool", "tools", "valid",
    "web",
})


def load_techniques():
    data = json.load(open(ATTACK_FILE))
    return {t["id"]: t for t in data["techniques"]}


def load_records(cti_dir=CTI_DIR):
    records = {}
    if os.path.isdir(cti_dir):
        for f in glob.glob(os.path.join(cti_dir, "*.json")):
            r = json.load(open(f))
            records[r.get("story_id", os.path.basename(f)[:-5])] = r
    return records


def validate_records(records, *, stories_dir=STORIES_DIR, events_dir=EVENTS_DIR,
                     stage=None, hard_after=None, log=print):
    """Return publish-gate errors: schema, citations, unknown/ungrounded ids.

    The grounding arm is STAGED (see GROUNDING_STAGE): it reports every
    record whose technique is unsupported by its own event text, but only
    hard-fails records updated on/after ``hard_after`` when stage="hard".
    ``stories_dir``/``events_dir``/``log`` are seams for offline tests; the
    publish gate calls it with the real store.
    """
    tech = load_techniques()
    stage = stage or GROUNDING_STAGE
    hard_after = hard_after or GROUNDING_HARD_AFTER
    synonyms = load_grounding_synonyms()
    text_cache = {}
    ungrounded = []
    errs = []
    for sid, r in records.items():
        for t in r.get("attack", []):
            if t.get("id") not in tech:
                errs.append(f"cti {sid}: unknown technique {t.get('id')}")
        for key in ("story_id", "title", "actors", "malware", "campaigns", "cves",
                    "victim_sectors", "geography", "attack", "references", "detections",
                    "updated_at"):
            if key not in r:
                errs.append(f"cti {sid}: missing key {key}")
        for u in r.get("references", []):
            state = reference_state(u)
            if state == "bare":
                errs.append(f"cti {sid}: reference is a bare domain with no article "
                            f"path (a site root is not a citation): {u}")
            elif state == "truncated":
                errs.append(f"cti {sid}: reference slug is truncated mid-slug: {u}")
            elif state == "invalid":
                errs.append(f"cti {sid}: reference is not a URL string: {u!r}")

        if not r.get("attack"):
            continue                       # no techniques: nothing to ground
        story_id = str(r.get("story_id") or sid)
        if story_id not in text_cache:
            text_cache[story_id] = story_event_text(
                story_id, stories_dir=stories_dir, events_dir=events_dir)
        hits = technique_grounding_hits(r, text_cache[story_id],
                                        synonyms=synonyms, techniques=tech)
        if not hits:
            continue
        detail = "; ".join(f"{tid} {name}" for tid, name in hits)
        ungrounded.append((sid, detail))
        if stage == "hard" and str(r.get("updated_at") or "")[:10] >= hard_after:
            errs.append(f"cti {sid}: technique(s) not grounded in the record's own "
                        f"event text: {detail}")
    if ungrounded:
        sample = "; ".join(f"{sid}: {detail}" for sid, detail in ungrounded[:5])
        log(f"WARN cti technique grounding (stage={stage}): "
            f"{len(ungrounded)} of {len(records)} records would newly fail: {sample}")
    return errs


def load_grounding_synonyms(path=GROUNDING_SYNONYMS_FILE):
    """Curated phrase registry: technique id -> [plainly implied phrases].

    A missing/corrupt registry is an empty one: the exact ATT&CK name and
    distinctive name tokens still ground, so the gate degrades safely instead
    of failing every record.
    """
    try:
        data = json.load(open(path))
    except (OSError, ValueError):
        return {}
    return {k: [str(p) for p in v] for k, v in data.items()
            if k != "_about" and isinstance(v, list)}


def _norm_text(text):
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def _in_text(norm_text, phrase):
    """Word-prefix match: 'exploit' also matches 'exploited'/'exploitation'."""
    parts = [re.escape(p) for p in _norm_text(phrase).split()]
    if not parts:
        return False
    return re.search(r"\b" + r"\s+".join(parts), norm_text) is not None


def technique_grounding_hits(record, event_text, *, synonyms=None, techniques=None):
    """[(id, name)] whose name, curated synonym or distinctive token is absent.

    ``event_text`` is the text of the record's OWN story events (titles + body),
    never another record's text or the ATT&CK catalog description — a T1542
    must not pass because a different CTI case publishes a real bootkit.
    """
    synonyms = synonyms if synonyms is not None else load_grounding_synonyms()
    techniques = techniques if techniques is not None else load_techniques()
    text = _norm_text(event_text)
    hits = []
    for t in record.get("attack") or []:
        tid = str(t.get("id") or "")
        name = t.get("name") or (techniques.get(tid) or {}).get("name") or tid
        candidates = [name, (techniques.get(tid) or {}).get("name", "")]
        candidates += list(synonyms.get(tid) or [])
        candidates += [tok for tok in _norm_text(name).split()
                       if len(tok) >= 4 and not tok.isdigit()
                       and tok not in GENERIC_TECHNIQUE_TOKENS]
        if any(_in_text(text, c) for c in candidates if c):
            continue
        hits.append((tid, name))
    return hits


def story_event_text(sid, *, stories_dir=STORIES_DIR, events_dir=EVENTS_DIR):
    """Titles + bodies of the events attached to a story (redirect-aware).

    Merged-away stories keep only a `merged_into` pointer; follow it to the
    canonical story so a record absorbed on merge still sees its own events.
    Missing files are empty text: an ungroundable record is reported, never
    assumed grounded.
    """
    path = os.path.join(stories_dir, os.path.basename(sid) + ".json")
    seen = set()
    while path not in seen:
        seen.add(path)
        try:
            story = json.load(open(path))
        except (OSError, ValueError):
            return ""
        target = story.get("merged_into")
        if not target:
            break
        path = os.path.join(stories_dir, os.path.basename(str(target)) + ".json")
    else:
        return ""
    parts = []
    for ref in story.get("events") or []:
        eid = ref.get("event_id") if isinstance(ref, dict) else ref
        if not eid:
            continue
        base = os.path.join(events_dir, os.path.basename(str(eid)))
        try:
            meta = json.load(open(base + ".json"))
        except (OSError, ValueError):
            meta = {}
        try:
            body = open(base + ".md").read()
        except OSError:
            body = ""
        parts.append(str(meta.get("title") or "") + "\n" + body[:6000])
    return "\n".join(parts)


# A `references` entry is a CITATION: it has to resolve to an article, not to an
# outlet's front page. 2026-11-01 audit Issue 3 / Rec 2: 551 of 3,051 entries
# were bare domains and two were truncated mid-slug, which is why the
# ref-liveness sweep read "130 dead / 132 walled" on records that looked
# well-cited. States:
#   ok         - at least one path segment longer than a bare "/"
#   bare       - site root ("", "/", query/fragment only)
#   truncated  - the last path segment stops mid-slug (".../brevo-")
#   invalid    - not a string / unparseable
# A trailing "/" after a real segment is NOT truncation: SecurityWeek,
# ThreatFox and friends publish canonical article paths that way
# ("https://threatfox.abuse.ch/ioc/1973657/"), so only a path with NO segment
# at all counts as bare.
def reference_state(url):
    if not isinstance(url, str) or not url.strip():
        return "invalid"
    try:
        path = urlsplit(url.strip()).path
    except ValueError:
        return "invalid"
    segs = [s for s in path.split("/") if s]
    if not segs:
        return "bare"
    if segs[-1].endswith(("-", "_")):
        return "truncated"
    return "ok"


def rewrite_mill_host(url):
    """Return the listed rewrite-mill host this URL belongs to, else None.

    Host matching is exact or a subdomain, case/port/www insensitive;
    the URL must still be a string (invalid refs are left to reference_state).
    """
    if not isinstance(url, str):
        return None
    try:
        host = urlsplit(url.strip()).hostname
    except ValueError:
        return None
    if not host:
        return None
    host = host.lower().rstrip(".")
    for mill in REWRITE_MILL_HOSTS:
        if host == mill or host.endswith("." + mill):
            return mill
    return None


def reference_quality_flag(record):
    """Flag a record whose only references are rewrite-mill syndication.

    At least one primary / non-syndication reference must survive for the
    record to be accepted as independently corroborated. A mix (one primary
    plus one rewrite mill) passes; an empty list is honest and passes (see
    test_cti_refs.py). This is a QUEUE flag, not a publish-gate error:
    existing records are surfaced for repair, never deleted or rewritten.
    """
    refs = record.get("references") or []
    if not refs:
        return None
    mills = [m for u in refs if (m := rewrite_mill_host(u))]
    if len(mills) != len(refs):
        return None
    return ("rewrite-mill-only references (" + ", ".join(sorted(set(mills))) +
            "): no primary/non-syndication source corroborates this record")


def reference_quality_flags(records):
    """Queue payload: [{id, title, reason, references}] for flagged records."""
    return [{"id": sid, "title": r.get("title", ""),
             "reason": reason, "references": list(r.get("references") or [])}
            for sid, r in records.items()
            if (reason := reference_quality_flag(r))]


def confidence(record, card):
    """Deterministic confidence: reviewed (analysis exists) > corroborated
    (>=2 sources) > reported."""
    if card and card.get("analysis_html"):
        return "reviewed"
    if card and card.get("n_sources", 0) >= 2:
        return "corroborated"
    return "reported"


def build_matrix(records, cards_by_id, intel_for=None):
    """Tactic-ordered matrix: each technique with state + the cases covering it.
    A technique is 'detection' (green) when ANY covering case has a published
    detection (Sigma/YARA file); 'case' (amber) when covered but undetected.

    ``intel_for(sid)`` returns the artifacts a case publishes
    ({sigma, splunk, kql, yara} booleans; richer keys are passed through) so the
    coverage table can show which cases are worth a click and which open to an
    empty page (2026-11-13). Cases carrying intel sort first."""
    tech = load_techniques()
    technique_cases = {}
    for sid, r in records.items():
        intel = (intel_for(sid) if intel_for else {}) or {}
        for t in r.get("attack", []):
            technique_cases.setdefault(t["id"], []).append({
                "story_id": sid,
                "title": r.get("title", sid),
                "detection": bool(intel.get("sigma") or intel.get("yara")),
                "intel": intel,
            })
    for cases in technique_cases.values():
        cases.sort(key=lambda c: (-_intel_weight(c["intel"]), c["title"].lower()))
    matrix = []
    for tactic in TACTIC_ORDER:
        cols = [t for t in tech.values() if t["tactic"] == tactic]
        if not cols:
            continue
        rows = []
        for t in cols:
            cases = technique_cases.get(t["id"], [])
            detection = any(c["detection"] for c in cases)
            state = "detection" if detection else ("case" if cases else "none")
            rows.append({"id": t["id"], "name": t["name"], "state": state,
                         "n_cases": len(cases), "cases": cases})
        matrix.append({"tactic": tactic,
                       "tactic_name": cols[0]["tactic_name"],
                       "n_covered": sum(1 for r in rows if r["state"] != "none"),
                       "techniques": rows})
    return matrix


def _intel_weight(intel):
    """Ordering weight: detection content first, then indicators."""
    if not intel:
        return 0
    return (4 if intel.get("sigma") else 0) + (3 if intel.get("yara") else 0) \
        + (2 if intel.get("splunk") else 0) + (2 if intel.get("kql") else 0) \
        + (1 if intel.get("iocs") else 0)


def all_covered(matrix):
    """Flat list of covered techniques (id, name, tactic, cases + which have
    published detections) for the detail section."""
    order = {tac: i for i, tac in enumerate(TACTIC_ORDER)}
    out = []
    for tactic in matrix:
        for t in tactic["techniques"]:
            if t["state"] != "none":
                out.append({
                    **t, "tactic_name": tactic["tactic_name"],
                    "n_detections": sum(1 for c in t["cases"] if c["detection"]),
                })
    out.sort(key=lambda t: (order.get(t["tactic_name"].lower(), 99), t["id"]))
    return out
