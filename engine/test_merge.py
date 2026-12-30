#!/usr/bin/env python3
"""Merge clustering contract suite — actor-anchored victim-claim series (2026-08-15).

The user's complaint: a burst of TheGentlemen data-leak-site claims
("TheGentlemen Ransomware Attack on <victim>") each became its own story
because the token matcher needs >= 2 shared discriminators and the titles share
only the actor name ("ransomware"/"attack"/"targets" are generic/cyber-stopped,
and the victim names differ). The fix adds a NARROW actor-series path: same
threat-actor token (leading-"the" normalized, so "TheGentlemen" == "The
Gentlemen"), BOTH titles must look like ransomware/breach victim claims, the
claim must be temporally near an ACTIVE series (14d window), and distinct
advisory/vuln series codes still block.

The general >= 2-discriminator Jaccard bar is deliberately NOT loosened — it
was tuned against false merges (LoadMaster->SharePoint, HashiCorp AV26-797->
791, mobile->non-mobile, Stormcast Tue->Mon). This suite pins both sides.

Run: python3 engine/test_merge.py   (exit 0 = pass)
Wired into CI (site-deploy.yml).
"""
import os
import sys
import glob
import json
import tempfile
import io
import contextlib

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import merge  # noqa: E402
from repair_dedupe import merge_story  # noqa: E402  (the path merge.py sweeps use)

failures = []


def check(name, got, want):
    ok = (got == want) if (isinstance(want, (tuple, list, str))
                           or isinstance(got, str)) else (abs(got - want) < 1e-9)
    print(f"  {'PASS' if ok else 'FAIL'} {name}: got {got!r} want {want!r}")
    if not ok:
        failures.append(name)


def ev(eid, title, published="2026-08-15T00:05:53Z"):
    return {"id": eid, "title": title, "url": f"https://malware.news/t/{eid}",
            "published_at": published, "cves": []}


def story(sid, title, last_seen="2026-08-15T00:05:53Z", n_events=1,
          merged_into=None, cves=None):
    return {"id": sid, "title": title, "cves": cves or [],
            "events": [{"event_id": f"e{i}", "label": "original"} for i in range(n_events)],
            "last_seen": last_seen, "sources": ["malware.news"], "n_sources": 1,
            **({"merged_into": merged_into} if merged_into else {})}


# --- fixtures from the real 2026-08-15 batch (verbatim titles) ---
GENTLEMEN = [
    ("mf:160296", "TheGentlemen Ransomware Attack on I.P.S. Srl", "2026-08-15T00:05:53Z"),
    ("mf:160299", "The Gentlemen Ransomware Attack on Vector Two Technology", "2026-08-15T00:06:00Z"),
    ("mf:160300", "TheGentlemen Ransomware Attack on ACLI Italy", "2026-08-15T00:06:04Z"),
    ("mf:160301", "TheGentlemen Ransomware Attack Targets Avanta Maroc", "2026-08-15T00:06:08Z"),
    ("mf:160302", "TheGentlemen Ransomware Group Attacks Plaza Auto Mall", "2026-08-15T00:06:13Z"),
    ("mf:160303", "TheGentlemen Targets KFC Kosova in Ransomware Attack", "2026-08-15T00:06:16Z"),
    ("mf:160304", "TheGentlemen Ransomware Attack on Safeware Inc", "2026-08-15T00:06:19Z"),
]
ANALYSIS = "TheGentlemen Ransomware Maintains Suite of EDR Killers (ESET details)"
CLOP = "Clop Ransomware Targets Zebra.com in Major Data Breach"
STORM = "Storm Ransomware Targets Canadian Iron Foundry Integra Castings"

print("== actor-series path ==")
merge.story_url_cache = {}
s_ipssrl = story("i-p-s-srl", GENTLEMEN[0][1])
check("gentlemen claim vs gentlemen claim -> 45.0",
      merge.match_scores(ev(*GENTLEMEN[1]), s_ipssrl), 45.0)
check("cross-form (TheGentlemen vs The Gentlemen) -> 45.0",
      merge.match_scores(ev(*GENTLEMEN[6]), story("x", GENTLEMEN[1][1])), 45.0)
check("different actors (Clop vs Storm) -> 0.0",
      merge.match_scores(ev("z", CLOP), story("s", STORM)), 0.0)
check("analysis vs claim (EDR-killers) -> 0.0",
      merge.match_scores(ev("z", ANALYSIS), s_ipssrl), 0.0)
check("claim vs analysis -> 0.0",
      merge.match_scores(ev(*GENTLEMEN[2]), story("edr", ANALYSIS)), 0.0)
check("window: 10-day gap -> 35.0 (45 - gap)",
      merge.match_scores(ev("z", GENTLEMEN[0][1], "2026-08-25T00:00:00Z"),
                         story("x", GENTLEMEN[0][1], "2026-08-15T00:00:00Z")), 35.0)
check("window: 20-day gap -> 0.0 (stale series)",
      merge.match_scores(ev("z", GENTLEMEN[0][1], "2026-09-04T00:00:00Z"),
                         story("x", GENTLEMEN[0][1], "2026-08-15T00:00:00Z")), 0.0)
check("redirect shell never matches -> 0.0",
      merge.match_scores(ev(*GENTLEMEN[3]),
                         story("old", GENTLEMEN[0][1], merged_into="canonical")), 0.0)
check("distinct series codes block actor path (Storm-0324 vs Storm-0539) -> 0.0",
      merge.match_scores(ev("z", "Storm-0324 ransomware targets KFC Kosova"),
                         story("x", "Storm-0539 ransomware targets Plaza Auto Mall")), 0.0)

print("== existing paths untouched ==")
merge.story_url_cache = {}
u = "https://example.com/unique-story"
s_with_url = story("u2", "Title")
s_with_url["events"] = [{"event_id": "x", "label": "original"}]
merge.story_url_cache = {"u2": {merge.norm_url(u)}}
check("URL match still 100.0",
      merge.match_scores({**ev("z", "Unrelated Title"), "url": u}, s_with_url), 100.0)
merge.story_url_cache = {}
check("focused title-CVE match still 50.0",
      merge.match_scores(ev("z", "FortiGate RCE CVE-2026-99999 exploited in attacks"),
                         story("f", "FortiGate CVE-2026-99999", cves=["CVE-2026-99999"])), 50.0)
check("generic Jaccard still 10.0 on 2+ shared discriminators",
      merge.match_scores(ev("z", "FortiGate firewall flaw exploited in attacks"),
                         story("f", "FortiGate firewall flaws under attack")), 10.0)
