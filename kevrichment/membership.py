"""CISA KEV + ENISA EU KEV list membership.

ENISA's EUVD API publishes a consolidated KEV JSON dump at
``https://euvdservices.enisa.europa.eu/api/kev/dump`` (no auth, updated daily
at 07:00 UTC). Each row is::

    {"cveId": "CVE-...", "euvdId": "EUVD-YYYY-N", "dateAdded": "YYYY-MM-DD",
     "sources": ["cisa_kev", "eukev_kev"], ...}

``dateAdded`` is the EARLIEST date the CVE entered any KEV list, so it is the
EU date only for EU-only entries (or when it predates CISA's own dateAdded).
CISA's own catalogue remains authoritative for CISA metadata.

Record contract (additive to schema 1.0):

- ``kev_lists``: canonical list keys, ordered ``["cisa", "eu"]``; empty for
  non-KEV vulnrichment-scan records.
- ``cisa_kev_date_added``: CISA's dateAdded when on CISA KEV, else ``""``.
- ``eu_kev_date_added``: known EU add date (EU-only -> dump dateAdded; both
  lists -> dump dateAdded only when it provably predates CISA's), else ``""``.
- ``eu_kev_id``: EUVD page id (``EUVD-YYYY-N``) when on EU KEV, else ``""``.

``kev_date_added`` remains the primary date for sorting/display: CISA's date
when on CISA (backwards compatible), EUVD's date for EU-only entries.
BOD 26-04 timelines are keyed on CISA KEV membership only (``"cisa" in
kev_lists``); EU KEV membership does not itself trigger a CISA BOD deadline.
"""
import glob
import json
import os

from schema import (
    KEV_LIST_ORDER,
    LIST_CISA,
    LIST_EU,
    compute_bod_timeline,
    kev_lists_of,
)

DEFAULT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "cves")


def _eu_members(euvd_data):
    """cveId -> EUVD dump row for rows whose sources include eukev_kev."""
    out = {}
    if not isinstance(euvd_data, list):
        return out
    for row in euvd_data:
        if not isinstance(row, dict):
            continue
        cve = row.get("cveId")
        srcs = row.get("sources") or []
        if isinstance(cve, str) and cve and "eukev_kev" in srcs:
            out[cve] = row
    return out


def build_union_entries(cisa_data, euvd_data=None):
    """CISA catalogue entries annotated with EU KEV membership + EU-only entries.

    Returns a list shaped like CISA catalog vulnerabilities (each with
    ``cveID``/``dateAdded``/...) plus the membership metadata described in
    the module docstring. CISA entries keep the catalogue's raw order so
    same-day ``kev_seq`` ordering is unchanged; EU-only entries are appended
    and ordered newest-first by EUVD dateAdded.
    """
    cisa_list = []
    if isinstance(cisa_data, dict):
        cisa_list = cisa_data.get("vulnerabilities") or []
    eu_by_cve = _eu_members(euvd_data) if euvd_data is not None else {}

    entries = []
    seen = set()
    for raw in cisa_list:
        if not isinstance(raw, dict):
            continue
        cve = raw.get("cveID")
        if not isinstance(cve, str) or not cve or cve in seen:
            continue
        seen.add(cve)
        entry = dict(raw)
        cisa_date = raw.get("dateAdded", "") or ""
        eu = eu_by_cve.get(cve)
        lists = [LIST_CISA]
        eu_date = ""
        eu_id = ""
        if eu:
            lists.append(LIST_EU)
            eu_id = eu.get("euvdId", "") or ""
            earliest = eu.get("dateAdded", "") or ""
            # The dump's dateAdded is the earliest across sources; only when
            # it predates CISA's date does it prove the EU listing date.
            if earliest and cisa_date and earliest < cisa_date:
                eu_date = earliest
        entry["kev_lists"] = lists
        entry["cisa_kev_date_added"] = cisa_date
        entry["eu_kev_date_added"] = eu_date
        entry["eu_kev_id"] = eu_id
        entries.append(entry)

    eu_only = [(cve, row) for cve, row in eu_by_cve.items() if cve not in seen]
    eu_only.sort(key=lambda kv: (kv[1].get("dateAdded", "") or "", kv[0]), reverse=True)
    for cve, eu in eu_only:
        entries.append({
            "cveID": cve,
            "dateAdded": eu.get("dateAdded", "") or "",
            "vendorProject": eu.get("vendorProject", "") or "",
            "product": eu.get("product", "") or "",
            "vulnerabilityName": eu.get("vulnerabilityName", "") or "",
            "shortDescription": "",
            "requiredAction": "",
            "dueDate": "",
            "kev_lists": [LIST_EU],
            "cisa_kev_date_added": "",
            "eu_kev_date_added": eu.get("dateAdded", "") or "",
            "eu_kev_id": eu.get("euvdId", "") or "",
        })
    return entries


