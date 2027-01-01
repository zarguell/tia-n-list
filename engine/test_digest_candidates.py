#!/usr/bin/env python3
"""digest_candidates freshness contract suite — "what's actually new?" (2026-08-14).

The user's complaint: the daily digest headlined "winsock added to the KEV"
three days after CISA actually listed the CVE — it read like catching up with
old news. The brief treated every article's publish date as a fresh
development, so recap articles about an older KEV add kept a story "EVOLVED"
forever.

This suite pins the contracts that fix that:

  1. a recap article (KEV mention, published >= 2 days after the CVE's
     dateAdded) is NOT a development — it cannot re-evolve a story or extend
     its newest-development date;
  2. a KEV add itself IS a development (a CVE listed today evolves the story
     even when every article is older);
  3. a late article with NO KEV mention on a KEV-anchored story is still a
     genuine development (recap classification requires the KEV signal);
  4. non-KEV stories evolve on any new event (no KEV anchor to collapse to);
  5. day-of/next-day KEV reporting is genuine (RECAP_DAYS floor);
  6. the analysis churn marker alone never evolves a story (it is substance,
     not a development);
  7. stale stories are flagged CATCH-UP (newest development >= 2 days old);
  8. merged-away shells stay excluded; coverage resolves through merged_into.

Run: python3 engine/test_digest_candidates.py   (exit 0 = pass)
Wired into CI (site-deploy.yml) and run_engine.sh.
"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import digest_candidates as dc  # noqa: E402

TODAY = "2026-08-14"
KEV_CVE = "CVE-2026-68820"  # Windows AFD for WinSock (the real case)


def write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        json.dump(obj, fh)


class Fixture:
    def __init__(self, kev_added=None):
        self.tmp = tempfile.TemporaryDirectory(prefix="tia-dc-")
        self.stories = os.path.join(self.tmp.name, "stories")
        self.events = os.path.join(self.tmp.name, "events")
        self.digests = os.path.join(self.tmp.name, "digests")
        self.kev = os.path.join(self.tmp.name, "kev")
        if kev_added:
            write_json(os.path.join(self.kev, "index.json"),
                       {"cves": [{"cve_id": KEV_CVE, "kev_date_added": kev_added}]})

    def event(self, eid, published, title, content="", translated_from=None):
        ev = {"id": eid, "published_at": published, "title": title,
              "content_md": content, "kind": "update", "source": "example.com"}
        if translated_from:
            ev["translated_from"] = translated_from
        write_json(os.path.join(self.events, eid + ".json"), ev)
        return {"event_id": eid, "label": "update"}

    def story(self, slug, evs, cves=None, score=5.5, analysis_at=None, merged_into=None,
              n_sources=3):
        s = {"id": slug, "title": slug.replace("-", " ").title(), "cves": cves or [],
             "n_sources": n_sources, "score": score, "events": evs}
        if analysis_at:
            s["analysis"] = {"updated_at": analysis_at, "score": score}
        if merged_into:
            s["merged_into"] = merged_into
        write_json(os.path.join(self.stories, slug + ".json"), s)
        return s

    def digest(self, date, slugs, overrides=None):
        payload = {"date": date, "stories": slugs}
        if overrides:
            payload["overrides"] = overrides
        write_json(os.path.join(self.digests, date + ".json"), payload)

    def compute(self):
        dates = dc.digest_dates(self.digests)
        last_digest = [d for d in dates if d < TODAY][-1]
        since = dc.parse_utc(last_digest + "T00:00:00Z")
        recent_cutoff = dates[-dc.COVERAGE_WINDOW] if len(dates) >= dc.COVERAGE_WINDOW else dates[0]
        stories = dc.load_stories(self.stories)
        events = dc.load_events(self.events)
        kev_map = dc.kev_date_map(self.kev)

        def canonical(slug, seen=None):
            seen = seen or set()
            if slug in seen or slug not in stories:
                return slug
            seen.add(slug)
            target = stories[slug].get("merged_into")
            return canonical(target, seen) if target else slug

        coverage = dc.load_coverage(stories, canonical, self.digests)
        rows = dc.build_rows(stories, events, kev_map, coverage, canonical,
                             since, recent_cutoff, TODAY, last_digest)
        return {r["slug"]: r for r in rows}, coverage

    def close(self):
        self.tmp.cleanup()


def row(fx, slug):
    rows, _ = fx.compute()
    assert slug in rows, f"{slug} missing from rows: {list(rows)}"
    return rows[slug]


def test_recap_does_not_evolve_or_extend_freshness():
    """The AFD/WinSock regression: KEV added 3 days ago, one recap article
    published yesterday -> story must NOT be evolved and MUST be CATCH-UP."""
    fx = Fixture(kev_added="2026-08-11")
    fx.digest("2026-08-12", ["afd"])
    fx.digest("2026-08-13", ["afd"])  # covered yesterday
    evs = [
        fx.event("e1", "2026-08-11T17:55:59Z", "Job Offer Becomes a Zero-Day Attack"),
        fx.event("e2", "2026-08-12T15:38:08Z", "Lazarus hackers exploited Windows zero-day"),
        fx.event("e3", "2026-08-13T11:08:27Z", "CISA Adds Actively Exploited Windows WinSock Vulnerability to KEV Catalog",
                 content="added to the Known Exploited Vulnerabilities catalog"),
    ]
    fx.story("afd", evs, cves=[KEV_CVE])
    r = row(fx, "afd")
    assert r["evolved"] is False, "recap article must not evolve a story"
    assert r["new_events_since"] == 0, "recap must not count as a new event"
    assert r["newest_development_at"] == "2026-08-12", \
        f"recap must not extend newest development (got {r['newest_development_at']})"
    assert r["stale_days"] == 2
    assert r["catchup"] is True, "3-day-old development must be CATCH-UP"
    assert r["kev_added"] == "2026-08-11"
    assert r["tag"] == "UPDATE"
    fx.close()


def test_kev_add_today_is_a_development():
    """Same story, but CISA lists the CVE today: the add itself evolves it."""
    fx = Fixture(kev_added=TODAY)
    fx.digest("2026-08-12", ["afd"])
    fx.digest("2026-08-13", ["afd"])
    evs = [
        fx.event("e1", "2026-08-11T17:55:59Z", "Job Offer Becomes a Zero-Day Attack"),
        fx.event("e2", "2026-08-12T15:38:08Z", "Lazarus hackers exploited Windows zero-day"),
    ]
    fx.story("afd", evs, cves=[KEV_CVE])
    r = row(fx, "afd")
    assert r["evolved"] is True, "a KEV add since the boundary is a development"
    assert r["new_events_since"] == 1
    assert r["newest_development_at"] == TODAY
    assert r["stale_days"] == 0
    assert r["catchup"] is False
    fx.close()


def test_late_article_without_kev_mention_is_genuine():
    """Recap classification requires the KEV signal: a late non-KEV article on a
    KEV-anchored story is still a development."""
    fx = Fixture(kev_added="2026-08-11")
    fx.digest("2026-08-13", ["afd"])
    evs = [
        fx.event("e1", "2026-08-11T17:55:59Z", "Job Offer Becomes a Zero-Day Attack"),
        fx.event("e2", "2026-08-13T09:00:00Z", "Exploit chain expands to new targets"),
    ]
    fx.story("afd", evs, cves=[KEV_CVE])
    r = row(fx, "afd")
    assert r["evolved"] is True, "late non-KEV article is a genuine development"
    assert r["new_events_since"] == 1
    assert r["newest_development_at"] == "2026-08-13"
    assert r["catchup"] is False
    fx.close()


def test_non_kev_story_evolves_on_any_new_event():
    fx = Fixture()
    fx.digest("2026-08-13", ["breach"])
    evs = [
        fx.event("e1", "2026-08-11T10:00:00Z", "Breach disclosed"),
        fx.event("e2", "2026-08-13T10:00:00Z", "More victims named"),
    ]
    fx.story("breach", evs, cves=["CVE-2026-99999"])
    r = row(fx, "breach")
    assert r["evolved"] is True
    assert r["kev_added"] is None
    assert r["catchup"] is False
    assert r["stale_days"] == 1
    fx.close()


def test_day_of_kev_reporting_is_genuine():
    """An article the same day as the add (RECAP_DAYS floor) is a real report,
    not a recap — even with the KEV mention."""
    fx = Fixture(kev_added="2026-08-11")
    fx.digest("2026-08-10", ["afd"])
    evs = [
        fx.event("e1", "2026-08-11T18:00:00Z", "CISA adds WinSock flaw to KEV Catalog"),
    ]
    fx.story("afd", evs, cves=[KEV_CVE])
    r = row(fx, "afd")
    assert r["evolved"] is True, "day-of KEV reporting is a genuine development"
    assert r["newest_development_at"] == "2026-08-11"
    fx.close()


def test_analysis_churn_does_not_evolve():
    """A fresh analysis marker with no new event is substance, not a delta."""
    fx = Fixture()
    fx.digest("2026-08-13", ["story"])
    evs = [fx.event("e1", "2026-08-11T10:00:00Z", "Original report")]
    fx.story("story", evs, analysis_at="2026-08-14T09:00:00Z")
    r = row(fx, "story")
    assert r["evolved"] is False, "analysis churn alone must not evolve a story"
    assert r["has_analysis"] is True
    assert r["analysis_at"] == TODAY
    fx.close()


def test_eventless_story_is_safe():
    fx = Fixture()
    fx.digest("2026-08-13", [])
    fx.story("quiet", [], cves=[KEV_CVE], score=4.0)
    r = row(fx, "quiet")
    assert r["newest_development_at"] is None
    assert r["stale_days"] is None
    assert r["catchup"] is False
    assert r["evolved"] is False
    fx.close()


def test_merged_shells_excluded_and_coverage_resolves():
    fx = Fixture()
    fx.digest("2026-08-13", ["old-shell"])  # digest linked the pre-merge shell
    fx.story("old-shell", [], merged_into="canonical")
    fx.story("canonical", [fx.event("e1", "2026-08-12T10:00:00Z", "Canonical report")])
    rows, coverage = fx.compute()
    assert "old-shell" not in rows, "redirect shells are never digest candidates"
    assert coverage["canonical"] == "2026-08-13", \
        "coverage of a shell must credit the canonical story"
    fx.close()


def test_bench_flags_and_slate_exclusion():
    """Editorial-agency bench (2026-08-24): stories outside the slate carry
    deterministic weirdness flags; slate members never appear on the bench."""
    fx = Fixture()
    fx.digest("2026-08-13", [])
    # burst: many outlets, no development since the boundary, never covered
    burst = fx.story("burst-story", [fx.event("e1", "2026-08-10T10:00:00Z", "Burst")],
                     score=2.0, n_sources=6)
    # regional: translated (non-English origin) event
    regional = fx.story("regional-story",
                        [fx.event("e2", "2026-08-10T11:00:00Z", "Regional",
                                  translated_from="de")], score=1.5, n_sources=2)
    # cve-rich + near-gate
    fx.story("cve-rich", [fx.event("e3", "2026-08-10T12:00:00Z", "Cluster")],
             cves=["CVE-2026-10001", "CVE-2026-10002", "CVE-2026-10003"], score=2.5)
    # slate member (evolved) must NOT bench; sub-floor noise must not bench;
    # emptied ghost stories (drops landed) must not bench
    fx.story("evolved-story", [fx.event("e4", "2026-08-14T09:00:00Z", "Fresh")], score=4.0)
    fx.story("noise", [fx.event("e5", "2026-08-10T10:00:00Z", "Noise")], score=0.5)
    fx.story("ghost", [], score=2.5)

    rows_list, _ = fx.compute()
    rows_list = list(rows_list.values())
    stories = dc.load_stories(fx.stories)
    events = dc.load_events(fx.events)
    slate = {r["slug"] for r in rows_list if r["evolved"] or
             (r["hot"] and not r["covered_recently"])}
    bench = dc.build_bench(rows_list, slate, stories, events)
    byslug = {b["slug"]: b for b in bench}
    assert "burst-story" in byslug and "burst" in byslug["burst-story"]["flags"]
    assert "regional-story" in byslug and "regional" in byslug["regional-story"]["flags"]
    assert "cve-rich" in byslug and "cve-rich" in byslug["cve-rich"]["flags"] \
        and "near-gate" in byslug["cve-rich"]["flags"]
    assert "evolved-story" not in byslug, "slate members never bench"
    assert "noise" not in byslug, "sub-floor stories never bench"
    assert "ghost" not in byslug, "eventless ghost stories never bench"
    # flag count then score ordering
    assert bench == sorted(bench, key=lambda b: (-len(b["flags"]), -b["score"]))
    fx.close()


def test_demote_streak_and_promote_pool():
    """2026-10-31 audit Issue 1: the promote/wildcard channel was dead for 18
    digests while the same slugs were demoted 4-6 times each. Codify the
    streak: an adjudicated repeat-demoted story no longer consumes a bench
    slot, and the brief gets an affirmative PROMOTE POOL of sub-gate slate
    stories that DO carry a genuine new development."""
    fx = Fixture()
    fx.digest("2026-08-11", [])
    fx.digest("2026-08-12", [], overrides=[
        {"slug": "repeat-demoted", "action": "demote", "why": "no delta"}])
    fx.digest("2026-08-13", [], overrides=[
        {"slug": "repeat-demoted", "action": "demote", "why": "no delta"}])
    # adjudicated stale story: old events, burst flag, would otherwise bench
    fx.story("repeat-demoted",
             [fx.event("e1", "2026-08-10T10:00:00Z", "Old burst")],
             score=2.5, n_sources=6)
    # fresh under-ranked story with a genuine development after the boundary
    fx.story("push-me",
             [fx.event("e2", "2026-08-14T09:00:00Z", "Fresh development")],
             score=2.5)
    rows, _ = fx.compute()
    rows = list(rows.values())
    streaks = dc.load_demote_streaks(fx.digests)
    assert streaks.get("repeat-demoted") == 2, streaks
    assert rows and r_by(rows, "repeat-demoted")["evolved"] is False
    assert r_by(rows, "push-me")["evolved"] is True
    slate = {r["slug"] for r in rows
             if r["evolved"] or (r["hot"] and not r["covered_recently"])}
    stories = dc.load_stories(fx.stories)
    events = dc.load_events(fx.events)
    bench = dc.build_bench(rows, slate, stories, events, demote_streaks=streaks)
    assert "repeat-demoted" not in {b["slug"] for b in bench}, \
        "repeat-demoted stale stories must not re-consume a bench slot"
    pool = dc.build_promote_pool(rows, slate, demote_streaks=streaks)
    assert [r["slug"] for r in pool] == ["push-me"], pool
    assert pool[0]["score"] < dc.ANALYSIS_GATE
    fx.close()


def r_by(rows, slug):
    return [r for r in rows if r["slug"] == slug][0]


def test_never_covered_decayed_story_lands_on_uncovered_slate():
    """Regression (2026-10-13 owner decision 38f1c57703dd — the MCP Python
    SDK OAuth story the Oct 5-11 digests missed): a never-covered story
    whose development is 9 days stale and whose score decayed to ~3.0
    (below the 3.3 hot gate) must still appear on the uncovered slate.
    The never-covered add is capped top-UNCOVERED_NEVER_MAX by score,
    eventless ghosts never fill it, and hot-but-covered-recently stays out."""
    fx = Fixture()
    fx.digest("2026-08-13", ["covered-story"])   # prior digest exists
    evs = [fx.event("e1", "2026-08-05T10:00:00Z",
                    "MCP Python SDK OAuth flaw lets malicious servers steal tokens")]
    fx.story("mcp-python-sdk-oauth", evs, score=3.0)   # never covered, decayed
    # hot but covered in the last window: NOT uncovered
    fx.story("covered-story", [fx.event("e2", "2026-08-13T09:00:00Z", "Fresh")],
             score=5.0)
    # eventless ghost, never covered, score that would otherwise top the cap
    fx.story("ghost", [], score=2.0)
    # 12 more never-covered stories below the hot gate -> cap must bite
    for i in range(12):
        fx.story(f"never-{i:02d}",
                 [fx.event(f"e3-{i}", f"2026-08-05T11:{i:02d}:00Z", f"Story {i}")],
                 score=round(0.5 + i * 0.1, 2))
    rows, _ = fx.compute()
    by_score = sorted(rows.values(), key=lambda r: -r["score"])
    unc = dc.select_uncovered(by_score)
    slugs = {r["slug"] for r in unc}
    assert "mcp-python-sdk-oauth" in slugs, \
        "decayed, stale, never-covered story must appear on the slate"
    assert "covered-story" not in slugs, \
        "hot but covered-recently is not uncovered"
    assert "ghost" not in slugs, \
        "eventless ghosts never fill the never-covered cap"
    never_on = [s for s in slugs
                if s.startswith("never-") or s == "mcp-python-sdk-oauth"]
    assert len(never_on) == dc.UNCOVERED_NEVER_MAX, \
        f"never-covered add capped top-{dc.UNCOVERED_NEVER_MAX} by score, got {len(never_on)}"
    assert "mcp-python-sdk-oauth" in never_on, "top-scored never-covered stays in the cap"
    r = rows["mcp-python-sdk-oauth"]
    assert r["stale_days"] == 9 and r["catchup"] is True and r["hot"] is False, \
        "fixture really is the 9-day-stale ~3.0 decayed class"
    fx.close()


def test_rd_stub_does_not_set_the_feed_baseline():
    """2026-10-18 decision 64afd59af45e (audit Issue 1): an `rd:` Reddit
    link-post stub is a SOCIAL route and must not count as the newest FEED
    event. Dated today, a stub otherwise lifts the social-revive baseline
    past the 3-day gap and lets a stale Mastodon echo re-develop a cold
    story (the Cisco SD-WAN revival class the gap exists to stop)."""
    fx = Fixture()
    fx.digest("2026-08-12", ["cold"])
    fx.digest("2026-08-13", ["cold"])
    evs = [
        fx.event("rss:old", "2026-05-01T10:00:00Z",
                 "Zephyrquill spyware infected 4,100 payment kiosks"),
        fx.event("masto:echo", "2026-08-13T09:00:00Z",
                 "Retail kiosks still compromised three months later"),
        fx.event("rd:t3_new", "2026-08-14T08:00:00Z",
                 "Zephyrquill spyware infected 4,100 payment kiosks, "
                 "report says"),
    ]
    fx.story("cold", evs, cves=["CVE-2026-77777"])
    r = row(fx, "cold")
    assert r["newest_development_at"] == "2026-05-01", \
        ("the rd: stub and the gated social echo must not extend the "
         f"development clock (got {r['newest_development_at']})")
    assert r["evolved"] is False, \
        "a cold story is not re-developed by an rd: stub or a stale social echo"
    assert r["catchup"] is True
    assert r["n_events"] == 3, "rd: events stay in the store/display"
    fx.close()


def test_not_coverable_marker_matches_missing_analysis():
    """2026-11-30 audit Issue 3 + Rec 3 (owner decision d3a40fb6c5d1 option
    'mark-not'): every row the analysis gate will not ship stays on the slate
    but is tagged `not_coverable: true`; rows WITH an analysis are not."""
    fx = Fixture()
    fx.digest("2026-08-13", [])
    fx.story("has-analysis",
             [fx.event("e1", "2026-08-14T09:00:00Z", "Fresh with analysis")],
             score=5.5, analysis_at="2026-08-14T10:00:00Z")
    fx.story("no-analysis",
             [fx.event("e2", "2026-08-14T09:30:00Z", "Fresh without analysis")],
             score=5.5)
    rows, _ = fx.compute()
    assert rows["has-analysis"]["has_analysis"] is True
    assert rows["has-analysis"]["not_coverable"] is False
    assert rows["no-analysis"]["has_analysis"] is False
    assert rows["no-analysis"]["not_coverable"] is True, \
        "the marker is written for exactly the has_analysis:false rows"
    # the marker rides the row into the JSON payload sections verbatim
    assert all(r["not_coverable"] is False
               for r in rows.values() if r["has_analysis"])
    fx.close()


def test_override_budget_excludes_not_coverable_rows():
    """The digest agent gets one verdict slot per COVERABLE slate entry: a
    story with no shipped analysis is excluded from the override budget (it
    would otherwise cost the agent a demote override for a judgement the gate
    already made)."""
    fx = Fixture()
    fx.digest("2026-08-13", [])
    fx.story("coverable",
             [fx.event("e1", "2026-08-14T09:00:00Z", "Fresh, analysed")],
             score=5.5, analysis_at="2026-08-14T10:00:00Z")
    fx.story("not-coverable",
             [fx.event("e2", "2026-08-14T09:30:00Z", "Fresh, unanalysed")],
             score=5.5)
    rows, _ = fx.compute()
    rows = list(rows.values())
    slate = {r["slug"] for r in rows if r["evolved"]}
    assert slate == {"coverable", "not-coverable"}, slate
    budget = dc.override_budget(rows, slate)
    assert budget["slate"] == 2, budget
    assert budget["coverable"] == 1, budget
    assert budget["not_coverable"] == 1, budget
    assert budget["not_coverable_slugs"] == ["not-coverable"], budget
    assert "not-coverable" not in {
        r["slug"] for r in rows if not r["not_coverable"]}, \
        "the budget counts exclude every not-coverable row"
    fx.close()


def test_duplicate_slate_pairs_flags_alias_pair():
    """The digest brief must show alias-named duplicates on the slate so the
    agent publishes ONE story (2026-11-16 audit Issue 4 / Rec 7, decision
    16a609e24bf1). Never merges: that is the hourly's confirmed-merge path."""
    from datetime import datetime, timezone
    stories = {
        "ga": {"id": "ga",
                "title": "GhostAction Supply Chain Campaign Returns",
                "events": [{"event_id": "e1"}], "cves": [],
                "first_seen": "2026-10-07T13:00:00Z",
                "last_seen": "2026-11-13T12:00:00Z"},
        "wfx": {"id": "wfx",
                 "title": "wfx-loot: A CI Secret Stealer Pushed With Stolen GitHub Credentials",
                 "events": [{"event_id": "e2"}], "cves": [],
                 "first_seen": "2026-11-13T14:45:42Z",
                 "last_seen": "2026-11-13T14:45:42Z"},
        "off-slate": {"id": "off-slate", "title": "GhostAction unrelated",
                       "events": [{"event_id": "e3"}], "cves": [],
                       "first_seen": "2026-11-13T15:00:00Z",
                       "last_seen": "2026-11-13T15:00:00Z"},
    }
    rows = [{"slug": sid, "newest_development_at": s["last_seen"]}
            for sid, s in stories.items()]
    pairs = dc.duplicate_slate_pairs(
        rows, stories, {"ga", "wfx"},
        now=datetime(2026, 11, 16, 12, tzinfo=timezone.utc), events={})
    assert len(pairs) == 1, pairs
    assert frozenset((pairs[0]["a"], pairs[0]["b"])) == {"ga", "wfx"}
    assert pairs[0]["shared_campaigns"] == ["ghostaction"], pairs[0]
    assert dc.duplicate_slate_pairs(
        rows, stories, {"ga"},
        now=datetime(2026, 11, 16, 12, tzinfo=timezone.utc),
        events={}) == []