check("LoadMaster -> SharePoint still 0.0 (no shared discriminators)",
      merge.match_scores(ev("z", "Progress LoadMaster command injection CVE-2026-12345"),
                         story("sp", "Microsoft SharePoint RCE exploited")), 0.0)
check("HashiCorp AV26-797 vs AV26-791 distinct codes -> 0.0",
      merge.match_scores(ev("z", "HashiCorp security advisory (AV26-797)"),
                         story("h", "HashiCorp security advisory (AV26-791)")), 0.0)

print("== advisory-code catch-all guard (2026-10-17 decision 584241d6a901) ==")
# A focused single-advisory disclosure (one AV id, CVEs disjoint from the
# story's) never absorbs into a "patches N vulnerabilities" catch-all —
# the PAN-OS AV26-905/CVE-2026-0310 story must not merge into the
# CVE-2026-0322 catch-all. A genuine multi-advisory roundup still merges.
catchall = story("palo-alto-networks-patches-13-vulnerabilities",
                 "Palo Alto Networks Patches 13 Vulnerabilities",
                 cves=["CVE-2026-0322"])
focused = ev("z", "Palo Alto Networks security advisory (AV26-905)",
               )
focused["cves"] = ["CVE-2026-0310"]
check("focused AV26-905 disclosure vs CVE-2026-0322 catch-all -> 0.0",
      merge.match_scores(focused, catchall), 0.0)
own = story("palo-alto-networks-security-advisory-av26-905-cve-2026-0310-buff",
             "Palo Alto Networks Security Advisory AV26-905: CVE-2026-0310 Buffer Overflow in PAN-OS",
             cves=["CVE-2026-0310"])
check("focused disclosure still matches its own advisory story -> 50.0",
      merge.match_scores(focused, own), 50.0)
roundup = ev("z", "Palo Alto Networks security advisories (AV26-1041) (AV26-1056)")
roundup["cves"] = ["CVE-2026-0322"]
check("multi-advisory roundup on the catch-all CVE still merges -> 50.0",
      merge.match_scores(roundup, catchall), 50.0)
same_cve = ev("z", "CVE-2026-0322: Actively Exploited PAN-OS RCE Flaw Enables Root Access")
same_cve["cves"] = ["CVE-2026-0322"]
check("same-CVE focused event still merges into the catch-all -> 50.0",
      merge.match_scores(same_cve, catchall), 50.0)
plain = story("plain", "Palo Alto Networks PAN-OS update released")
check("guard is catch-all-shaped only: plain story unaffected",
      merge.match_scores(focused, plain) > 0.0, True)

print("== normalized URL identity (2026-09-16 cspusep2026 class) ==")
# feed republishing mutates URLs: scheme, www., utm params, fragments,
# trailing slash — all one article, all one story
check("norm_url collapses tracking/www/scheme variants",
      merge.norm_url("HTTPS://WWW.Oracle.com/security-alerts/cspusep2026.html?utm_source=Mastodon&x=1#f"),
      "oracle.com/security-alerts/cspusep2026.html?x=1")
check("norm_url drops trailing slash", merge.norm_url("https://a.b/c/"), "a.b/c")
check("norm_url keeps non-tracking params",
      merge.norm_url("https://a.b/p?page=2&fbclid=zz"), "a.b/p?page=2")
check("norm_url empty-safe", merge.norm_url(""), "")
CANON = "https://www.oracle.com/security-alerts/cspusep2026.html"
merge.story_url_cache = {"cpu": {merge.norm_url(CANON)}}
check("utm-variant of the advisory URL still 100.0",
      merge.match_scores({**ev("z", "Oracle CPU marathon"),
                          "url": "https://oracle.com/security-alerts/cspusep2026.html?utm_source=Mastodon"},
                         story("cpu", "Oracle September 2026 CPU")), 100.0)
merge.story_url_cache = {}

print("== metadata-CVE affinity + pollution guard ==")
check("metadata cves match when title names none",
      merge.match_scores({**ev("z", "Oracle ships its biggest patch drop of the quarter"),
                          "cves": ["CVE-2026-87286"]},
                         story("cpu", "Oracle September 2026 CPU", cves=["CVE-2026-87286"])), 50.0)
check("title CVEs still preferred over metadata",
      merge.match_scores(ev("z", "FortiGate RCE CVE-2026-99999 exploited"),
                         story("f", "FortiGate CVE-2026-99999", cves=["CVE-2026-99999"])), 50.0)
check("disjoint advisory codes block polluted story cves (metadata path)",
      merge.match_scores({**ev("z", "Check Point VPN advisory (AV26-918)"),
                          "cves": ["CVE-2026-85102"]},
                         story("july", "Check Point advisory (AV26-902)",
                               cves=["CVE-2026-85102"])), 0.0)
check("3+ metadata cves (roundup) do not snap to one story",
      merge.match_scores({**ev("z", "This month in vendor patches"),
                          "cves": ["CVE-2026-1", "CVE-2026-2", "CVE-2026-3"]},
                         story("m", "Some patch roundup", cves=["CVE-2026-2"])), 0.0)

print("== advisory ids in the slug ==")
check("av26-891 vs av26-825 in the slug are distinct advisories",
      merge.distinct_advisory_ids("jetbrains-security-advisory-av26-891",
                                  "jetbrains-security-advisory-av26-825"), True)
check("same advisory id is not distinct",
      merge.distinct_advisory_ids("x-av26-891", "x-av26-891"), False)
check("bare slug-index suffix is not an advisory code",
      merge.distinct_advisory_ids("foo-5000", "foo-6000"), False)
check("index suffix vs advisory is not a two-sided match",
      merge.distinct_advisory_ids("foo-5000", "foo-av26-891"), False)

print("== full advisory-code capture (2026-10-04 audit fix) ==")
# SERIES_RE's own comment cites CVE-2026-1234 as a match, and
# distinct_series_codes' docstring cites CVE-2026-19598 as a code — but the
# old regex captured only the year segment (CVE-2026), which made the
# advisory-code guard inert for every CVE/EUVD-titled pair: the duplicate
# suspects probe flagged advisory-distinct pairs it was documented to
# exonerate, and match_scores mechanically attached EUVD-2026-92047
# (LaraDashboard) to EUVD-2026-85013 (Manalyze) at 4.44 (2026-10-04 audit).
merge.story_url_cache = {}
check("SERIES_RE captures the full CVE number (comment example)",
      tuple(merge._series_codes("Gravity Forms patched (CVE-2026-1234)")),
      ("CVE-2026-1234",))
