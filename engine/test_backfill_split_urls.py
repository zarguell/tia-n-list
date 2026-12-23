#!/usr/bin/env python3
"""Offline tests for the space-split URL backfill and the merge title guard.

2026-11-26 audit Issue 2 / Rec 2 (owner decision c30c0d52ff28).
Run: pytest engine/test_backfill_split_urls.py
"""
import json
import os
import sys
import tempfile

import pytest

ENGINE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ENGINE)

import backfill_split_urls as bf              # noqa: E402
import merge                                  # noqa: E402


@pytest.fixture
def sandbox(monkeypatch):
    with tempfile.TemporaryDirectory() as events:
        monkeypatch.setattr(bf, "EVENTS", events)
        yield events


def _event(events, eid, title, url, **extra):
    meta = {"id": eid, "title": title, "kind": "update",
            "source": "example.com", "url": url,
            "published_at": "2026-11-26T10:00:00Z",
            "cves": ["CVE-2026-114938"], "lang": "en"}
    meta.update(extra)
    with open(os.path.join(events, eid + ".json"), "w") as fh:
        json.dump(meta, fh, indent=1)
    with open(os.path.join(events, eid + ".md"), "w") as fh:
        fh.write(title + "\n\nvia Mastodon " + url + "\n")
    return meta


def test_mangled_detection_and_registrable_host():
    assert bf.is_mangled("The paradox https:// federalnewsnetwork.com/a/b")
    assert bf.is_mangled("Fix CVE -2026-114938 and CVE-2026 -114938 now")
    assert not bf.is_mangled("The paradox of the CMMC pause")
    assert not bf.is_mangled("Advisory at https://example.com/a")
    assert bf.registrable("www.bleepingcomputer.com") == "bleepingcomputer.com"
    assert bf.registrable("news.bbc.co.uk") == "bbc.co.uk"
    assert bf.same_registrable_host("www.krebsonsecurity.com", "krebsonsecurity.com")
    assert not bf.same_registrable_host("arstechnica.com", "krebsonsecurity.com")


def test_credible_title_filters():
    url = "https://krebsonsecurity.com/2026/10/microsoft-patches/"
    assert bf.extract_page_title(
        "<html><title>Microsoft Patches &amp; Fixes &lt;tag&gt;</title></html>"
    ) == "Microsoft Patches & Fixes <tag>"
    assert bf.credible_title(
        "Microsoft Patches More Than 1,400 Security Flaws", url, url)
    # Redirect to an unrelated host, bot templates, short and split titles.
    assert not bf.credible_title(
        "Microsoft Patches More Than 1,400 Security Flaws",
        "https://parking.example/landing", url)
    assert not bf.credible_title("Just a moment...", url, url)
    assert not bf.credible_title("Attention Required! | Cloudflare", url, url)
    assert not bf.credible_title("A post by someone on the fediverse", url, url)
    assert not bf.credible_title("Short", url, url)
    assert not bf.credible_title(
        "Microsoft Patches Flaws https:// krebsonsecurity.com/a", url, url)
    assert not bf.credible_title("Microsoft\x00Patches Flaws Now", url, url)


def test_repair_in_place_removes_only_spaces_inside_url_and_cve():
    assert bf.repair_in_place(
        "The paradox of the CMMC pause https:// federalnewsnetwork.com/comment "
        "ary/2026/12/the-paradox-of-the-cmmc-pause/") == (
        "The paradox of the CMMC pause "
        "https://federalnewsnetwork.com/commentary/2026/12/"
        "the-paradox-of-the-cmmc-pause/")
    assert bf.repair_in_place(
        "Hackers target Vite servers https:// bleepingcomputer.com/news/security/"
        "hackers-target-exposed-vite # infosec") == (
        "Hackers target Vite servers "
        "https://bleepingcomputer.com/news/security/hackers-target-exposed-vite "
        "# infosec")
    assert bf.repair_in_place(
        "We are updating our packages to fix # java4shell # CVE "
        "-2026-114938 . See https:// forum.cloudron.io/topic/16303/ "
        "java4shell-cve-2026-114938") == (
        "We are updating our packages to fix # java4shell # CVE-2026-114938 . "
        "See https://forum.cloudron.io/topic/16303/java4shell-cve-2026-114938")


