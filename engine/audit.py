#!/usr/bin/env python3
"""Tia N. List — daily auditor: deterministic health/quality checks.

Emits JSON: {date, checks: {name: {ok, detail}}}. The LLM pass
(prompt-audit.txt) reads this, adds qualitative sampling of digest/analyses/
CTI records, and writes the human report to data/audits/<date>.md.

Every check is best-effort and never crashes the run — a failed check is a
data point, not a fatal error. Checks cover: the other automations' run
status (from the cronman job logs), digest/hourly/CTI freshness, queue
drain, store invariants, detection validity, live site, snapshot pin.
"""
import glob
import hashlib
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone

ENGINE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(ENGINE)
DATA = os.path.join(ENGINE, "data")
NOW = datetime.now(timezone.utc)
TODAY = NOW.strftime("%Y-%m-%d")

# the automations this site depends on, and where each writes its job log
# (cron schedules them directly on this host; the old OpenHands automation
# service API never existed here, so the keyless check passed vacuously for
# days — 2026-10-03 audit). CRONMAN_LOGS overrides the log root.
LOG_ROOT = os.environ.get(
    "CRONMAN_LOGS",
    os.path.join(os.path.expanduser("~"), "repos", "cronman", "logs"))
STATE_ROOT = os.environ.get(
    "CRONMAN_STATE",
    os.path.join(os.path.expanduser("~"), "repos", "cronman", "state"))
AUTOMATION_LOGS = {
    "hourly": os.path.join(LOG_ROOT, "cronman", "latest.log"),
    "digest": os.path.join(LOG_ROOT, "daily-digest", "latest.log"),
    "cti": os.path.join(LOG_ROOT, "cti-pass", "latest.log"),
    "safety_net": os.path.join(LOG_ROOT, "cronman", "latest.log"),
}
BASE_URL = "https://zarguell.github.io/tia-n-list"

checks = {}


def check(name, ok, detail):
    checks[name] = {"ok": bool(ok), "detail": str(detail)}


def sh(cmd, timeout=25, cwd=None):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=cwd).stdout
    except Exception as e:
        return f"ERR {e}"