check("different full CVEs are distinct series codes",
      merge.distinct_series_codes("CVE-2026-95273 path traversal in changedetection.io",
                                  "CVE-2026-95272: path traversal in changedetection.io"), True)
check("the same full code is not distinct",
      merge.distinct_series_codes("CVE-2026-95273 x", "CVE-2026-95273 y"), False)
check("CVE slug counts as advisory id (docstring example cve-2024-37079)",
      merge.distinct_advisory_ids("flaw-cve-2024-37079-details",
                                  "flaw-cve-2024-37078-details"), True)
check("cross-EUVD event no longer attaches to unrelated product story",
      merge.match_scores(
          ev("z", "🚨 EUVD-2026-92047 📊 Score: 6.3/10 (CVSS v3.1) 📦 Product: laradashboard 🏢 Vendor: laradashboard 📅 Updated: 2026-10-03"),
          story("m", "EUVD-2026-85013 📊 Score: 4.8/10 (CVSS v3.1) 📦 Product: Manalyze 🏢 Vendor: JusticeRage")), 0.0)
check("same-full-code event still title-matches its story",
      merge.match_scores(
          ev("z", "EUVD-2026-85013 Manalyze flaw exploited in attacks update"),
          story("m", "EUVD-2026-85013 Manalyze flaw exploited in attacks")) > 0, True)

print("== discriminator token floor (score.py coherence consumer) ==")
# score.py's coherence test passes minlen=3 so 3-char PRODUCT names survive;
# every dedup/merge consumer keeps the 4-char floor (widening it would change
# duplicate_suspects/entity_dup recall — do not let this default drift).
check("default floor still drops 3-char tokens (dedup behaviour unchanged)",
      tuple(sorted(merge.title_discriminators(
          "PHP warns admins of flaws in version 9.2"))),
      ("admins", "version"))
check("minlen=3 keeps the 3-char product names PHP and SQL",
      tuple(sorted(merge.title_discriminators("PHP and the SQL flaw", 3))),
      ("php", "sql"))

print("== batch convergence (the real 7-event burst) ==")
# Simulate merge.py main(): events processed in order, one story created, the
# rest fold into it via the actor path.
stories = {}
for eid, title, pub in GENTLEMEN:
    e = ev(eid, title, pub)
    t = merge.match_story(e, stories)
    if t is None:
        slug = title.lower().replace(" ", "-")
        stories[slug] = story(slug, title, last_seen=pub)
    else:
        stories[t]["events"].append({"event_id": eid, "label": "update"})
        stories[t]["last_seen"] = pub
live = [s for s in stories.values()]
check("burst collapses to exactly 1 story", len(live), 1)
check("series story holds all 7 events", len(live[0]["events"]), 7)

# cross-batch: a later claim must converge on the MOST complete series story
series = story("series", GENTLEMEN[0][1], last_seen="2026-08-15T00:06:19Z", n_events=7)
solo = story("solo", GENTLEMEN[4][1], last_seen="2026-08-15T00:06:13Z")
pick = merge.match_story(ev("later", "TheGentlemen Ransomware Attack on Next Victim",
                            "2026-08-16T00:00:00Z"),
                         {"series": series, "solo": solo})
check("later claim converges on the 7-event series", pick, "series")

print("== write-time double-reference guard (2026-10-13 decisions batch) ==")
# Seed the double-reference class: event mf:1 already lives in story "alpha".
# The writers (merge queue attach, social replay attach, mint, desk backfill)
# must refuse to place it into a second ACTIVE story.
guard_stories = {
    "alpha": {"id": "alpha", "title": "Alpha holds it",
              "events": [{"event_id": "mf:1", "label": "original"}],
              "sources": ["a.com"], "n_sources": 1, "cves": [],
              "first_seen": "2026-08-15T00:05:53Z",
              "last_seen": "2026-08-15T00:05:53Z"},
    "beta": {"id": "beta", "title": "Beta must not take it",
             "events": [], "sources": [], "n_sources": 0, "cves": [],
             "first_seen": "2026-08-15T00:05:53Z",
             "last_seen": "2026-08-15T00:05:53Z"},
    "shell": {"id": "shell", "title": "merged away",
              "events": [{"event_id": "mf:9", "label": "original"}],
              "sources": [], "n_sources": 0, "cves": [],
              "merged_into": "alpha",
              "first_seen": "2026-08-15T00:05:53Z",
              "last_seen": "2026-08-15T00:05:53Z"},
}
check("owner story detected", merge.event_owner(guard_stories, "mf:1"), "alpha")
check("own ref is not an owner (exclude)",
      merge.event_owner(guard_stories, "mf:1", exclude="alpha") is None, True)
check("merged shell is not an active owner",
      merge.event_owner(guard_stories, "mf:9") is None, True)
check("unreferenced event has no owner",
      merge.event_owner(guard_stories, "mf:404") is None, True)

guard_ev = {"id": "mf:1", "title": "reworded pickup of the same event",
            "url": "https://a.com/mf-1", "published_at": "2026-08-16T00:05:53Z",
            "cves": []}
merge.story_url_cache = {}
check("attach into a second story is rejected",
      merge._attach_event("mf:1", guard_ev, guard_stories["beta"],
                          guard_stories), False)
check("rejected attach left no double reference",
      tuple(r["event_id"] for r in guard_stories["beta"]["events"]), ())
check("owner still holds exactly one ref",
      tuple(r["event_id"] for r in guard_stories["alpha"]["events"]),
      ("mf:1",))
check("guard passes when the event is unowned (normal attach) (back-compat)",
      merge._attach_event("mf:7", {"id": "mf:7", "title": "fresh event",
                                   "url": "https://a.com/mf-7",
                                   "published_at": "2026-08-16T01:00:00Z",
                                   "cves": []},
                          guard_stories["beta"], guard_stories), True)
check("3-arg call (no stories passed) keeps the old contract",
      merge._attach_event("mf:8", {"id": "mf:8", "title": "unit test path",
                                   "url": "https://a.com/mf-8",
                                   "published_at": "2026-08-16T02:00:00Z",
                                   "cves": []},
                          guard_stories["beta"]), True)

