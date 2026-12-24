"""
Output schema builder and validator for kevrichment.
Defines the two-level data schema (index + per-CVE records).
"""

SCHEMA_VERSION = "1.0"

REQUIRED_CVE_FIELDS = [
    "schema_version",
    "cve_id",
    "last_researched",
    "kev_date_added",
    "kev_vendor_project",
    "kev_product",
]

# KEV list keys. Canonical order is CISA then EU. Raw EUVD source names
# (cisa_kev / eukev_kev) are accepted as aliases so ingestion can pass either.
LIST_CISA = "cisa"
LIST_EU = "eu"
KEV_LIST_ORDER = (LIST_CISA, LIST_EU)
_LIST_ALIASES = {
    "cisa": LIST_CISA, "cisa_kev": LIST_CISA,
    "eu": LIST_EU, "eu_kev": LIST_EU, "eukev_kev": LIST_EU,
}


def kev_lists_of(obj):
    """Canonical KEV list keys for a record, index entry or catalog entry.

    Legacy records (and synthetic test entries) predate ``kev_lists``: a
    truthy ``kev_date_added`` / ``dateAdded`` means CISA KEV. New records
    always carry an explicit list (possibly empty for non-KEV scan records).
    """
    if not isinstance(obj, dict):
        return []
    raw = obj.get("kev_lists")
    if isinstance(raw, (list, tuple)):
        keys = {_LIST_ALIASES.get(str(x).strip().lower())
                for x in raw if isinstance(x, str)}
        return [x for x in KEV_LIST_ORDER if x in keys]
    if obj.get("kev_date_added") or obj.get("dateAdded"):
        return [LIST_CISA]
    return []


def is_on_cisa_kev(obj):
    """True only for CISA KEV membership (the BOD 26-04 trigger)."""
    return LIST_CISA in kev_lists_of(obj)