def main():
    tests = [v for k, v in sorted(globals().items())
             if k.startswith("test_") and callable(v)]
    for t in tests:
        t()
        print(f"PASS {t.__name__}")
    print(f"\n{len(tests)} checks passed")


def test_promote_pool_entity_gate_stage_warn():
    """2026-11-20 audit Rec 3 / decision 98c133f7c89e: the pool handed the
    digest eight items it rejected for naming no victim/CVE/actor/vector.
    Pin those eight (text from that day's digest/story store) as entity-free
    and the SBC Medical 8-K promote as the grounded one. The gate ships in
    stage=warn: it logs the eight but keeps the pool unchanged; stage=hard
    keeps only the grounded candidate."""
    def ev(eid, text, source):
        return {"id": eid, "published_at": "2026-11-20T12:00:00Z",
                "title": text[:100], "content_md": text, "source": source,
                "url": f"https://{source}/{eid}"}

    # (slug, older event text, newest event text, source)
    fixtures = [
        ("device-code-phishing-resurges-in-november-through-fake-sharepoin",
         "A real GitHub approval page can still grant access to an unintended "
         "client. # OAuth # MicrosoftSecurityResearch via techiesjournal.com",
         "Hackers Use Legitimate Microsoft Login Pages to Steal OAuth Tokens "
         "and Hijack Microsoft 365 Accounts. OAuth tokens to the attacker. "
         "via GBHackers", "gbhackers.com"),
        ("fbi-posed-as-ransomware-gang-and-fake-victim-in-sting-against-da",
         "To Catch a Ransomware Scammer, FBI Posed as Both Victim and Attacker "
         "via 404media.co",
         "FBI impersonated a ransomware gang and a company that appeared to "
         "be infected. No target, charge or victim named.", "404media.co"),
        ("java2shell",
         "OpenJDK fixed CVE-2026-114938 (Java4Shell) on 17 Nov. A malformed "
         "Base64 string can make the x86-64 decoder write past the end.",
         "New. Palo Alto says a 9.2 is moderate-severity. CVE-2026-114938 "
         "Portfolio Status: Impact of Java Vulnerabilities. Probing tallies "
         "only, no successful intrusions.", "security.paloaltonetworks.com"),
        ("major-african-stock-exchange-targeted-in-ai-assisted-attack",
         'A 41-module PowerShell toolkit tested credentials and API keys '
         "against the exchange's investment systems.",
         "AI-Assisted Hackers Deploy 41 PowerShell Scripts to Steal "
         "Credentials From African Stock Exchange. Victim and operator "
         "unnamed, no confirmed breach.", "security.com"),
        ("north-korea-linked-hackers-hide-overlord-rat-server-addresses-in",
         "Security researchers identified a new malware campaign by group "
         "UAT-12643 deploying the Overlord remote access trojan.",
         "Cisco Talos warns malware is hiding its control server addresses "
         "on public blockchains. The already-covered dead-drop, no new "
         "victims or indicators.",
         "cisco.com"),
        ("spying-on-governments-with-zero-lines-of-malware-a-custom-softet",
         "Spying on Governments with Zero Lines of Malware: A Custom "
         "SoftEther Bridge in Webworm's Toolkit.",
         "Rapid7: Spying on Governments with Zero Lines of Malware: A Custom "
         "SoftEther Bridge. Single-vendor custom-build note, no victim set "
         "or CVE.", "rapid7.com"),
        ("usda-grapples-with-security-breach-as-it-staff-take-multiple-sys",
         "A cybersecurity incident disrupted USDA payment tools and staff "
         "access to loan and aid information.",
         "USDA suffers outage after reported cybersecurity incident. No "
         "attacker, vector or exfiltration confirmation.", "syracuse.com"),
        ("august-2026-infostealer-trend-report",
         "October 2026 Infostealer Trend Report. Distribution channels and "
         "detections summarised by ASEC.",
         "October 2026 Infostealer Trend Report - ASEC. Vendor trend rollup "
         "with no single attributed campaign or IOC set.",
         "malware.news"),
    ]
    sbc = "hackers-steal-data-of-1-6-million-sbc-medical-group-customers"
    stories, events, rows = {}, {}, []
    for slug, old_text, new_text, source in fixtures:
        old = ev("old-" + slug[:12], old_text, "archive.example.com")
        new = ev("new-" + slug[:12], new_text, source)
        events[old["id"]], events[new["id"]] = old, new
        stories[slug] = {"id": slug, "events": [
            {"event_id": old["id"]}, {"event_id": new["id"]}]}
        rows.append({"slug": slug, "score": 2.0, "new_events_since": 1,
                     "n_events": 2})
    old_sbc = ev("old-sbc", "SBC Medical Group Holdings Inc 8-K exhibit 99.1",
                 "sec.gov")
    new_sbc = ev(
        "new-sbc",
        "SBC Medical Group Data Breach Impacts Over 2 Million. California-based "
        "SBC Medical Group Holdings Incorporated (NASDAQ: SBC) has disclosed "
        "a data breach impacting over 2 million individuals.",
        "bleepingcomputer.com")
    events[old_sbc["id"]], events[new_sbc["id"]] = old_sbc, new_sbc
    stories[sbc] = {"id": sbc, "events": [
        {"event_id": old_sbc["id"]}, {"event_id": new_sbc["id"]}]}
    rows.append({"slug": sbc, "score": 2.5, "new_events_since": 2,
                 "n_events": 2})
    slate = {r["slug"] for r in rows}

    for slug, _old, _new, _source in fixtures:
        old, new = stories[slug]["events"]
        hits = dc.promote_entity_hits(
            events[new["event_id"]], [events[old["event_id"]]])
        assert hits, f"{slug} must be an entity-free fixture: {hits}"
    old, new = stories[sbc]["events"]
    assert dc.promote_entity_hits(
        events[new["event_id"]], [events[old["event_id"]]]) == [], \
        "the SBC Medical 8-K promote must clear the gate"

    warnings = []
    # The real brief caps the pool at 8; lift the cap for this fixture so the
    # stage contract (warn keeps, hard drops) is measured without the cap.
    cap = dc.PROMOTE_POOL_MAX
    dc.PROMOTE_POOL_MAX = len(rows)
    try:
        pool_warn = dc.build_promote_pool(
            rows, slate, stories=stories, events=events, stage="warn",
            log=warnings.append)
    finally:
        dc.PROMOTE_POOL_MAX = cap
    assert {r["slug"] for r in pool_warn} == slate, \
        "stage=warn keeps every candidate and only logs the rejects"
    assert len(warnings) == len(fixtures), warnings
    assert all("stage=warn" in w for w in warnings)

    pool_hard = dc.build_promote_pool(
        rows, slate, stories=stories, events=events, stage="hard")
    assert [r["slug"] for r in pool_hard] == [sbc], pool_hard


if __name__ == "__main__":
    main()