print("== corrupt-JSON hardening (fail-open loads) ==")
# One bad file must not stall the hourly pipeline: stories skip-and-warn,
# MANIFEST/QUEUE fall back to the same defaults main() used for missing files.
_orig_stories, _orig_manifest, _orig_queue = merge.STORIES, merge.MANIFEST, merge.QUEUE
try:
    with tempfile.TemporaryDirectory() as td:
        good = {"id": "good-story", "title": "Good", "events": []}
        with open(os.path.join(td, "good.json"), "w") as f:
            json.dump(good, f)
        open(os.path.join(td, "empty.json"), "w").close()  # zero-length -> JSONDecodeError
        with open(os.path.join(td, "corrupt.json"), "w") as f:
            f.write("{not json")
        merge.STORIES = td
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            loaded = merge.load_stories()
        check("empty+corrupt story files skipped, good kept", ",".join(sorted(loaded.keys())), "good-story")
        check("story warning names the bad file", str("empty.json" in err.getvalue() and "corrupt.json" in err.getvalue()), "True")
    with tempfile.TemporaryDirectory() as td:
        bad_manifest = os.path.join(td, "manifest.json")
        with open(bad_manifest, "w") as f:
            f.write("{oops")
        merge.MANIFEST = bad_manifest
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            got = merge._load_json_or_default(merge.MANIFEST, {"stories_per_day": {}})
        check("corrupt MANIFEST falls back to default", json.dumps(got, sort_keys=True), json.dumps({"stories_per_day": {}}, sort_keys=True))
        check("manifest warning names the file", str(bad_manifest in err.getvalue()), "True")
        empty_manifest = os.path.join(td, "empty-manifest.json")
        open(empty_manifest, "w").close()
        with contextlib.redirect_stderr(io.StringIO()):
            check("empty MANIFEST falls back to default",
                  json.dumps(merge._load_json_or_default(empty_manifest, {"stories_per_day": {}}), sort_keys=True),
                  json.dumps({"stories_per_day": {}}, sort_keys=True))
    with tempfile.TemporaryDirectory() as td:
        bad_queue = os.path.join(td, "new-events.json")
        with open(bad_queue, "w") as f:
            f.write("")  # empty queue file
        merge.QUEUE = bad_queue
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            got = merge._load_json_or_default(merge.QUEUE, {"events": []})
        check("corrupt/empty QUEUE falls back to empty", json.dumps(got, sort_keys=True), json.dumps({"events": []}, sort_keys=True))
        check("queue warning names the file", str(bad_queue in err.getvalue()), "True")
finally:
    merge.STORIES, merge.MANIFEST, merge.QUEUE = _orig_stories, _orig_manifest, _orig_queue

print("== story-title hygiene (2026-10-18 decisions batch 6cb97b2fc92b) ==")
# The FreeRDP regression (audit Issue 3 / Rec 5): the story title stayed
# pinned to the FOUNDING toot's raw headline while the story's newer
# threataft.com event carried a clean title. A raw toot/aggregator title is
# replaced by the newest clean event title; a clean (analyst-set) title is
# never touched.
RAW = ("We've just released # FreeRDP 3.32.0 This one is a huge # feature "
       "and # CVE release, update highly recommended! Check it out at "
       "https:// fre")
CLEAN = "FreeRDP 3.32.0 fixes CVE-2026-111380 (8.8) in macOS/iOS"
check("raw toot debris detected", merge._raw_title(RAW), True)
check("a clean headline is not raw", merge._raw_title(CLEAN), False)
check("hashtag markers stripped, words kept",
      merge.strip_title_debris("a huge # feature and #CVE fix"),
      "a huge feature and CVE fix")
check("truncated https:// fragment stripped",
      merge.strip_title_debris("Update now https:// fre"), "Update now")
check("full URL stripped",
      merge.strip_title_debris("Advisory at https://example.com/a"),
      "Advisory at")
check("emoji-strip residue never leads a published title",
      merge._display_title("\U0001F5A5\uFE0F FreeRDP 3.32.0"), "FreeRDP 3.32.0")

_t_events = {
    "masto:old": {"id": "masto:old", "title": RAW,
                  "published_at": "2026-09-23T07:51:53Z",
                  "url": "https://freerdp.com/"},
    "masto:new": {"id": "masto:new", "title": CLEAN,
                  "published_at": "2026-10-17T12:35:58Z",
                  "url": "https://threataft.com/articles/freerdp-cluster"},
}
_t_story = {"id": "freerdp", "title": RAW, "cves": [], "n_sources": 1,
            "sources": ["freerdp.com"], "first_seen": "2026-09-23T07:51:53Z",
            "last_seen": "2026-10-17T12:35:58Z",
            "events": [{"event_id": "masto:old", "label": "original"},
                       {"event_id": "masto:new", "label": "update"}]}
check("raw founding title replaced by the newest clean event title",
      merge.preferred_title(_t_story, _t_events), CLEAN)
check("clean (analyst-set) title is never touched",
      merge.preferred_title(dict(_t_story, title="Analyst picked this"),
                            _t_events) is None, True)
check("no clean candidate -> debris and social framing stripped from the title",
      merge.preferred_title(
          dict(_t_story, events=[{"event_id": "masto:old"}]), _t_events),
      ("FreeRDP 3.32.0 This one is a huge feature and "
       "CVE release, update highly recommended! Check it out at"))
_social_newer = dict(_t_events,
                     **{"rss:later": {"id": "rss:later",
                                      "title": CLEAN,
                                      "published_at": "2026-10-18T10:00:00Z"}})
check("newest clean title wins across routes",
      merge.preferred_title(_t_story, _social_newer), CLEAN)

# 2026-11-14 audit Issue 5 / Rec 5 (owner decision 15b8072c02e6): a clean
# sentence can still be a social post rather than a headline. The Glow
# PixelLeak story was titled with the founding Reddit AMA invitation; a new
# clean outlet event must win, and an AMA-only story must fall back by
# stripping the invitation, NEVER by inventing a claim.
print("== social-commentary headline framing (2026-11-14 15b8072c02e6) ==")
_GLOW = ("Engineers Yoni Gottesman and Noam Kesten from Glow found PixelLeak, "
         "where AI coding agents pushed private data to public GitHub repos. "
         "AMA about the research and pretty much anything about agentic security.")
_GLOW_CLAIM = ("Engineers Yoni Gottesman and Noam Kesten from Glow found "
               "PixelLeak, where AI coding agents pushed private data to public "
               "GitHub repos")
_GLOW_OUTLET = ("Glow researchers find PixelLeak: AI coding agents exposed "
                "13,000 private images")