def build_cve_record(cve_id, kev_entry, nvd_data, vulnrichment_data, research_data, research_meta,
                     in_kev=True, kev_seq=None, kev_catalog_count=None):
    """Build a complete per-CVE record from all data sources.

    kev_seq / kev_catalog_count are the ingest-time CISA catalog fingerprint:
    the entry's 0-based position in the raw catalog JSON (newest prepended,
    so 0 = newest) and the catalog's total count at that moment. CISA's
    dateAdded is date-only, so this fingerprint is the only faithful record
    of WITHIN-DAY insertion order — see sort_index_entries."""
    nvd_desc = ""
    cwe = []
    cvss_v3_base = None
    cvss_v3_vector = ""
    cpe_affected = []

    nvd_published = ""

    if nvd_data:
        vulns = nvd_data.get("vulnerabilities", [])
        if vulns:
            cve_item = vulns[0].get("cve", {})

            # Published date
            nvd_published = cve_item.get("published", "")

            # Description
            for d in cve_item.get("descriptions", []):
                if d.get("lang") == "en":
                    nvd_desc = d.get("value", "")
                    break

            # CWE
            for w in cve_item.get("weaknesses", []):
                for desc in w.get("description", []):
                    val = desc.get("value", "")
                    if val.startswith("CWE-"):
                        cwe.append(val)

            # CVSS (prefer v3.1 over v3.0)
            metrics = cve_item.get("metrics", {})
            cvss_v3 = (metrics.get("cvssMetricV31") or metrics.get("cvssMetricV30") or [{}])[0]
            if cvss_v3:
                cd = cvss_v3.get("cvssData", {})
                cvss_v3_base = cd.get("baseScore")
                cvss_v3_vector = cd.get("vectorString", "")

            # CPE
            for cfg in cve_item.get("configurations", []):
                for node in cfg.get("nodes", []):
                    for cpe in node.get("cpeMatch", []):
                        if cpe.get("vulnerable", False):
                            cpe_affected.append(cpe.get("criteria", ""))

    kev_lists = kev_lists_of(kev_entry)
    cisa_date = kev_entry.get("cisa_kev_date_added")
    if cisa_date is None:
        cisa_date = kev_entry.get("dateAdded", "") if LIST_CISA in kev_lists else ""
    eu_date = kev_entry.get("eu_kev_date_added", "") or ""
    eu_id = kev_entry.get("eu_kev_id", "") or ""
    # BOD 26-04 is CISA's directive: only CISA KEV membership puts a CVE on
    # its remediation clocks. EU KEV membership is annotated but does not
    # convert the timeline into the KEV rows; fall back to the caller's
    # `in_kev` for legacy/non-KEV callers without a kev_lists field.
    bod_in_kev = (LIST_CISA in kev_lists) if kev_lists else in_kev

    record = {
        "schema_version": SCHEMA_VERSION,
        "cve_id": cve_id,
        "last_researched": research_meta.get("timestamp", ""),
        "cve_published": nvd_published,
        "kev_date_added": kev_entry.get("dateAdded", ""),
        "kev_lists": kev_lists,
        "cisa_kev_date_added": cisa_date,
        "eu_kev_date_added": eu_date,
        "eu_kev_id": eu_id,
        "kev_seq": kev_seq,
        "kev_catalog_count": kev_catalog_count,
        "kev_vendor_project": kev_entry.get("vendorProject", ""),
        "kev_product": kev_entry.get("product", ""),
        "kev_short_description": kev_entry.get("shortDescription", ""),
        "kev_required_action": kev_entry.get("requiredAction", ""),
        "kev_due_date": kev_entry.get("dueDate", ""),
        "kev_vulnerability_name": kev_entry.get("vulnerabilityName", ""),
        "nvd_description": nvd_desc,
        "cwe": cwe,
        "cvss_v3_base_score": cvss_v3_base,
        "cvss_v3_vector": cvss_v3_vector,
        "cpe_affected": cpe_affected,
        "vulnrichment": {
            "automatable": vulnrichment_data.get("automatable", "unknown"),
            "technical_impact": vulnrichment_data.get("technical_impact", "unknown"),
            "exploitation_status": vulnrichment_data.get("exploitation", "unknown"),
        },
        "bod_26_04": compute_bod_timeline(
            automatable=vulnrichment_data.get("automatable", "unknown"),
            technical_impact=vulnrichment_data.get("technical_impact", "unknown"),
            in_kev=bod_in_kev,
        ),
        "kevrichment_research": research_data,
        "research_meta": research_meta,
    }
    return record


def build_index_entry(cve_record):
    """Build a lightweight index entry from a full CVE record."""
    research = cve_record.get("kevrichment_research", {})
    bod = cve_record.get("bod_26_04", {})
    lists = kev_lists_of(cve_record)
    cisa_date = cve_record.get("cisa_kev_date_added")
    if cisa_date is None:
        cisa_date = cve_record["kev_date_added"] if LIST_CISA in lists else ""
    return {
        "cve_id": cve_record["cve_id"],
        "kev_date_added": cve_record["kev_date_added"],
        "kev_lists": lists,
        "cisa_kev_date_added": cisa_date,
        "eu_kev_date_added": cve_record.get("eu_kev_date_added", "") or "",
        "eu_kev_id": cve_record.get("eu_kev_id", "") or "",
        "kev_seq": cve_record.get("kev_seq"),
        "kev_catalog_count": cve_record.get("kev_catalog_count"),
        "cve_published": cve_record.get("cve_published", ""),
        "cvss_v3_base_score": cve_record.get("cvss_v3_base_score"),
        "vendor_project": cve_record["kev_vendor_project"],
        "product": cve_record["kev_product"],
        "automatable": cve_record.get("vulnrichment", {}).get("automatable", "unknown"),
        "technical_impact": cve_record.get("vulnrichment", {}).get("technical_impact", "unknown"),
        "exploitation_status": cve_record.get("vulnrichment", {}).get("exploitation_status", "unknown"),
        "three_day_qualifying": bod.get("three_day_qualifying", False),
        "requires_forensic_analysis_if_public": bod.get("requires_forensic_analysis_if_public", False),
        "requires_forensic_analysis_if_not_public": bod.get("requires_forensic_analysis_if_not_public", False),
        "timeline_if_publicly_exposed": bod.get("timeline_if_publicly_exposed", "unknown"),
        "timeline_if_not_publicly_exposed": bod.get("timeline_if_not_publicly_exposed", "unknown"),
        "public_poc_exists": research.get("public_poc_exists", "unknown"),
        "last_researched": cve_record["last_researched"],
        "file": f"data/cves/{cve_record['cve_id']}.json",
    }