def sync_membership(records_dir=None, entries=None, eu_ok=True):
    """Update existing records' list-membership fields from the current union.

    Only records present in the current catalogue are touched (dropped/historic
    records are left alone), and only when a membership field actually changes.
    ``eu_ok=False`` means the EUVD fetch failed: CISA membership is still
    updated, but existing EU membership fields are preserved rather than
    erased by an incomplete catalogue.

    Returns ``{cve_id: updated_record}`` (empty when nothing changed).
    """
    records_dir = records_dir or DEFAULT_DIR
    if isinstance(entries, dict):
        by_id = entries
    else:
        by_id = {e.get("cveID"): e for e in (entries or [])
                 if isinstance(e, dict) and e.get("cveID")}
    updated = {}

    for path in sorted(glob.glob(os.path.join(records_dir, "CVE-*.json"))):
        cve = os.path.basename(path)[:-len(".json")]
        entry = by_id.get(cve)
        if not entry:
            continue
        try:
            with open(path) as f:
                rec = json.load(f)
        except (OSError, ValueError):
            continue
        if not isinstance(rec, dict) or rec.get("cve_id") != cve:
            continue

        old_lists = kev_lists_of(rec)
        entry_lists = kev_lists_of(entry)
        if eu_ok:
            new_lists = list(entry_lists)
        else:
            merged = set(old_lists) | set(entry_lists)
            new_lists = [x for x in KEV_LIST_ORDER if x in merged]

        new_cisa = LIST_CISA in new_lists
        new_eu = LIST_EU in new_lists
        if eu_ok:
            cisa_date = entry.get("cisa_kev_date_added", "") or ""
            eu_date = entry.get("eu_kev_date_added", "") or ""
            eu_id = entry.get("eu_kev_id", "") or ""
        else:
            cisa_date = (entry.get("cisa_kev_date_added", "") or ""
                         if LIST_CISA in entry_lists
                         else rec.get("cisa_kev_date_added", "") or "")
            eu_date = rec.get("eu_kev_date_added", "") or ""
            eu_id = rec.get("eu_kev_id", "") or ""
        if not new_cisa:
            cisa_date = ""
        if not new_eu:
            eu_date = ""
            eu_id = ""

        fields = {
            "kev_lists": new_lists,
            "cisa_kev_date_added": cisa_date,
            "eu_kev_date_added": eu_date,
            "eu_kev_id": eu_id,
        }
        changed = any(rec.get(k) != v for k, v in fields.items())
        if not rec.get("kev_date_added") and entry.get("dateAdded"):
            fields["kev_date_added"] = entry.get("dateAdded")
            changed = True
        if not changed:
            continue

        old_cisa = LIST_CISA in old_lists
        rec.update(fields)
        if new_cisa != old_cisa:
            vuln = rec.get("vulnrichment") or {}
            rec["bod_26_04"] = compute_bod_timeline(
                vuln.get("automatable", "unknown"),
                vuln.get("technical_impact", "unknown"),
                new_cisa,
            )
        tmp = path + ".membership-tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(rec, f, indent=2)
            os.replace(tmp, path)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            continue
        updated[cve] = rec
    return updated