_s_events = {
    "rd:glow": {"id": "rd:glow", "title": _GLOW,
                 "published_at": "2026-11-11T14:23:16Z",
                 "url": "https://www.reddit.com/r/cybersecurity/comments/1xtj0qk"},
    "web:glow": {"id": "web:glow", "title": _GLOW_OUTLET,
                  "published_at": "2026-11-12T09:00:00Z",
                  "url": "https://outlet.example/pixelleak"},
}
check("AMA invitation is social framing", merge._social_promo_title(_GLOW), True)
check("ask-me-anything / pretty-much-anything is social framing",
      merge._social_promo_title("Ask me anything: pretty much anything about AI"),
      True)
check("audience-addressed question is social framing",
      merge._social_promo_title("We built this scanner. Any thoughts?"), True)
check("first-person promo is social framing",
      merge._social_promo_title("Our post explains the new CVE-2026-111380 fix"),
      True)
check("legitimate question-form outlet headline is NOT social framing",
      merge._social_promo_title(
          "What does the new CISA guidance mean for your incident response plan?"),
      False)
check("reader-addressed outlet question is NOT social framing",
      merge._social_promo_title(
          "How do you manage critical vulnerabilities when only the equipment "
          "manufacturer can patch them?"), False)
check("AMA story heals to the newest clean outlet title",
      merge.preferred_title(
          {"id": "glow", "title": _GLOW,
           "events": [{"event_id": "rd:glow"}, {"event_id": "web:glow"}]},
          _s_events), _GLOW_OUTLET)
check("AMA-only story falls back without adding claims",
      merge.preferred_title(
          {"id": "glow-only", "title": _GLOW,
           "events": [{"event_id": "rd:glow"}]}, _s_events), _GLOW_CLAIM)
check("framing strip keeps only the claim the post already made",
      merge._strip_social_promo_framing(_GLOW), _GLOW_CLAIM)

# 2026-11-06 audit Issue 4 / owner decision e34a2e86cded: a clean headline
# with no uppercase at all must be sentence-cased at mint AND on heal,
# while a title that already carries capitals (brands, sentence case) is
# NEVER rewritten.
print("== all-lowercase headline sentence-casing ==")
_LOW = "openssh on musl linux has been letting people into password-less accounts"
check("all-lowercase headline is sentence-cased",
      merge.sentence_case_lower_title(_LOW), _LOW.capitalize())
check("first ALPHABETIC character after a digit is capitalised",
      merge.sentence_case_lower_title("41 deceptive download sites"),
      "41 Deceptive download sites")
check("brand with capitals is untouched",
      merge.sentence_case_lower_title("macOS and miniOrange and iPhone fixes"),
      "macOS and miniOrange and iPhone fixes")
check("sentence-case headline is untouched",
      merge.sentence_case_lower_title("OpenSSH flaw patched"),
      "OpenSSH flaw patched")
check("display transform applies the rule",
      merge._display_title(_LOW), _LOW.capitalize())
check("heal path sentence-cases a clean lowercase title",
      merge.preferred_title({"id": "low", "title": _LOW, "events": []}, {}),
      _LOW.capitalize())

# 2026-12-13 audit Issue 2 / Rec 2 (owner decision 9fef6a6483c6): the
# masto_signal [:140] slice concatenated a toot headline with the linked
# article's opening sentence, publishing a 140-char title that restated its
# claim and ended mid-phrase ("... to its exploited"). Reject that shape
# and the >140 display cap; fall back to the clean linked title or keep the
# existing story title without inventing a claim.
print("== duplicated/truncated masto_signal headline gate ==")
_PAN_BAD = ("CISA flags exploited sign-in flaw in Palo Alto Networks "
            "firewall software CISA added a PAN-OS flaw in SAML sign-in "
            "handling to its exploited")
_PAN_GOOD = ("CISA flags exploited sign-in flaw in Palo Alto Networks "
             "firewall software")
_PAN_LONG_OK = ("Unit 42 detailed a coordinated credential-harvesting "
                "campaign targeting exposed VPN gateways across European "
                "energy providers")
check("masto_signal display cap is 140", merge.MASTO_SIGNAL_TITLE_CAP, 140)
check("malformed PAN-OS headline is rejected",
      (len(_PAN_BAD), merge._malformed_signal_title(_PAN_BAD),
       merge._concatenated_signal_title(_PAN_BAD)), (140, True, True))
check("corrected PAN-OS headline is stable",
      merge._malformed_signal_title(_PAN_GOOD), False)
check("long but legitimate single headline is accepted",
      (len(_PAN_LONG_OK) > 100, merge._malformed_signal_title(_PAN_LONG_OK)),
      (True, False))
check("headline over the 140-char display cap is rejected",
      merge._malformed_signal_title(_PAN_LONG_OK + " during the autumn"), True)
check("verbatim leading-clause repetition is rejected",
      merge._malformed_signal_title(
          "CISA warns of exploited flaws CISA warns of exploited flaws in "
          "firewall software"), True)
_PAN_EVENTS = {
    "masto:bad": {"id": "masto:bad", "title": _PAN_BAD,
                   "published_at": "2026-12-12T14:37:53Z",
                   "url": "https://secquill.com/articles/"
                          "cisa-flags-exploited-sign-in-flaw-in-palo-alto-"
                          "networks-firewall-software/"},
    "rss:clean": {"id": "rss:clean", "title": _PAN_GOOD,
                   "published_at": "2026-12-12T15:00:00Z",
                   "url": "https://secquill.com/articles/"
                          "cisa-flags-exploited-sign-in-flaw-in-palo-alto-"
                          "networks-firewall-software/"},
}
check("malformed story falls back to the clean linked-article title",
      merge.preferred_title(
          {"id": "pan", "title": _PAN_BAD,
           "events": [{"event_id": "masto:bad"},
                      {"event_id": "rss:clean"}]}, _PAN_EVENTS),
      _PAN_GOOD)
check("malformed story with no clean linked title is kept, not rewritten",
      merge.preferred_title(
          {"id": "pan", "title": _PAN_BAD,
           "events": [{"event_id": "masto:bad"}]}, _PAN_EVENTS) is None, True)
check("corrected clean story title is untouched",
      merge.preferred_title(
          {"id": "pan", "title": _PAN_GOOD,
           "events": [{"event_id": "rss:clean"}]}, _PAN_EVENTS) is None, True)
_G_DIR = tempfile.mkdtemp()
_G_CTI = os.path.join(_G_DIR, "cti")
os.makedirs(_G_CTI, exist_ok=True)
_G_STORIES = {"pan": {"id": "pan", "title": _PAN_BAD,
                       "events": [{"event_id": "rss:clean"}],
                       "sources": [], "cves": []}}
