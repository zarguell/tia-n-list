"""CISA KEV + ENISA EU KEV membership contract (offline)."""
import json

import pytest

import main
from membership import build_union_entries, sync_membership
from schema import (
    build_cve_record,
    build_index_entry,
    compute_bod_timeline,
    is_on_cisa_kev,
    kev_lists_of,
)


def _cisa_entry(cve, date):
    return {
        "cveID": cve, "dateAdded": date, "vendorProject": "Vendor",
        "product": "Product", "vulnerabilityName": "Name " + cve,
        "shortDescription": "CISA desc", "requiredAction": "Patch",
        "dueDate": "2026-12-25",
    }


def _euvd_row(cve, euvd_id, date, sources):
    return {"cveId": cve, "euvdId": euvd_id, "dateAdded": date,
            "sources": sources}


def test_union_annotates_cisa_and_appends_eu_only():
    cisa = {"count": 2, "catalogVersion": "2026.12.20",
            "vulnerabilities": [_cisa_entry("CVE-2026-0001", "2026-12-16"),
                                _cisa_entry("CVE-2026-0002", "2026-12-20")]}
    euvd = [
        # both lists, same date -> EU date not provable, stays empty
        _euvd_row("CVE-2026-0001", "EUVD-2026-100", "2026-12-16",
                  ["cisa_kev", "eukev_kev"]),
        # both lists, EUVD earliest predates CISA -> proven EU date
        _euvd_row("CVE-2026-0002", "EUVD-2026-101", "2026-12-10",
                  ["cisa_kev", "eukev_kev"]),
        # EU-only (the Feb 2026 example shape)
        _euvd_row("CVE-2026-107101", "EUVD-2026-155652", "2026-12-16",
                  ["eukev_kev"]),
        # CISA-only in EUVD: ignored (CISA catalogue is authoritative)
        _euvd_row("CVE-2026-9999", "EUVD-2026-999", "2026-12-01",
                  ["cisa_kev"]),
    ]
    entries = build_union_entries(cisa, euvd)
    by_id = {e["cveID"]: e for e in entries}
    assert [e["cveID"] for e in entries[:2]] == ["CVE-2026-0001", "CVE-2026-0002"]
    a = by_id["CVE-2026-0001"]
    assert a["kev_lists"] == ["cisa", "eu"]
    assert a["cisa_kev_date_added"] == "2026-12-16"
    assert a["eu_kev_date_added"] == ""
    assert a["eu_kev_id"] == "EUVD-2026-100"
    b = by_id["CVE-2026-0002"]
    assert b["eu_kev_date_added"] == "2026-12-10"
    eu = by_id["CVE-2026-107101"]
    assert eu["kev_lists"] == ["eu"]
    assert eu["dateAdded"] == "2026-12-16"
    assert eu["vendorProject"] == "" and eu["product"] == ""
    assert eu["eu_kev_id"] == "EUVD-2026-155652"
    assert eu["eu_kev_date_added"] == "2026-12-16"
    assert eu["shortDescription"] == ""
    assert "CVE-2026-9999" not in by_id


def test_union_without_eu_dump_is_cisa_only():
    cisa = {"vulnerabilities": [_cisa_entry("CVE-2026-0001", "2026-12-16")]}
    entries = build_union_entries(cisa, None)
    assert len(entries) == 1 and entries[0]["kev_lists"] == ["cisa"]


def test_schema_eu_only_is_not_a_cisa_bod_trigger():
    entry = {"cveID": "CVE-2026-107101", "dateAdded": "2026-12-16",
             "vendorProject": "Trellix", "product": "HX Console",
             "vulnerabilityName": "HX auth bypass", "shortDescription": "desc",
             "requiredAction": "", "dueDate": "",
             "kev_lists": ["eu"], "cisa_kev_date_added": "",
             "eu_kev_date_added": "2026-12-16", "eu_kev_id": "EUVD-2026-155652"}
    ssvc = {"automatable": "yes", "technical_impact": "total",
            "exploitation": "active"}
    rec = build_cve_record("CVE-2026-107101", entry, None, ssvc, {}, {"timestamp": "t"})
    assert rec["kev_lists"] == ["eu"]
    assert rec["eu_kev_id"] == "EUVD-2026-155652"
    assert rec["eu_kev_date_added"] == "2026-12-16"
    assert rec["cisa_kev_date_added"] == ""
    assert is_on_cisa_kev(rec) is False
    # CISA BOD rows for NOT-on-CISA-KEV (not the KEV 3-day-forensic row)
    assert rec["bod_26_04"] == compute_bod_timeline("yes", "total", False)
    assert rec["bod_26_04"]["timeline_if_publicly_exposed"] == "3_days"
    assert rec["bod_26_04"]["requires_forensic_analysis_if_public"] is False
    ix = build_index_entry(rec)
    assert ix["kev_lists"] == ["eu"]
    assert ix["eu_kev_id"] == "EUVD-2026-155652"

    cisa_entry = dict(entry, kev_lists=["cisa", "eu"],
                      cisa_kev_date_added="2026-12-16")
    crec = build_cve_record("CVE-2026-107101", cisa_entry, None, ssvc, {}, {"timestamp": "t"})
    assert is_on_cisa_kev(crec) is True
    assert crec["bod_26_04"]["timeline_if_publicly_exposed"] == "3_days_forensic_triage"


