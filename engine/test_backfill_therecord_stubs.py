#!/usr/bin/env python3
"""Offline tests for the one-off therecord.media stub backfill.

Run: pytest engine/test_backfill_therecord_stubs.py
"""
import json
import os
import sys
import tempfile

import pytest

ENGINE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ENGINE)

import ingest                                      # noqa: E402
import triage                                      # noqa: E402
import backfill_therecord_stubs as bf              # noqa: E402


@pytest.fixture
def sandbox(monkeypatch):
    """Point the backfill AND triage's event reader at a temp store."""
    with tempfile.TemporaryDirectory() as root:
        events = os.path.join(root, "events")
        stories = os.path.join(root, "stories")
        os.makedirs(events)
        os.makedirs(stories)
        monkeypatch.setattr(bf, "EVENTS", events)
        monkeypatch.setattr(bf, "STORIES", stories)
        monkeypatch.setattr(triage, "EVENTS", events)
        yield root, events, stories


def _event(events, eid, source, url, body, **extra):
    meta = {"id": eid, "title": "Stub story " + eid, "kind": "update",
            "source": source, "url": url, "published_at": "2026-11-19T10:00:00Z",
            "cves": [], "lang": "en"}
    meta.update(extra)
    with open(os.path.join(events, eid + ".json"), "w") as fh:
        json.dump(meta, fh)
    with open(os.path.join(events, eid + ".md"), "w") as fh:
        fh.write(body)
    return meta


def _html(*paragraphs):
    return "<html><body>" + "".join(
        f'<p class="paragraph">{p}</p>' for p in paragraphs) + "</body></html>"


def test_backfill_rewrites_stubs_recomputes_fields_and_rolls_story(
        sandbox, monkeypatch, capsys):
    _root, events, stories = sandbox
    java = "https://therecord.media/cisa-issues-java4shell-alert"
    optim = "https://therecord.media/optimizely-malicious-code-customer-sites"
    nsa = "https://therecord.media/nsa-net-disruptions"
    stub = "https://therecord.media/nyc-council-passes-bill-ban-surveillance-pricing"
    _event(events, "rss:short", "therecord.media", stub,
           "A one sentence teaser about a city council vote.\n",
           content_md="A one sentence teaser about a city council vote.\n")
    # The Java4Shell teaser is 264 B in the real store: included by priority.
    _event(events, "rss:java", "therecord.media", java, "J" * 263 + "\n")
    _event(events, "rss:optim", "therecord.media", optim, "O" * 185 + "\n")
    _event(events, "rss:nsa", "therecord.media", nsa, "N" * 161 + "\n")
    _event(events, "rss:fail", "therecord.media",
           "https://therecord.media/broken-page", "F" * 150 + "\n")
    _event(events, "rss:other", "bleepingcomputer.com", stub, "X" * 100 + "\n")
    _event(events, "rd:wrapper", "therecord.media", stub, "submitted by /u/x\n")
    _event(events, "rss:big", "therecord.media", stub, "L" * 400 + "\n")

    pages = {
        stub: _html("The city council passed an ordinance banning the sale of "
                    "surveillance pricing data to government agencies this week."),
        java: _html("CISA warned that CVE-2026-114938 in the Java runtime could "
                    "let an attacker take over a server without a password."),
        optim: _html("Researchers found malicious JavaScript on 178 websites "
                     "using the Optimizely platform this month."),
        nsa: _html("The NSA ordered staggered arrivals at Fort Meade while "
                   "technicians restored its classified internal network."),
    }
    monkeypatch.setattr(ingest, "_fetch_full_text", lambda url: pages.get(url))

    with open(os.path.join(stories, "short.json"), "w") as fh:
        json.dump({"id": "short", "title": "Short", "last_seen": "2000-01-01T00:00:00Z",
                   "cves": ["CVE-1999-0001"], "sources": ["old.example"],
                   "events": [{"event_id": "rss:short"}]}, fh)
    with open(os.path.join(stories, "java.json"), "w") as fh:
        json.dump({"id": "java", "title": "Java", "last_seen": "2000-01-01T00:00:00Z",
                   "cves": [], "sources": [], "events": [{"event_id": "rss:java"}]}, fh)

    assert bf.run() == 1, "a failed fetch must be reported as a skip"
    out = capsys.readouterr().out
    assert out.index("rss:java") < out.index("rss:optim") < out.index("rss:nsa"), \
        "the three cited stories must be attempted in the audit's priority order"
    assert "SKIP  rss:fail" in out

    body = ingest.strip_marketing(ingest.strip_html(pages[stub]))
    meta = json.load(open(os.path.join(events, "rss:short.json")))
    assert open(os.path.join(events, "rss:short.md")).read() == body + "\n"
    assert meta["content_md"] == body + "\n"
    assert meta["cves"] == [] and meta["lang"] == "en"
    java_meta = json.load(open(os.path.join(events, "rss:java.json")))
    assert java_meta["cves"] == ["CVE-2026-114938"], java_meta
    assert "content_md" not in java_meta, "do not add a key ingest never writes"
    assert open(os.path.join(events, "rss:java.md")).read() == (
        ingest.strip_marketing(ingest.strip_html(pages[java])) + "\n")

    # Failed fetch and non-candidates are byte-identical.
    unchanged = {"rss:fail": "F" * 150 + "\n",
                 "rss:other": "X" * 100 + "\n",
                 "rd:wrapper": "submitted by /u/x\n",
                 "rss:big": "L" * 400 + "\n"}
    for eid, text in unchanged.items():
        assert open(os.path.join(events, eid + ".md")).read() == text

    story = json.load(open(os.path.join(stories, "short.json")))
    assert story["cves"] == [] and story["sources"] == ["therecord.media"], story
    assert story["last_seen"] == "2026-11-19T10:00:00Z" and story["n_sources"] == 1
    story = json.load(open(os.path.join(stories, "java.json")))
    assert story["cves"] == ["CVE-2026-114938"], story

    # Idempotent for ordinary stubs: rewritten bodies are no longer candidates.
    before = open(os.path.join(events, "rss:short.md")).read()
    bf.run()
    assert open(os.path.join(events, "rss:short.md")).read() == before


def test_candidate_scope_and_dry_run(sandbox, monkeypatch, capsys):
    _root, events, _stories = sandbox
    url = "https://therecord.media/nsa-net-disruptions"
    _event(events, "rss:nsa", "therecord.media", url, "N" * 161 + "\n")
    _event(events, "rd:skip", "therecord.media", url, "S" * 10 + "\n")
    ids = [eid for eid, _m, _b, _body, _u in bf.candidates()]
    assert ids == ["rss:nsa"], ids

    monkeypatch.setattr(ingest, "_fetch_full_text",
                        lambda url: _html("A restored classified NSA network "
                                          "after the disruption at Fort Meade."))
    assert bf.run(dry_run=True) == 0
    out = capsys.readouterr().out
    assert "DRY   rss:nsa" in out and "162 -> " in out, out
    assert open(os.path.join(events, "rss:nsa.md")).read() == "N" * 161 + "\n"