json.dump({"story_id": "pan", "title": _PAN_BAD, "references": []},
          open(os.path.join(_G_CTI, "pan.json"), "w"))
merge.heal_raw_titles(_G_STORIES, _PAN_EVENTS, stories_dir=_G_DIR,
                      cti_dir=_G_CTI)
check("retroactive heal fixes the malformed story and CTI case title",
      (_G_STORIES["pan"]["title"],
       json.load(open(os.path.join(_G_CTI, "pan.json")))["title"]),
      (_PAN_GOOD, _PAN_GOOD))

# the attach seam applies the rule (the FreeRDP story heals on its next
# event); the global events map is what _attach_event already uses elsewhere
_orig_events = globals().get("merge").events if hasattr(merge, "events") else None
merge.events = _t_events
merge.story_url_cache = {}
_attach_story = {"id": "freerdp", "title": RAW, "events": [], "sources": [],
                 "n_sources": 0, "cves": [],
                 "first_seen": "2026-09-23T07:51:53Z",
                 "last_seen": "2026-09-23T07:51:53Z"}
_attached = merge._attach_event("masto:new", dict(_t_events["masto:new"],
                                                  cves=[]), _attach_story)
check("attach refreshes a raw story title",
      (_attached, _attach_story["title"]), (True, CLEAN))
merge.events = _orig_events if _orig_events is not None else {}

# ── retroactive title heal (2026-10-19 owner decision ad4c5d039830,
# completing 6cb97b2fc92b). The 2026-10-18 rule ran only inside
# _attach_event, so a story that received no new event stayed raw forever
# (the Chrome 153 driver). heal_raw_titles() reconciles every live story —
# and its CTI record title — after scoring.
print("== retroactive title heal ==")
_h_dir = tempfile.mkdtemp()
_h_events = {
    "he:1": {"id": "he:1",
             "title": "A clean event headline about the FreeRDP release",
             "published_at": "2026-10-17T10:00:00Z"},
    "he:2": {"id": "he:2", "title": "raw # debris https:// example.com trunca",
             "published_at": "2026-10-18T10:00:00Z"},
}
_h_stories = {
    "healed": {"id": "healed", "title": "raw founding # toot https:// example.com",
               "events": [{"event_id": "he:1"}, {"event_id": "he:2"}],
               "sources": [], "cves": [], "last_seen": "2026-10-18T10:00:00Z"},
    "already-clean": {"id": "already-clean",
                      "title": "Analyst picked this headline",
                      "events": [{"event_id": "he:1"}],
                      "sources": [], "cves": []},
    "shell": {"id": "shell", "title": "raw # shell debris https:// x.y",
              "events": [], "merged_into": "healed"},
    "lowercase": {"id": "lowercase", "title": _LOW,
                  "events": [], "sources": [], "cves": []},
}
os.makedirs(os.path.join(_h_dir, "cti"), exist_ok=True)
json.dump({"story_id": "healed", "title": "raw # debris https:// x.y",
           "references": []},
          open(os.path.join(_h_dir, "cti", "healed.json"), "w"))
json.dump({"story_id": "already-clean", "title": "Analyst case title",
           "references": []},
          open(os.path.join(_h_dir, "cti", "already-clean.json"), "w"))
json.dump({"story_id": "lowercase", "title": _LOW,
           "references": []},
          open(os.path.join(_h_dir, "cti", "lowercase.json"), "w"))
_h_n, _h_c = merge.heal_raw_titles(_h_stories, _h_events, stories_dir=_h_dir,
                                   cti_dir=os.path.join(_h_dir, "cti"))
check("raw live story healed; clean title untouched",
      (_h_stories["healed"]["title"], _h_stories["already-clean"]["title"]),
      ("A clean event headline about the FreeRDP release",
       "Analyst picked this headline"))
check("merged redirect shell is not healed",
      _h_stories["shell"]["title"], "raw # shell debris https:// x.y")
check("heal counts stories and cti records", (_h_n, _h_c), (2, 2))
check("lowercase live story sentence-cased",
      _h_stories["lowercase"]["title"], _LOW.capitalize())
check("lowercase CTI case title sentence-cased",
      json.load(open(os.path.join(_h_dir, "cti", "lowercase.json")))["title"],
      _LOW.capitalize())
check("raw CTI record title healed to the story title",
      json.load(open(os.path.join(_h_dir, "cti", "healed.json")))["title"],
      "A clean event headline about the FreeRDP release")
check("clean CTI record title untouched",
      json.load(open(os.path.join(_h_dir, "cti", "already-clean.json")))["title"],
      "Analyst case title")
check("heal is idempotent (second pass heals nothing)",
      merge.heal_raw_titles(_h_stories, _h_events, stories_dir=_h_dir,
                            cti_dir=os.path.join(_h_dir, "cti")), (0, 0))

# Clean social framing must heal retroactively too — on the story and on the
# CTI case page that renders its title verbatim.
_sh_dir = tempfile.mkdtemp()
_sh_cti = os.path.join(_sh_dir, "cti")
os.makedirs(_sh_cti, exist_ok=True)
_sh_stories = {"social": {"id": "social", "title": _GLOW,
                            "events": [{"event_id": "web:glow"}],
                            "sources": [], "cves": []}}
json.dump({"story_id": "social", "title": _GLOW, "references": []},
          open(os.path.join(_sh_cti, "social.json"), "w"))
merge.heal_raw_titles(_sh_stories, _s_events, stories_dir=_sh_dir,
                      cti_dir=_sh_cti)
check("retroactive heal replaces a clean social title with the outlet title",
      _sh_stories["social"]["title"], _GLOW_OUTLET)
check("retroactive heal updates the CTI case title too",
      json.load(open(os.path.join(_sh_cti, "social.json")))["title"],
      _GLOW_OUTLET)

# ── CTI record absorption on merge (2026-10-21 audit Rec 2 / owner decision
# 0c60f8480897). A story merge used to leave TWO CTI records (two case pages)
# for one incident. Repointing the loser's story_id is unsafe (cti.load_records
# keys by story_id: the two records collapse, glob order decides), so the
# loser's record is absorbed into the canonical and ARCHIVED, never deleted.
print("== CTI record absorption on merge ==")