# Sort sentinel: entries without a catalog fingerprint (pre-kev_seq corpus,
# records dropped from the catalog) sort after fingerprinted ones within
# their day, keeping prior relative order (stable multi-pass).
_SEQ_MISSING = float("inf")


def sort_index_entries(entries):
    """Order index entries newest-first the way CISA actually added them.

    kev_date_added is date-only, so same-day additions tie on it and a plain
    date sort left them in corpus-glob (alphabetical) order — which happens
    to equal insertion order and published the day's FIRST addition on top
    of the feed, burying later ones where pubDate-based RSS readers never
    see them (2026-09-16: CVE-2026-87886, the day's LAST KEV addition,
    rendered at the bottom of the day's trio).

    Tie-break with the ingest-time fingerprint recorded on each record:

    - kev_date_added descending (the canonical KEV day grouping);
    - kev_catalog_count descending (the count only grows; a higher count
      means a later snapshot, so a later addition);
    - kev_seq descending (CISA's catalog is newest-day-first, and within a
      day's block entries sit in insertion order — oldest first, verified
      live 2026-09-16: the trio stamped seq 0/1/2 in their true addition
      order, and the day's final revision entry holds the day's highest
      seq). So within one snapshot, higher seq = added later that day.

    Stable multi-pass in reverse priority order; in-place, returns entries.
    Entries without a fingerprint (pre-kev_seq corpus, dropped-from-KEV
    records) keep prior relative order and sort after stamped ones within
    their day.
    """
    entries.sort(key=lambda e: -e["kev_seq"]
                 if isinstance(e.get("kev_seq"), int) else _SEQ_MISSING)
    entries.sort(key=lambda e: e.get("kev_catalog_count") or 0, reverse=True)
    entries.sort(key=lambda e: e.get("kev_date_added") or "", reverse=True)
    return entries


def index_content_equal(prev, new_index):
    """True when a rebuilt index carries no content change vs `prev`.

    2026-10-04 (audit issue #4, day-4 drift): the daily SSVC refresh calls
    rebuild_index() even when changed=0, and the rebuild always rewrote
    index.json with a fresh last_updated — semantically identical content
    (1738 entries) that permanently dirtied the worktree because the hourly
    publisher only stages index.json when records actually changed. Writers
    skip the write when this returns True, so last_updated means "last
    content change" and a no-change refresh leaves the tree clean.
    last_updated itself is excluded: it is a write stamp, not content.
    Dict == ignores key order, so writer-side key-order churn can never
    read as a change either. Entries compare as a cve_id-keyed map, not a
    list: ssvc_refresh and burndown sort ties differently, and an
    order-only difference must not ping-pong the file between writers."""
    if not isinstance(prev, dict):
        return False
    if (prev.get("kev_source_date") != new_index.get("kev_source_date")
            or prev.get("total_cves_processed") != new_index.get("total_cves_processed")):
        return False
    old_entries = prev.get("cves")
    new_entries = new_index.get("cves")
    if not isinstance(old_entries, list) or not isinstance(new_entries, list):
        return False
    try:
        old_by_id = {e["cve_id"]: e for e in old_entries}
        new_by_id = {e["cve_id"]: e for e in new_entries}
    except (TypeError, KeyError):
        return False
    return old_by_id == new_by_id


