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
from urllib.parse import urlsplit

ENGINE = os.path.dirname(os.path.abspath(__file__))
CTI_DIR = os.path.join(ENGINE, "data", "cti")
ATTACK_FILE = os.path.join(ENGINE, "data", "attack", "techniques.json")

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


def validate_records(records):
    """Return invalid technique ids (not in the whitelist) and schema errors."""
    tech = load_techniques()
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
    return errs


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