def hourly_fresh_status(newest, now=None):
    """(ok, detail) for the newest event's published_at (2026-11-17 audit
    Issue 3 / Rec 4). A max timestamp in the FUTURE used to report a NEGATIVE
    age and pass, so a padded feed date could keep a stalled ingest green.
    Future is now its own distinct FAIL naming the date and the lead; a
    genuinely fresh store still passes on a non-negative age."""
    now = now or datetime.now(timezone.utc)
    if not newest:
        return False, "no events on disk"
    try:
        dt = datetime.fromisoformat(str(newest).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age_h = (now - dt).total_seconds() / 3600
    except Exception as e:
        return False, f"parse {newest}: {e}"
    if age_h < 0:
        return False, (f"newest event {newest} is in the future "
                       f"({-age_h:.0f}h ahead of now) — a future-dated event "
                       f"cannot prove the hourly engine is fresh")
    return age_h <= 26, f"newest event {newest} ({age_h:.0f}h old)"


# 1. digest published today
dp = os.path.join(DATA, "digests", TODAY + ".md")
if os.path.exists(dp):
    size = os.path.getsize(dp)
    check("digest_published", size > 600, f"exists, {size}B")
else:
    check("digest_published", False, f"missing {TODAY}.md")

# 2. hourly engine fresh: newest event + last commit
newest = ""
for f in glob.glob(os.path.join(DATA, "events", "*.json")):
    try:
        d = (json.load(open(f)).get("published_at") or "")[:19]
        if d > newest:
            newest = d
    except Exception:
        pass
fresh_ok, fresh_detail = hourly_fresh_status(newest, NOW)
check("hourly_fresh", fresh_ok, fresh_detail)

last = sh(["git", "log", "-1", "--format=%cI"], cwd=ROOT, timeout=10).strip()
if last and not last.startswith("ERR"):
    try:
        age_h = (NOW - datetime.fromisoformat(last)).total_seconds() / 3600
        check("last_commit", age_h <= 26, f"{last[:16]} ({age_h:.0f}h old)")
    except Exception:
        check("last_commit", False, f"unparsable {last}")
else:
    check("last_commit", False, "git log unavailable")


def qlen(path, key=None):
    try:
        d = json.load(open(path))
        return len(d.get(key, d)) if isinstance(d, dict) else len(d)
    except Exception:
        return -1


# both queues are written as {"stories": [...]} (cti_pass.py,
# repair_dedupe.py); audit_checks.queue_age already reads "stories".
# passing the wrong key made qlen fall back to len(dict) and report the
# top-level key count (2 / 1) instead of the pending backlog (15 / 49).
needs = qlen(os.path.join(DATA, "needs-analysis.json"), "stories")
ctiq = qlen(os.path.join(DATA, "cti-queue.json"), "stories")
iocc = qlen(os.path.join(DATA, "iocs-candidates.json"), "candidates")
check("analysis_queue", needs >= 0, f"{needs} pending")
check("cti_queue", ctiq >= 0, f"{ctiq} uncovered cases")
check("ioc_candidates", iocc >= 0, f"{iocc} new candidates")

# 3. store invariants: event refs resolve, cti story_ids exist
story_ids = set()
for f in glob.glob(os.path.join(DATA, "stories", "*.json")):
    try:
        story_ids.add(json.load(open(f))["id"])
    except Exception:
        pass
bad_refs = 0
for f in glob.glob(os.path.join(DATA, "stories", "*.json")):
    try:
        s = json.load(open(f))
        for r in s.get("events", []):
            if not os.path.exists(os.path.join(DATA, "events", r["event_id"] + ".json")):
                bad_refs += 1
    except Exception:
        pass
bad_cti = 0
for f in glob.glob(os.path.join(DATA, "cti", "*.json")):
    try:
        if json.load(open(f)).get("story_id") not in story_ids:
            bad_cti += 1
    except Exception:
        bad_cti += 1
check("store_invariants", bad_refs == 0 and bad_cti == 0,
      f"{bad_refs} bad event refs, {bad_cti} cti story_id mismatches")

# 4. detection validity (sigma check CLI + yara-x compile)
#
# 2026-10-21 audit Issue 8 + Rec 4 (owner decision d7d77d39b2fc): this block
# shelled out `sigma check` once per rule (157 rules, serial = 4-9 minutes on
# this store), so any bounded caller saw a FALSE audit failure (the 10-21
# audit's 300s foreground attempt had to be re-run detached). It is now ONE
# batched pass (same CLI, same files, ~3s). Verdict semantics are unchanged:
# `sigma check` fails only on PARSE errors (validation issues pass by default,
# -i/--pass-on-issues), so a clean batch means zero failing rules; when the
# batch reports a failure the ORIGINAL per-rule loop attributes it, so the
# reported count is exactly what the old code produced. The explicit file
# list (not the directory) keeps the batch scope identical to the glob —
# `sigma check <dir>` recurses with -P '*.yml' by default and would silently
# validate nothing in a directory of *.sigma rules.
def _sigma_failing(files):
    """Count failing Sigma rules: one batched `sigma check`, per-rule loop
    only to attribute a failure the batch already reported."""
    if not files:
        return 0
    try:
        r = subprocess.run(["sigma", "check", *files], capture_output=True,
                           text=True, timeout=600)
        if r.returncode == 0:
            return 0
    except Exception:
        pass                     # timeout/crash: fall back to per-rule
    bad = 0
    for f in files:
        try:
            if subprocess.run(["sigma", "check", f], capture_output=True,
                              text=True, timeout=25).returncode != 0:
                bad += 1
        except Exception:
            bad += 1
    return bad


sigma_bad = 0
if shutil.which("sigma"):
    sigma_bad = _sigma_failing(sorted(
        glob.glob(os.path.join(DATA, "cti", "*.sigma"))))
else:
    sigma_bad = -1
check("sigma_valid", sigma_bad == 0, "sigma-cli missing" if sigma_bad == -1 else f"{sigma_bad} failing rules")

yara_bad = 0
try:
    import yara_x
    for f in glob.glob(os.path.join(DATA, "cti", "*.yara")):
        try:
            yara_x.compile(open(f).read())
        except Exception:
            yara_bad += 1
except Exception:
    yara_bad = -1
check("yara_valid", yara_bad == 0, "yara-x missing" if yara_bad == -1 else f"{yara_bad} failing rules")

# 5. the automations' run status, from their job logs (cron schedules them
# directly on this host; the old OpenHands service API never existed here, so
# the keyless check passed vacuously for days — 2026-10-03 audit). The pure
# parser lives in audit_checks (pinned by test_audit.py). Only the core
# three can fail the check — safety_net (the 15-min KEV sentinel) only acts
# inside CISA's window, so its age is informational.
import audit_checks as _ac  # noqa: E402
run_status = {}
for name, path in AUTOMATION_LOGS.items():
    st, detail = _ac.automation_status(path, NOW)
    run_status[name] = detail if st == "COMPLETED" else f"{st}: {detail}"
core_failed = [n for n in ("hourly", "digest", "cti")
               if run_status[n].startswith(("FAILED", "MISSING", "STALE"))]
check("automation_runs", not core_failed,
      "; ".join(f"{k}: {v}" for k, v in run_status.items()))

# 6. live site + snapshot pin (digest URL = latest EXISTING digest, so the
# check is timing-robust — the auditor runs after the digest, but this
# tolerates a missed day and still flags total staleness)
digest_dates = [os.path.splitext(os.path.basename(f))[0] for f in glob.glob(os.path.join(DATA, "digests", "*.md"))]
latest_digest = max(digest_dates) if digest_dates else TODAY
pages = ["/", "/stories/", "/cti/", "/cti/iocs/", "/cti/snapshots/latest.json", f"/daily/{latest_digest}/"]
bad_pages = []
for p in pages:
    code = sh(["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "--max-time", "20", BASE_URL + p]).strip()
    if code != "200":
        bad_pages.append(f"{p}={code}")
check("live_site", not bad_pages, ", ".join(bad_pages) or f"{len(pages)}/{len(pages)} pages 200")

pin_ok = False
pin_detail = "err"
try:
    d = json.loads(sh(["curl", "-s", "--max-time", "20", BASE_URL + "/cti/snapshots/latest.json"]))["date"]
    man = json.loads(sh(["curl", "-s", "--max-time", "20", f"{BASE_URL}/cti/snapshots/{d}/manifest.json"]))
    bundle = sh(["curl", "-s", "--max-time", "20", f"{BASE_URL}/cti/snapshots/{d}/stix-bundle.json"])
    h = hashlib.sha256(bundle.encode()).hexdigest()
    pin_ok = h == man["files"]["stix-bundle.json"]["sha256"]
    pin_detail = f"{d} sha256 {'match' if pin_ok else 'MISMATCH'}"
except Exception as e:
    pin_detail = f"err {e}"
check("snapshot_pin", pin_ok, pin_detail)

# 7. coverage state
n_records = len(glob.glob(os.path.join(DATA, "cti", "*.json")))
n_sigma = len(glob.glob(os.path.join(DATA, "cti", "*.sigma")))
n_yara = len(glob.glob(os.path.join(DATA, "cti", "*.yara")))
covered = set()
for f in glob.glob(os.path.join(DATA, "cti", "*.json")):
    try:
        for t in json.load(open(f)).get("attack", []):
            covered.add(t["id"])
    except Exception:
        pass
check("coverage", True,
      f"{n_records} records, {len(covered)} techniques, {n_sigma} sigma, {n_yara} yara")

# 8. story fragmentation: one story split into several (the Patch Tuesday
# class). Signal: the same "patch tuesday"-family month group having more than
# one LIVE story. (CVE-overlap is NOT used — bulletin roundups list many CVEs,
# so shared CVEs produce false positives; this detector is deliberately
# precise, and the LLM quality sample catches anything subtler.)
# The roundup classifier lives in audit_checks.roundup_family (pinned by
# test_audit.py) — it rejects multi-topic digests and "V8 flaws"-style
# substring false positives.
import audit_checks as _ac  # noqa: E402
month_group = {}
for f in glob.glob(os.path.join(DATA, "stories", "*.json")):
    try:
        s = json.load(open(f))
    except Exception:
        continue
    if s.get("merged_into"):
        continue
    # roundup class: the monthly vendor batch. Literal "patch tuesday", OR a
    # numbered Windows-flaws roundup ("Microsoft Patches 398 Windows Flaws..."
    # is the same story and lacks "patch tuesday" — this is why the August
    # fragment was missed). The NUMBER requirement keeps meta-stories out
    # ("Expects More Security Updates From AI-Discovered Flaws" is not a
    # roundup even though it mentions windows flaws).
    fam = _ac.roundup_family(s.get("title") or "")
    if not fam:
        continue
    # month from the first event's publish date (title may omit it)
    refs = s.get("events", [])
    month = "?"
    if refs:
        try:
            ev = json.load(open(os.path.join(DATA, "events", refs[0]["event_id"] + ".json")))
            month = (ev.get("published_at") or "")[:7]
        except Exception:
            pass
    key = f"{fam}/{month}"
    month_group.setdefault(key, []).append(s["id"])
fragments = []
for key, sids in sorted(month_group.items()):
    if len(sids) > 1:
        fragments.append(f"{key} patch-tuesday: {len(sids)} live stories ({', '.join(s[:36] for s in sids)})")
check("fragmentation", not fragments, "; ".join(fragments[:8]) or "no duplicate-story fragments")

# ── 9-15. judgment-layer audit (2026-08-24): the triage-drift incident was
# invisible to output checks (site up, queues draining) because the judgment
# layer had no invariants. These sections audit the JUDGMENT: store dedup
# invariants, triage drift telemetry, adversarial sampling targets, digest
# override log, near-duplicate suspects, and creation trends. Pure functions
# live in audit_checks.py (pinned by test_audit.py).
import audit_checks as jc  # noqa: E402

_all_stories = jc.load_all_stories(DATA)
_ok, _detail, _ghosts = jc.dedup_invariants(_all_stories)
check("dedup_invariants", _ok, _detail)
_hok, _hdetail = jc.id_hygiene(DATA)
check("id_hygiene", _hok, _hdetail)
_atk_ok, _atk_detail = jc.attack_table_drift(
    os.path.join(DATA, "attack", "techniques.json"),
    os.path.join(DATA, "attack", "release-snapshot.json"))
check("attack_drift", _atk_ok, _atk_detail)
_tel_problems, _tel_info = jc.triage_telemetry(
    os.path.join(LOG_ROOT, "cronman"), os.path.join(DATA, "triage"), NOW)
check("triage_drift", not _tel_problems, "; ".join(_tel_problems) or _tel_info)
_worst_h, _qa_detail = jc.queue_age(DATA, _all_stories, NOW)
check("analysis_queue_age", _worst_h is None or _worst_h <= 48, _qa_detail)
_lang_hits = jc.language_scan(DATA)
check("language_scan", not _lang_hits, "; ".join(_lang_hits[:4]) or "no non-Latin script bleed")
_noise_p, _noise_info = jc.ingest_noise(
    DATA, NOW,
    raw_glob=os.path.join(STATE_ROOT, "social-collector", "raw", "toots-*.jsonl"))
check("ingest_noise", not _noise_p, "; ".join(_noise_p[:4]) or "sources clean")

# ── score-0 duplicate backlog sweep (2026-10-20 owner decision eda9f1100d5d,
# audit Rec 3): explicit, logged step run BEFORE the LLM adjudication section.
# It deterministically merges predicate-meeting score-0 pairs (jaccard >= 0.5,
# no analysis file, no digest reference, no distinct CVE sets; capped at 10,
# idempotent — see merge.sweep_score0_merges), so the duplicate suspects below
# show the post-sweep residual. Runs only here, never in the hourly pipeline.
import merge as merge_mod  # noqa: E402

# One load of the audit-dismissed pair list (engine/sweep_exclusions.json),
# shared by the score-0 sweep and the duplicate-suspects probe below so both
# honor the same settled dismissals (2026-10-21 audit Rec 1 / owner decision
# 3ac7a07af73b).
_sweep_exclusions = merge_mod.load_sweep_exclusions()

_score0_log = []
try:
    merge_mod.sweep_score0_merges(_all_stories, log=_score0_log,
                                  exclusions=_sweep_exclusions)
    check("score0_sweep", True,
          "; ".join(_score0_log)
          if _score0_log else "no score-0 pair met the sweep predicate")
except Exception as e:
    check("score0_sweep", False, f"sweep error: {e}")

# Entity-duplicate probe cap for the AUDIT run (2026-10-25 audit Issue 8 /
# Rec 8, owner card 430f34b79179): at the probe's default 10 pairs, genuine
# duplicates queued up behind each other on the 11k-story store. Raising it
# costs no scan time — the O(pool^2) probe runs to completion either way
# (merge.AUDIT_ENTITY_DUP_CAP documents the measurement: 21-22s for 11,043
# stories / 461 qualifying pairs on 2026-11-20, identical at 10 and uncapped) —
# so the audit runs the wider cap and `entity_dup_probe` publishes the true
# qualifying count, letting the duplicate section report "top N of M" instead
# of a list that was silently cut at 10.
_entity_dup_stats: dict = {}

_dup_suspects = jc.duplicate_suspects(_all_stories, NOW,
                                          exclusions=_sweep_exclusions)
# 2026-12-12 audit Issue 2 / Rec 3, owner decision 7f51b4f40b1e: the entity
# probe stays the FULL advisory table, but pairs whose events independently
# corroborate one incident are ALSO appended to the title-probe adjudication
# payload, in the same schema. No blanket jaccard floor — the Woolworths,
# Chaos and PhantomPulse pairs all sit below 0.25 — and no change to the
# title probe, the merge licence or the entity probe's stats.
_entity_dup_suspects = merge_mod.entity_dup_suspects(
    _all_stories, NOW,
    exclude={frozenset((x["a"], x["b"])) for x in _dup_suspects},
    # audit-dismissed pairs (sweep_exclusions.json) are settled: the title
    # probe already honors them, and without passing them here the entity
    # probe re-reported pairs dismissed on 10-21/10-25/10-26/10-31 every
    # following day (2026-11-01 audit Issue 3).
    exclusions=_sweep_exclusions,
    max_out=merge_mod.AUDIT_ENTITY_DUP_CAP, stats=_entity_dup_stats)
EXTRA = {
    "duplicate_suspects": _dup_suspects + [
        p for p in _entity_dup_suspects
        if p.get("confidence") == "high_confidence"],
    # 2026-10-20 owner decision eda9f1100d5d (audit Issue 3 / Rec 2):
    # report-only ENTITY-based duplicate probe. Never merges; pairs the title
    # probe already surfaced are skipped so each pair is adjudicated once.
    "entity_dup_suspects": _entity_dup_suspects,
    # how many pairs the store actually holds vs how many the section got
    # (qualifying/returned/capped/store_pool) — see merge.AUDIT_ENTITY_DUP_CAP
    "entity_dup_probe": _entity_dup_stats,
    # what the pre-adjudication sweep merged this run (see score0_sweep check)
    "score0_sweep": {"merged": _score0_log, "count": len(_score0_log)},
    # 2026-10-19 owner decision 1ba8f94ae822 (audit Issue 2 / Rec 4):
    # report-only stale-story lifecycle signal — live stories demoted on
    # consecutive digests whose newest event adds no new CVE/actor/victim
    # count/IOC. Informational for the desk; nothing auto-merges/rewrites.
    "stale_demoted": jc.stale_demoted_stories(DATA, _all_stories, NOW),
    # 2026-10-19 owner decision 44e6933152d1 (audit Issue 4 / Rec 3):
    # report-only aggregator-series and same-disclosure probes. Informational
    # for the desk; never merged, never a check failure.
    "aggregator_series": jc.aggregator_series_suspects(_all_stories),
    "same_disclosure": jc.same_disclosure_suspects(DATA, _all_stories, NOW),
    "digest_overrides": jc.digest_overrides(DATA),
    "samples": jc.sampling_targets(DATA),
    "trends": jc.store_trends(DATA, _all_stories, NOW),
    "ghost_stories": _ghosts,
    "ingest_noise": _noise_info,
}

print(json.dumps({"date": TODAY, "checks": checks, **EXTRA}, indent=1))