def test_legacy_record_falls_back_to_cisa_and_non_kev_to_empty():
    assert kev_lists_of({"kev_date_added": "2026-01-01"}) == ["cisa"]
    assert kev_lists_of({"kev_date_added": ""}) == []
    assert kev_lists_of({"kev_lists": ["eukev_kev"], "kev_date_added": "x"}) == ["eu"]
    assert kev_lists_of({"kev_lists": ["cisa_kev", "eukev_kev"]}) == ["cisa", "eu"]


def test_sync_membership_adds_lists_to_existing_records(tmp_path):
    d = tmp_path / "cves"
    d.mkdir()
    legacy = {"cve_id": "CVE-2026-0001", "kev_date_added": "2026-12-16",
              "kev_vendor_project": "V", "kev_product": "P",
              "vulnrichment": {"automatable": "yes", "technical_impact": "total",
                               "exploitation_status": "active"}}
    target = {"cve_id": "CVE-2026-0002", "kev_date_added": "2026-12-20",
              "kev_lists": ["cisa"], "cisa_kev_date_added": "2026-12-20",
              "kev_vendor_project": "V", "kev_product": "P",
              "vulnrichment": {"automatable": "yes", "technical_impact": "total",
                               "exploitation_status": "active"}}
    other = {"cve_id": "CVE-2026-9999", "kev_date_added": "2020-01-01"}
    for rec in (legacy, target, other):
        (d / f"{rec['cve_id']}.json").write_text(json.dumps(rec))
    entries = {
        "CVE-2026-0001": {"cveID": "CVE-2026-0001", "dateAdded": "2026-12-16",
                          "kev_lists": ["cisa"],
                          "cisa_kev_date_added": "2026-12-16",
                          "eu_kev_date_added": "", "eu_kev_id": ""},
        "CVE-2026-0002": {"cveID": "CVE-2026-0002", "dateAdded": "2026-12-20",
                          "kev_lists": ["cisa", "eu"],
                          "cisa_kev_date_added": "2026-12-20",
                          "eu_kev_date_added": "2026-12-18",
                          "eu_kev_id": "EUVD-2026-77"},
    }
    updated = sync_membership(str(d), entries, eu_ok=True)
    assert set(updated) == {"CVE-2026-0001", "CVE-2026-0002"}
    a = json.loads((d / "CVE-2026-0001.json").read_text())
    assert a["kev_lists"] == ["cisa"] and a["cisa_kev_date_added"] == "2026-12-16"
    b = json.loads((d / "CVE-2026-0002.json").read_text())
    assert b["kev_lists"] == ["cisa", "eu"] and b["eu_kev_id"] == "EUVD-2026-77"
    assert b["eu_kev_date_added"] == "2026-12-18"
    assert json.loads((d / "CVE-2026-9999.json").read_text()) == other
    # idempotent: a second pass rewrites nothing
    assert sync_membership(str(d), entries, eu_ok=True) == {}


def test_sync_membership_preserves_eu_on_failed_eu_fetch(tmp_path):
    d = tmp_path / "cves"
    d.mkdir()
    rec = {"cve_id": "CVE-2026-0002", "kev_date_added": "2026-12-20",
           "kev_lists": ["cisa", "eu"],
           "cisa_kev_date_added": "2026-12-20",
           "eu_kev_date_added": "2026-12-18", "eu_kev_id": "EUVD-2026-77",
           "vulnrichment": {"automatable": "yes", "technical_impact": "total",
                            "exploitation_status": "active"}}
    (d / "CVE-2026-0002.json").write_text(json.dumps(rec))
    entries = {"CVE-2026-0002": {"cveID": "CVE-2026-0002",
                                 "dateAdded": "2026-12-20",
                                 "kev_lists": ["cisa"],
                                 "cisa_kev_date_added": "2026-12-20",
                                 "eu_kev_date_added": "", "eu_kev_id": ""}}
    updated = sync_membership(str(d), entries, eu_ok=False)
    assert updated == {}
    got = json.loads((d / "CVE-2026-0002.json").read_text())
    assert got["kev_lists"] == ["cisa", "eu"]
    assert got["eu_kev_id"] == "EUVD-2026-77"