def _cti(sid, refs, **kw):
    rec = {"story_id": sid, "title": f"Case {sid}", "actors": [sid + "-actor"],
           "malware": [], "campaigns": [], "cves": ["CVE-2026-111943"],
           "victim_sectors": [], "geography": [],
           "attack": [{"id": "T1649", "tactic": "credential-access",
                       "name": "Steal or Forge Authentication Certificates"}],
           "references": list(refs), "updated_at": "2026-10-21T00:00:00Z",
           "detections": {"sigma": False, "yara": False}}
    rec.update(kw)
    return rec


with tempfile.TemporaryDirectory() as td:
    cd = os.path.join(td, "cti")
    os.makedirs(cd)
    json.dump(_cti("canon", ["https://a.example/1", "https://shared.example/x"]),
              open(os.path.join(cd, "canon.json"), "w"))
    json.dump(_cti("loser", ["https://shared.example/x", "https://b.example/2",
                             "https://c.example/3"]),
              open(os.path.join(cd, "loser.json"), "w"))
    log = []
    line = merge.absorb_cti_on_merge({}, "loser", "canon", cti_dir=cd, log=log)
    canon = json.load(open(os.path.join(cd, "canon.json")))
    check("absorb returns a log line", bool(line), True)
    check("absorb logs exactly one line", len(log), 1)
    check("canonical record keeps its identity",
          (canon["story_id"], canon["title"], canon["actors"]),
          ("canon", "Case canon", ["canon-actor"]))
    check("references unioned canonical-first, deduped by URL",
          json.dumps(canon["references"]),
          json.dumps(["https://a.example/1", "https://shared.example/x",
                      "https://b.example/2", "https://c.example/3"]))
    check("loser record no longer under cti/*.json",
          json.dumps(sorted(f[:-5] for f in os.listdir(cd)
                            if f.endswith(".json"))), '["canon"]')
    check("loser record ARCHIVED, not deleted (content preserved)",
          json.load(open(os.path.join(cd, ".archive", "loser.json")))["story_id"],
          "loser")
    # the exact hazard the card names: two records keyed to one story_id
    keys = {}
    for f in glob.glob(os.path.join(cd, "*.json")):
        r = json.load(open(f))
        keys.setdefault(r["story_id"], []).append(os.path.basename(f))
    check("no two records share a story_id after absorption",
          json.dumps([k for k, v in keys.items() if len(v) > 1]), "[]")

with tempfile.TemporaryDirectory() as td:
    cd = os.path.join(td, "cti")
    os.makedirs(cd)
    json.dump(_cti("loser", ["https://b.example/2"]),
              open(os.path.join(cd, "loser.json"), "w"))
    line = merge.absorb_cti_on_merge({}, "loser", "canon", cti_dir=cd)
    check("one-sided ownership is a no-op (never retires a live case page)",
          json.dumps([line, os.path.exists(os.path.join(cd, "loser.json")),
                      os.path.exists(os.path.join(cd, ".archive"))]),
          json.dumps([None, True, False]))
    check("no-record pair is a no-op",
          str(merge.absorb_cti_on_merge({}, "x", "y", cti_dir=cd)), "None")

# ── analysis absorption on merge (2026-11-17 audit Rec 6 / owner decision
# 3155cf42001d). The canonical's prose wins when it exists; the loser's file
# is archived outside analysis/*.md. When ONLY the loser is documented, its
# file is promoted to the canonical id and the canonical story's marker is
# updated, so no write-up is silently lost and no consumer globs the shell.
print("== analysis absorption on merge ==")

with tempfile.TemporaryDirectory() as td:
    ad = os.path.join(td, "analysis")
    os.makedirs(ad)
    open(os.path.join(ad, "canon.md"), "w").write("canonical write-up")
    open(os.path.join(ad, "loser.md"), "w").write("loser write-up")
    canon_marker = {"updated_at": "2026-11-17T09:00:00Z", "score": 7.1}
    stories = {"canon": {"analysis": dict(canon_marker)},
               "loser": {"analysis": {"updated_at": "2026-11-17T08:00:00Z",
                                       "score": 4.2}}}
    log = []
    line = merge.absorb_analysis_on_merge(stories, "loser", "canon",
                                          analysis_dir=ad, log=log)
    check("both documented: one log line", len(log), 1)
    check("both documented: log names the archive path",
          ".archive/" in line, True)
    check("canonical prose wins",
          open(os.path.join(ad, "canon.md")).read(), "canonical write-up")
    check("loser file no longer in analysis/*.md",
          os.path.exists(os.path.join(ad, "loser.md")), False)
    check("loser prose archived, not deleted",
          open(os.path.join(ad, ".archive", "loser.md")).read(), "loser write-up")
    check("live analysis glob has only the canonical",
          json.dumps(sorted(f[:-3] for f in os.listdir(ad)
                            if f.endswith(".md"))), '["canon"]')
    check("canonical marker unchanged by the loser's write-up",
          json.dumps(stories["canon"]["analysis"]), json.dumps(canon_marker))
    check("shell's analysis marker cleared",
          "analysis" in stories["loser"], False)
    open(os.path.join(ad, "loser.md"), "w").write("second loser write-up")
    merge.absorb_analysis_on_merge(
        {"loser": {"analysis": {}}, "canon": {}},
        "loser", "canon", analysis_dir=ad,
        archive_dir=os.path.join(ad, ".archive"))
    check("second loser archive does not overwrite history",
          open(os.path.join(ad, ".archive", "loser.md")).read(),
          "loser write-up")
    check("archived copy kept under a numbered name",
          open(os.path.join(ad, ".archive", "loser.1.md")).read(),
          "second loser write-up")

with tempfile.TemporaryDirectory() as td:
    ad = os.path.join(td, "analysis")
    os.makedirs(ad)
    open(os.path.join(ad, "loser.md"), "w").write("only the loser wrote this")
    loser_marker = {"updated_at": "2026-11-17T08:00:00Z", "score": 4.2,
                    "depth_floor_waived": True}
    stories = {"canon": {}, "loser": {"analysis": dict(loser_marker)}}
    merge.absorb_analysis_on_merge(stories, "loser", "canon", analysis_dir=ad)
    check("loser-only: promoted file is live under the canonical id",
          open(os.path.join(ad, "canon.md")).read(),
          "only the loser wrote this")
    check("loser-only: no live file for the shell",
          os.path.exists(os.path.join(ad, "loser.md")), False)
    check("loser-only: canonical marker is the loser's marker",
          json.dumps(stories["canon"].get("analysis")),
          json.dumps(loser_marker))
    check("loser-only: shell marker cleared",
          "analysis" in stories["loser"], False)