def build_run_log(run_id, stats):
    """Build a per-run stats record."""
    processed = max(stats.get("cves_processed", 0), 1)
    return {
        "run_id": run_id,
        "cves_processed": stats.get("cves_processed", 0),
        "cves_skipped": stats.get("cves_skipped", 0),
        "skip_reason": stats.get("skip_reason", ""),
        "total_wall_time_seconds": stats.get("total_wall_time", 0),
        "total_tokens_used": stats.get("total_tokens", None),
        "avg_time_per_cve_seconds": round(stats.get("total_wall_time", 0) / processed, 1),
        "avg_tokens_per_cve": round(stats.get("total_tokens", 0) / processed)
            if stats.get("total_tokens") else None,
        "errors": stats.get("errors", []),
    }


def validate_cve_record(record):
    """Validate that a CVE record has all required fields."""
    missing = [f for f in REQUIRED_CVE_FIELDS if f not in record]
    if missing:
        raise ValueError(f"Missing required fields in {record.get('cve_id', '?')}: {missing}")
    if record.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"Unknown schema version: {record.get('schema_version')}")
    return True


# ---------------------------------------------------------------------------
# BOD 26-04 Remediation Timeline
# ---------------------------------------------------------------------------

def compute_bod_timeline(automatable, technical_impact, in_kev):
    """Compute BOD 26-04 remediation timelines based on SSVC + KEV status.

    Implements BOD 26-04 Table 1 (June 10, 2026) exactly — 16 rows keyed on
    (publicly exposed?, in KEV?, automatable?, technical impact?).  Unknown
    SSVC values are treated as ``"no"``, landing in the slowest bucket for
    that KEV/non-KEV combination (conservative).

    Returns a dict with:

    ==========================================  =============================
    Field                                       Description
    ==========================================  =============================
    ``timeline_if_publicly_exposed``            ``3_days_forensic_triage`` |
                                                ``3_days`` | ``14_days`` |
                                                ``60_days`` |
                                                ``defer_to_next_upgrade``
    ``timeline_if_not_publicly_exposed``        Same values for internal-
                                                only assets
    ``three_day_qualifying``                    ``true`` when the public
                                                timeline is a 3-day bucket
                                                (``3_days`` or
                                                ``3_days_forensic_triage``)
    ``requires_forensic_analysis_if_public``    ``true`` when the public
                                                timeline is
                                                ``3_days_forensic_triage``
                                                (total-control rows only)
    ``requires_forensic_analysis_if_not_public`` Same for non-public assets
    ==========================================  =============================

    Reference: BOD 26-04 Table 1 (June 10, 2026).
    """
    auto = str(automatable).lower() == "yes"
    total = str(technical_impact).lower() == "total"

    if in_kev:
        # Rows 1-4 (public) / 9-12 (non-public).
        if total:
            # Rows 1/3/9: KEV + total control -> 3 days + forensic triage
            # (row 9 = non-public, same 3-day bucket per table).
            pub = "3_days_forensic_triage"
            non_pub = "3_days_forensic_triage" if auto else "14_days"
        elif auto:
            # Rows 2/10: KEV + automatable + partial -> 3 days public, 14 internal.
            pub = "3_days"
            non_pub = "14_days"
        else:
            # Rows 4/12: KEV + not automatable + partial -> 14 days both.
            pub = "14_days"
            non_pub = "14_days"
    else:
        # Rows 5-8 (public) / 13-16 (non-public).
        if auto and total:
            # Rows 5/13: 3 days public (no forensic), 60 days internal.
            pub = "3_days"
            non_pub = "60_days"
        elif auto:
            # Rows 6/14: 14 days public, 60 days internal.
            pub = "14_days"
            non_pub = "60_days"
        elif total:
            # Rows 7/15: 14 days public, fix on system upgrade internal.
            pub = "14_days"
            non_pub = "defer_to_next_upgrade"
        else:
            # Rows 8/16: 60 days public, fix on system upgrade internal.
            pub = "60_days"
            non_pub = "defer_to_next_upgrade"

    return {
        "timeline_if_publicly_exposed": pub,
        "timeline_if_not_publicly_exposed": non_pub,
        "three_day_qualifying": pub in ("3_days", "3_days_forensic_triage"),
        "requires_forensic_analysis_if_public": pub == "3_days_forensic_triage",
        "requires_forensic_analysis_if_not_public": non_pub == "3_days_forensic_triage",
    }