def test_sync_membership_recomputes_bod_when_cisa_membership_changes(tmp_path):
    d = tmp_path / "cves"
    d.mkdir()
    rec = {"cve_id": "CVE-2026-0003", "kev_date_added": "2026-12-16",
           "kev_lists": ["eu"], "eu_kev_date_added": "2026-12-16",
           "eu_kev_id": "EUVD-2026-155652",
           "vulnrichment": {"automatable": "yes", "technical_impact": "total",
                            "exploitation_status": "active"},
           "bod_26_04": compute_bod_timeline("yes", "total", False)}
    (d / "CVE-2026-0003.json").write_text(json.dumps(rec))
    entries = {"CVE-2026-0003": {"cveID": "CVE-2026-0003",
                                 "dateAdded": "2026-12-20",
                                 "kev_lists": ["cisa", "eu"],
                                 "cisa_kev_date_added": "2026-12-20",
                                 "eu_kev_date_added": "2026-12-16",
                                 "eu_kev_id": "EUVD-2026-155652"}}
    updated = sync_membership(str(d), entries, eu_ok=True)
    assert "CVE-2026-0003" in updated
    got = json.loads((d / "CVE-2026-0003.json").read_text())
    assert got["kev_lists"] == ["cisa", "eu"]
    assert got["bod_26_04"] == compute_bod_timeline("yes", "total", True)


class _FakeResearch:
    def research(self, cve_id, vendor, product, desc, nvd_data=None, vulnrichment_data=None):
        return {"vulnerable_component": "Widget", "public_poc_exists": "no",
                "public_poc_urls": [], "vendor_advisory_url": "",
                "preconditions_for_exploit": "", "hunting_hypothesis": "",
                "kevrichment_summary": "summary", "operational_notes": None,
                "operational_notes_urls": [],
                "vulnerable_component_enabled_by_default": "unknown",
                "exploit_complexity_notes": "", "delivery_mechanism": None}


def test_run_pipeline_processes_eu_only_and_respects_new_cap(tmp_path, monkeypatch):
    cves = tmp_path / "cves"
    runs = tmp_path / "runs"
    cves.mkdir(); runs.mkdir()
    index = tmp_path / "index.json"
    latest = tmp_path / "latest.json"
    monkeypatch.setattr(main, "CVES_DIR", cves)
    monkeypatch.setattr(main, "DATA_DIR", tmp_path)
    monkeypatch.setattr(main, "RUNS_DIR", runs)
    monkeypatch.setattr(main, "INDEX_PATH", index)
    monkeypatch.setattr(main, "LATEST_PATH", latest)
    monkeypatch.setattr(main, "fetch_kev", lambda: {
        "count": 0, "catalogVersion": "2026.12.24",
        "vulnerabilities": []})
    monkeypatch.setattr(main, "fetch_euvd_kev", lambda: [
        _euvd_row("CVE-2026-107101", "EUVD-2026-155652", "2026-12-16",
                  ["eukev_kev"]),
        _euvd_row("CVE-2026-111111", "EUVD-2026-160000", "2026-12-15",
                  ["eukev_kev"]),
    ])
    monkeypatch.setattr(main, "fetch_euvd_detail", lambda cve, euvd=None: {
        "description": "Trellix HX auth bypass", "enisaIdVendor": [
            {"vendor": {"name": "Trellix"}}],
        "enisaIdProduct": [{"product": {"name": "HX Console"}}]})
    monkeypatch.setattr(main, "fetch_vulnrichment", lambda cve: {})
    monkeypatch.setattr(main, "fetch_nvd", lambda cve, api_key=None: {})
    monkeypatch.setenv("KEV_MAX_NEW_PER_RUN", "1")

    log = main.run_pipeline(research_engine=_FakeResearch(), cve_count=10)
    assert log["cves_processed"] == 1
    saved = json.loads((cves / "CVE-2026-107101.json").read_text())
    assert saved["kev_lists"] == ["eu"]
    assert saved["eu_kev_id"] == "EUVD-2026-155652"
    assert saved["kev_date_added"] == "2026-12-16"
    assert saved["kev_seq"] is None and saved["kev_catalog_count"] is None
    assert saved["kev_vendor_project"] == "Trellix"
    assert saved["kev_product"] == "HX Console"
    assert saved["kev_short_description"] == "Trellix HX auth bypass"
    assert saved["bod_26_04"]["requires_forensic_analysis_if_public"] is False
    ix = json.loads(index.read_text())
    assert [e["cve_id"] for e in ix["cves"]] == ["CVE-2026-107101"]
    assert ix["cves"][0]["kev_lists"] == ["eu"]
    assert not (cves / "CVE-2026-111111.json").exists()