def test_backfill_fetches_once_per_url_and_rewrites_surgically(
        sandbox, monkeypatch, capsys):
    events = sandbox
    url = "https://cybersecuritynews.com/french-blood-plasma-freezers-hacked/"
    title = ("Reward: You've unlocked the Bronze Thermometer of Mild "
             "Catastrophe — it reads fine, until it doesn't. https:// "
             "cybersecuritynews.com/french-")
    fallback = ("Reward: You've unlocked the Bronze Thermometer of Mild "
                "Catastrophe — it reads fine, until it doesn't. "
                "https://cybersecuritynews.com/french-")
    clean = "Hackers Hijacked French Blood Plasma Freezers, Changing Temperatures"
    bad_url = "https://arstechnica.com/security/2026/11/vulnerability"
    bad_title = "Critical flaw in Linux NFS server https:// arstechnica."
    _event(events, "masto:1", title, url,
           content_md=title + "\n\nvia Mastodon " + url + "\n")
    _event(events, "masto:2", title, url)       # same url -> one fetch
    _event(events, "masto:3", bad_title, bad_url)

    calls = []

    def _fetch(u, timeout=5):
        calls.append(u)
        if u == url:
            return (url, "<html><title>" + clean + "</title></html>")
        raise RuntimeError("bot blocked")

    monkeypatch.setattr(bf, "_fetch_page", _fetch)
    written, skipped, failed = bf.repair(events, dry_run=True)
    assert (written, skipped, failed) == (3, 0, 0)
    out = capsys.readouterr().out
    assert "DRY   masto:1 [fetched]" in out and clean in out
    assert "DRY   masto:3 [in-place]" in out
    assert len(calls) == 2, "one fetch per unique URL"
    # Dry-run leaves every file byte-identical.
    assert json.load(open(os.path.join(events, "masto:1.json")))["title"] == title

    written, skipped, failed = bf.repair(events, dry_run=False)
    assert (written, skipped, failed) == (3, 0, 0)
    meta = json.load(open(os.path.join(events, "masto:1.json")))
    assert meta["title"] == clean
    assert meta["cves"] == ["CVE-2026-114938"] and meta["lang"] == "en"
    assert meta["id"] == "masto:1" and meta["url"] == url
    assert meta["content_md"].splitlines()[0] == clean
    assert open(os.path.join(events, "masto:1.md")).read().splitlines()[0] == clean
    assert json.load(open(os.path.join(events, "masto:2.json")))["title"] == clean
    fallback_meta = json.load(open(os.path.join(events, "masto:3.json")))
    assert fallback_meta["title"] == (
        "Critical flaw in Linux NFS server https://arstechnica.")
    # Idempotent: no candidates after repair.
    assert bf.candidates(events) == []


def test_backfill_skips_unrepairable_without_blanking(sandbox, monkeypatch, capsys):
    events = sandbox
    bad = "Some headline https:// "
    url = "https://example.com/post"
    _event(events, "masto:bad", bad, url)
    monkeypatch.setattr(bf, "_fetch_page",
                        lambda u, timeout=5: (None, None))
    written, skipped, failed = bf.repair(events, dry_run=False)
    assert (written, skipped, failed) == (0, 1, 1)
    assert json.load(open(os.path.join(events, "masto:bad.json")))["title"] == bad
    assert "SKIP  masto:bad" in capsys.readouterr().out


def test_merge_guard_rejects_split_urls_in_canonical_titles():
    split = ("Java4Shell https:// calif.io/java4shell/ CVE-2026-114938 "
             "https:// openjdk.org/groups/vulnerability")
    assert merge._raw_title(split)
    assert not merge.SPLIT_URL_RE.search(
        merge.strip_title_debris(split)), "no split URL may survive debris strip"
    evs = {
        "masto:split": {"id": "masto:split", "title": split,
                        "published_at": "2026-12-01T00:00:00Z"},
        "rss:clean": {"id": "rss:clean",
                      "title": "Java4Shell: critical OpenJDK RCE explained",
                      "published_at": "2026-11-30T00:00:00Z"},
    }
    story = {"id": "java", "title": split,
             "events": [{"event_id": "masto:split"}, {"event_id": "rss:clean"}]}
    assert merge.preferred_title(story, evs) == evs["rss:clean"]["title"]
    # With no clean candidate, the current title is stripped of split URLs.
    only = merge.preferred_title(
        {"id": "solo", "title": "Java4Shell https:// calif.io/java4shell/",
         "events": [{"event_id": "masto:split"}]},
        {"masto:split": evs["masto:split"]})
    assert only and not merge.SPLIT_URL_RE.search(only)