with tempfile.TemporaryDirectory() as td:
    ad = os.path.join(td, "analysis")
    os.makedirs(ad)
    check("undocumented pair is a no-op",
          str(merge.absorb_analysis_on_merge({}, "x", "y", analysis_dir=ad)),
          "None")

# --- merge losers are cold redirect shells (decision 92a620349a94) -----------
# A merged shell must not keep the score/breakdown it earned before it was
# emptied: any consumer that reads score without checking merged_into would
# see a hot story with zero events.
canon_story = story("canon-live", "ArcticRAT campaign", n_events=2)
canon_story["score"] = 6.4
canon_story["score_breakdown"] = {"recency": 1.0, "severity": 2.0}
loser_story = story("loser-shell", "ArcticRAT re-report")
loser_story["events"] = [{"event_id": "loser-e0", "label": "original"}]
loser_story["score"] = 2.6
loser_story["score_breakdown"] = {"recency": 0.8, "severity": 1.8}
merge_log = []
merge_story({"canon-live": canon_story, "loser-shell": loser_story},
            "loser-shell", "canon-live", merge_log)
check("merged shell keeps its redirect and empty events",
      (loser_story.get("merged_into"), loser_story["events"]), ("canon-live", []))
check("merged shell score is zero", loser_story["score"], 0.0)
check("merged shell breakdown is empty",
      json.dumps(loser_story["score_breakdown"]), "{}")
check("canonical keeps its own score", canon_story["score"], 6.4)
check("canonical keeps its own breakdown",
      json.dumps(canon_story["score_breakdown"]),
      json.dumps({"recency": 1.0, "severity": 2.0}))
check("canonical absorbed the loser's event refs",
      len(canon_story["events"]), 3)

# --- emit_needs retry floor (2026-11-30 owner decision 813337214ed0) --------
# Option (b): a story the analysis gate already rejected is re-queued with the
# floor stated explicitly (900 chars / three paragraphs), and a shorter
# second attempt is refused by the depth-floor rescue (prose_lint keeps the
# longest attempt).
with tempfile.TemporaryDirectory() as td:
    merge.NEEDS = os.path.join(td, "needs-analysis.json")
    merge.ANALYSIS_DIR = os.path.join(td, "analysis")
    rejects = os.path.join(merge.ANALYSIS_DIR, ".rejects")
    os.makedirs(rejects)
    open(os.path.join(rejects, "retry-story-20261130T120000.md"), "w").write(
        "Analyst note based on event content. Watch for updates.")
    saved_events = merge.events
    merge.events = {"ev:1": {"id": "ev:1",
                              "published_at": "2099-01-01T00:00:00Z"}}
    retried = {"id": "retry-story", "score": 6.0,
               "events": [{"event_id": "ev:1"}]}
    fresh = {"id": "fresh-story", "score": 6.0,
             "events": [{"event_id": "ev:1"}]}
    n = merge.emit_needs({"retry-story": retried, "fresh-story": fresh})
    payload = json.load(open(merge.NEEDS))
    merge.events = saved_events
    check("both hot stories queued on genuine new material", n, 2)
    floor = payload.get("retry_floor") or {}
    check("re-queued story carries the retry floor",
          json.dumps(floor.get("slugs")), json.dumps(["retry-story"]))
    check("retry instruction states 900 characters and three paragraphs",
          ("900" in (floor.get("instruction") or "")
           and "three paragraphs" in (floor.get("instruction") or "")), True)
    check("a first-attempt story is not given a retry instruction",
          "fresh-story" in (floor.get("slugs") or []), False)

# --- no retry floor key when nothing is being retried -----------------------
with tempfile.TemporaryDirectory() as td:
    merge.NEEDS = os.path.join(td, "needs-analysis.json")
    merge.ANALYSIS_DIR = os.path.join(td, "analysis")
    os.makedirs(merge.ANALYSIS_DIR)
    n = merge.emit_needs({"one-shot": {"id": "one-shot", "score": 6.0,
                                       "events": []}})
    payload = json.load(open(merge.NEEDS))
    check("no retry_floor key on a clean queue",
          (n, "retry_floor" in payload), (1, False))

# --- entity-confirmed campaign merges move into the hourly (16a609e24bf1)
with tempfile.TemporaryDirectory() as td:
    path = os.path.join(td, "confirmed.json")
    with open(path, "w") as fh:
        json.dump({"merges": [{
            "from": "fixture-wfx", "into": "fixture-ga",
            "campaign": "ghostaction", "reason": "test"}]}, fh)
    conf_stories = {
        "fixture-ga": {"id": "fixture-ga",
                        "title": "GhostAction Supply Chain Campaign Returns",
                        "events": [{"event_id": "e1"}], "sources": ["a.example"],
                        "n_sources": 1, "cves": [], "score": 4.2,
                        "first_seen": "2026-09-25T13:00:00Z",
                        "last_seen": "2026-10-24T10:00:00Z"},
        "fixture-wfx": {"id": "fixture-wfx",
                         "title": "wfx-loot: A CI Secret Stealer Pushed With Stolen GitHub Credentials",
                         "events": [{"event_id": "e2"}], "sources": ["b.example"],
                         "n_sources": 1, "cves": [], "score": 2.5,
                         "first_seen": "2026-10-24T14:45:42Z",
                         "last_seen": "2026-10-24T14:45:42Z"},
    }
    log = []
    merge.sweep_confirmed_campaign_merges(
        conf_stories, path=path, stories_dir=td, events={},
        reddit_posts=[], log=log)
    check("confirmed campaign row merged in the hourly",
          [x for x in log if x.startswith("merge ")],
          ["merge fixture-wfx -> fixture-ga"])
    check("loser keeps its URL as a zero-score redirect shell",
          (conf_stories["fixture-wfx"]["merged_into"],
           conf_stories["fixture-wfx"]["events"],
           conf_stories["fixture-wfx"]["score"]),
          ("fixture-ga", [], 0.0))
    check("canonical keeps its own identity and both events",
          (conf_stories["fixture-ga"]["id"],
           len(conf_stories["fixture-ga"]["events"])),
          ("fixture-ga", 2))
    second = []
    merge.sweep_confirmed_campaign_merges(
        conf_stories, path=path, stories_dir=td, events={},
        reddit_posts=[], log=second)
    check("the hourly sweep is idempotent", second, [])

print()
if failures:
    print(f"FAILED: {len(failures)}: {failures}")
    sys.exit(1)
print("ALL PASS")
