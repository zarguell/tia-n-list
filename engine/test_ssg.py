#!/usr/bin/env python3
"""Story-card snippet contract suite — analysis-preferred card text.

The card snippet on / (hot) and /stories/ (all) used to be the FIRST ORIGINAL
EVENT's auto-extracted body. When the original article body is empty (sites
that strip content — e.g. the GeoServer zero-day story's original event is a
bare "\\n") the card rendered literally nothing, even though an analyst-written
analysis existed for the story. And when we DID write an analysis, it is a
better summary than any extracted body. Contract:

  1. analysis exists + non-empty  -> snippet comes from the analysis, never empty;
  2. analysis file empty/missing   -> fall back to the first original event body;
  3. analysis snippets are trimmed at a sentence boundary (no mid-sentence cut),
     capped at 600 chars like the event-derived snippets were;
  4. feed-hot and stories-index.json consume the same card snippet, so the
     fix covers hot page, all-stories page, and the hot feed.

Run: python3 engine/test_ssg.py   (exit 0 = pass)
Wired into CI (site-deploy.yml) and run_engine.sh.
"""
import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ssg  # noqa: E402


def ev(eid, published="2026-08-14T10:00:00Z", kind="original", text="",
       source="example.com", url="https://example.com/a"):
    return {"id": eid, "content_md": text, "kind": kind, "title": f"Title {eid}",
            "source": source, "url": url, "published_at": published}


def check(name, got, expect, detail=""):
    ok = got == expect
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}: got {got!r} want {expect!r} {detail}")
    return ok


def main():
    ok = True
    tmp = tempfile.mkdtemp(prefix="tia-ssg-")
    try:
        stories_dir = os.path.join(tmp, "stories")
        analysis_dir = os.path.join(tmp, "analysis")
        os.makedirs(stories_dir)
        os.makedirs(analysis_dir)
        ssg.STORIES_DIR = stories_dir
        ssg.ANALYSIS_DIR = analysis_dir

        def story(sid, sources=("example.com",), cves=()):
            st = {"id": sid, "title": sid.replace("-", " "), "sources": list(sources),
                  "cves": list(cves), "score": 6.0, "last_seen": "2026-08-14T12:00:00Z",
                  "events": [{"event_id": f"e-{sid}"}]}
            with open(os.path.join(stories_dir, sid + ".json"), "w") as f:
                json.dump(st, f)

        def card(sid, events):
            return next(x for x in ssg.load_stories(events) if x["id"] == sid)

        # 1. analysis exists + original event body EMPTY -> snippet from analysis
        story("empty-original-with-analysis")
        with open(os.path.join(analysis_dir, "empty-original-with-analysis.md"), "w") as f:
            f.write("First sentence of the analyst summary. Second sentence with more detail.\n\n"
                    "Context paragraph on impact and watch-items.\n")
        events = {"e-empty-original-with-analysis": ev(
            "e-empty-original-with-analysis", text="\n")}
        c = card("empty-original-with-analysis", events)
        expect = ("First sentence of the analyst summary. Second sentence with more detail. "
                  "Context paragraph on impact and watch-items.")
        ok &= check("analysis preferred over empty original", c["snippet"], expect)
        ok &= check("analysis snippet non-empty", bool(c["snippet"]), True)

        # 2a. empty analysis file -> fall back to the first original event
        story("empty-analysis-file")
        open(os.path.join(analysis_dir, "empty-analysis-file.md"), "w").close()
        events["e-empty-analysis-file"] = ev("e-empty-analysis-file",
                                             text="Event body text for the card.")
        c = card("empty-analysis-file", events)
        ok &= check("empty analysis falls back to event", c["snippet"],
                    "Event body text for the card.")

        # 2b. no analysis file at all -> first original event body
        story("no-analysis")
        events["e-no-analysis"] = ev("e-no-analysis", text="Event body text for the card.")
        c = card("no-analysis", events)
        ok &= check("no analysis falls back to event", c["snippet"],
                    "Event body text for the card.")

        # 3. long analysis trimmed at a sentence boundary, capped at 600
        story("long-analysis")
        para = " ".join(f"Sentence {i} carries real words for the story summary."
                        for i in range(30))
        with open(os.path.join(analysis_dir, "long-analysis.md"), "w") as f:
            f.write(para + "\n")
        events["e-long-analysis"] = ev("e-long-analysis", text="\n")
        c = card("long-analysis", events)
        ok &= check("analysis snippet capped at 600", len(c["snippet"]) <= 600, True,
                    f"len={len(c['snippet'])}")
        ok &= check("analysis snippet ends at sentence boundary",
                    c["snippet"].endswith("summary."), True, f"tail={c['snippet'][-40:]!r}")

        # 4. feed-hot + all-stories consume the same card snippet (the hot page
        # and /stories/ card both render s.snippet; feed-hot uses c["snippet"],
        # the all-stories index trims it to 220 chars)
        hot = ssg.feed_hot_items([c])
        ok &= check("feed-hot carries the analysis snippet",
                    hot[0]["description"] == c["snippet"], True)
        ok &= check("all-stories index snippet is the analysis text",
                    c["snippet"][:220].startswith("Sentence 0"), True,
                    f"head={c['snippet'][:60]!r}")

        # 5. chip rows trimmed for the grid: 2 outlets + "+N more"; KEV CVEs
        # first, 2 shown + "+N more"; the KEV badge reflects the FULL kev set
        import kev as kev_mod
        kev_dir = os.path.join(tmp, "kev")
        os.makedirs(kev_dir)
        with open(os.path.join(kev_dir, "index.json"), "w") as f:
            json.dump({"cves": [{"cve_id": "CVE-2026-68820"}]}, f)
        saved_kev_dir = kev_mod.KEV_DIR
        kev_mod.KEV_DIR = kev_dir
        try:
            story("chip-trim",
                  sources=("tenable.com", "securityweek.com", "malware.news",
                           "bleepingcomputer.com", "krebsonsecurity.com"),
                  cves=("CVE-2026-55040", "CVE-2026-68820",
                        "CVE-2026-70329", "CVE-2026-63520"))
            events["e-chip-trim"] = ev("e-chip-trim", text="Event body.")
            c = card("chip-trim", events)
            ok &= check("sources capped at 2", c["card_sources"],
                        ["tenable.com", "securityweek.com"])
            ok &= check("sources_more count", c["sources_more"], 3)
            ok &= check("KEV CVE first in card_cves", c["card_cves"],
                        ["CVE-2026-68820", "CVE-2026-55040"])
            ok &= check("cves_more count", c["cves_more"], 2)
            ok &= check("KEV badge uses full kev set", c["kev_cves"],
                        ["CVE-2026-68820"])
            # edge: exactly 2 sources / 1 CVE -> no more-chips
            story("chip-edge", sources=("a.com", "b.com"),
                  cves=("CVE-2026-00001",))
            events["e-chip-edge"] = ev("e-chip-edge", text="Event body.")
            c = card("chip-edge", events)
            ok &= check("2 sources no more-chip",
                        (c["card_sources"], c["sources_more"]),
                        (["a.com", "b.com"], 0))
            ok &= check("1 cve no more-chip",
                        (c["card_cves"], c["cves_more"]),
                        (["CVE-2026-00001"], 0))
        finally:
            kev_mod.KEV_DIR = saved_kev_dir

        # 6. quiet-state honesty (2026-08-15): <2 hot -> banner on the home
        # page, count-accurate for 0 and 1; >=2 hot -> no banner
        def render_index(quiet, total_hot):
            return ssg.render("index.html", active="index", og_url=ssg.site_url(""),
                              hero=None, cards=[], quiet=quiet,
                              hot_threshold=5.0, total_hot=total_hot)

        html_quiet0 = render_index(True, 0)
        ok &= check("quiet banner renders at 0 hot", "quiet-banner" in html_quiet0, True)
        ok &= check("0-hot banner says 'No stories cleared'",
                    "No stories cleared" in html_quiet0, True)
        ok &= check("0-hot banner links to all stories", "Browse all stories" in html_quiet0, True)
        html_quiet1 = render_index(True, 1)
        ok &= check("1-hot banner says 'Only 1 story'",
                    "Only 1 story cleared" in html_quiet1, True)
        html_hot = render_index(False, 6)
        ok &= check("no banner at 6 hot", "quiet-banner" not in html_hot, True)

        # subscribe landing page: email signup (Kit profile) + daily RSS link
        sub = ssg.render("subscribe.html", active="subscribe",
                         og_url=ssg.site_url("subscribe/"))
        ok &= check("subscribe page links Kit signup",
                    "https://tia-n-list.kit.com/profile" in sub, True)
        ok &= check("subscribe page links daily RSS",
                    'href="feeds/feed-daily.xml"' in sub, True)
        ok &= check("subscribe page shows RSS URL",
                    "feeds/feed-daily.xml" in sub, True)

        # 7. card-pass fan-out (perf 2026-11-13): the build forks the card pass
        #    across processes. A silent difference here would change story
        #    pages, feeds and the all-stories index site-wide, so the parallel
        #    path is pinned against the serial one on the same store.
        bulk_events = {}
        for i in range(210):
            sid = f"bulk-{i:03d}"
            with open(os.path.join(stories_dir, sid + ".json"), "w") as f:
                json.dump({"id": sid, "title": f"Bulk {i}",
                           "sources": [f"site{i % 7}.example"], "cves": [],
                           "score": float(i % 9),
                           "last_seen": "2026-08-14T12:00:00Z",
                           "events": [{"event_id": f"e-{sid}"},
                                      {"event_id": f"e-{sid}-u"}]}, f)
            bulk_events[f"e-{sid}"] = ev(
                f"e-{sid}", text=f"Original body {i}. Second sentence about topic {i}.\n",
                source=f"site{i % 7}.example")
            bulk_events[f"e-{sid}-u"] = ev(
                f"e-{sid}-u", published="2026-08-14T11:00:00Z", kind="update",
                text=f"Update {i}: a distinct development about item {i}.\n")

        def cards_shape(jobs):
            saved = os.environ.get("SSG_JOBS")
            os.environ["SSG_JOBS"] = str(jobs)
            try:
                cs = ssg.load_stories(bulk_events)
            finally:
                if saved is None:
                    os.environ.pop("SSG_JOBS", None)
                else:
                    os.environ["SSG_JOBS"] = saved
            return [(c["id"], c["score"], c["heat_label"], c["snippet"],
                     [(e["event_id"], e["body_html"], e["is_mention"])
                      for e in c["events"]]) for c in cs]

        serial_cards = cards_shape(1)
        fanned_cards = cards_shape(4)
        ok &= check("card pass: fan-out matches serial (n=210)",
                    fanned_cards == serial_cards, True,
                    f"({len(serial_cards)} cards)")
        ok &= check("card pass: fan-out keeps the serial order",
                    [c[0] for c in fanned_cards] == [c[0] for c in serial_cards], True)
        ok &= check("card pass: fan-out still renders update deltas",
                    any(e[1] for c in fanned_cards for e in c[4]), True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

        # markdown cross-refs (2026-10-07: missing-story links red-den
        # deploys — now caught at VPS lint time instead of on Actions)
        rd = tempfile.mkdtemp(prefix="tia-refs-")
        try:
            open(os.path.join(rd, "a.md"), "w").write(
                "[x](stories/real-story/) and [y](daily/2026-10-07/) ok\n"
                "but [z](stories/no-such-story/) breaks and "
                "`[c](stories/also-missing/)` is code.\n")
            errs = ssg.lint_md_refs({"real-story"}, {"2026-10-07"},
                                    [os.path.join(rd, "a.md")])
            ok &= check("missing story flagged, code span ignored",
                        errs, ["a.md: stories/no-such-story/ has no story"])
            open(os.path.join(rd, "b.md"), "w").write("[y](daily/1999-01-01/)\n")
            errs = ssg.lint_md_refs({"real-story"}, {"2026-10-07"},
                                    [os.path.join(rd, "b.md")])
            ok &= check("missing digest flagged",
                        errs, ["b.md: daily/1999-01-01/ has no digest"])
        finally:
            shutil.rmtree(rd, ignore_errors=True)

        # deploy stamp (2026-10-07: the async watcher verifies against
        # the live stamp, not the Actions API)
        import subprocess as _sp
        info = ssg.deploy_info()
        head = _sp.run(["git", "rev-parse", "HEAD"], capture_output=True,
                       text=True).stdout.strip()
        ok &= check("deploy stamp names HEAD without GITHUB_SHA",
                    info["sha"], head)
        ok &= check("deploy stamp has built_at", "built_at" in info, True)
        os.environ["GITHUB_SHA"] = "abc123"
        try:
            ok &= check("GITHUB_SHA wins on Actions",
                        ssg.deploy_info()["sha"], "abc123")
        finally:
            del os.environ["GITHUB_SHA"]

        # ---- 2026-11-13 UI pass: digest status badges + CTI per-case intel ----
        badges = ssg.digest_markers_html(
            "<p>[NEW] a</p><p>[UPDATE] b</p><p>[REVISIT] c</p>")
        ok &= check("digest [NEW] renders as a badge",
                    'class="dg-badge dg-new"' in badges, True)
        ok &= check("digest [UPDATE] renders as a badge",
                    'class="dg-badge dg-update"' in badges, True)
        ok &= check("digest [REVISIT] renders as a badge",
                    'class="dg-badge dg-revisit"' in badges, True)
        ok &= check("digest badge rendering is idempotent",
                    ssg.digest_markers_html(badges), badges)
        ok &= check("non-status bracket words stay text",
                    ssg.digest_markers_html("[ASOS] stays text"), "[ASOS] stays text")
        ok &= check("empty digest html is untouched", ssg.digest_markers_html(""), "")

        import cti as cti_mod
        orig_tech = cti_mod.load_techniques
        cti_mod.load_techniques = lambda: {
            "T1595": {"id": "T1595", "name": "Active Scanning",
                      "tactic": "reconnaissance", "tactic_name": "Reconnaissance"}}
        try:
            intel = {
                "case-rich": {"sigma": True, "splunk": True, "kql": False,
                              "yara": False, "iocs": 3},
                "case-yara": {"sigma": False, "splunk": False, "kql": False,
                              "yara": True, "iocs": 0},
                "case-empty": {"sigma": False, "splunk": False, "kql": False,
                               "yara": False, "iocs": 0},
            }
            recs = {sid: {"title": sid, "attack": [{"id": "T1595"}]}
                    for sid in intel}
            mx = cti_mod.build_matrix(recs, {}, lambda sid: intel[sid])
            covered = cti_mod.all_covered(mx)
        finally:
            cti_mod.load_techniques = orig_tech
        tech = [x for tac in mx for x in tac["techniques"] if x["id"] == "T1595"][0]
        ok &= check("CTI row keeps every case", len(tech["cases"]), 3)
        ok &= check("CTI cases with intel sort first",
                    tech["cases"][0]["story_id"], "case-rich")
        ok &= check("CTI intel travels with the case",
                    tech["cases"][0]["intel"]["iocs"], 3)
        ok &= check("CTI detection = sigma/yara only",
                    [c["detection"] for c in tech["cases"]], [True, True, False])
        ok &= check("CTI technique detection count", covered[0]["n_detections"], 2)

        # ---- 2026-11-13: the published source list (/feeds/sources/) ----
        feeds = ssg.load_source_feeds()
        # count-free assertion: the OPML is a curated list, so pin the
        # invariants (unique hosts, https, sorted) and that every outline is
        # carried, not a hard-coded number that needs a test edit per curation
        import xml.etree.ElementTree as _ET
        outlines = [o for o in _ET.parse(ssg.FEEDS_OPML).getroot().iter("outline")
                    if o.get("xmlUrl")]
        ok &= check("OPML loads every checked-in feed", len(feeds), len(outlines))
        ok &= check("source rows are https and titled",
                    all(f["feed"].startswith("https://") and f["title"]
                        and f["host"] for f in feeds), True)
        ok &= check("source hosts are unique",
                    len({f["host"] for f in feeds}), len(feeds))
        ok &= check("sources sorted by title",
                    [f["title"].lower() for f in feeds],
                    sorted(f["title"].lower() for f in feeds))
        # activity joins on the source host; unknown hosts are ignored
        now = ssg.datetime.now(ssg.timezone.utc)
        evs = {
            "a": {"source": feeds[0]["host"], "published_at":
                  (now - ssg.timedelta(days=2)).isoformat()},
            "b": {"source": "www." + feeds[0]["host"], "published_at":
                  (now - ssg.timedelta(days=40)).isoformat()},
            "c": {"source": "not-in-the-opml.example", "published_at":
                  now.isoformat()},
        }
        act = ssg.source_activity(evs, feeds, days=30)
        ok &= check("activity counts the 30-day window only",
                    act[feeds[0]["host"]]["n"], 1)
        ok &= check("activity keeps the newest sighting",
                    act[feeds[0]["host"]]["latest"].strftime("%Y-%m-%d"),
                    (now - ssg.timedelta(days=2)).strftime("%Y-%m-%d"))
        ok &= check("activity ignores non-OPML sources",
                    "not-in-the-opml.example" in act, False)

        page = ssg.env.get_template("feeds-sources.html").render(
            active="feeds", feeds=[
                {"title": "Example", "site": "https://example.com/",
                 "feed": "https://example.com/feed", "host": "example.com",
                 "latest": "2026-11-01", "last_30d": 7}],
            src_count=1, active_count=1, total_30d=7,
            og_url="https://example.com/feeds/sources/")
        ok &= check("sources page lists the feed", "example.com" in page, True)
        ok &= check("sources page links the OPML download",
                    'href="feeds/sources.opml"' in page, True)
        ok &= check("sources page renders the stats", ">7<" in page, True)
        ok &= check("sources page external links are noopener",
                    'rel="noopener noreferrer"' in page, True)

    # 7b. RAM-aware fan-out (2026-11-17): the 2.9 GB host OOM-killed jobs while
    #     this pool was live. Worker count must follow AVAILABLE memory, not
    #     just CPU count — a 4-CPU box with 900 MB free gets one worker, a
    #     bogged box gets none (serial), and SSG_JOBS=1 still wins outright.
    def jobs_with(avail_mb, cpus=4):
        saved_aff = getattr(os, "sched_getaffinity", None)
        saved_env = os.environ.pop("SSG_JOBS", None)
        try:
            os.sched_getaffinity = lambda pid: list(range(cpus))
            ssg._available_mb = lambda: avail_mb
            return ssg._card_jobs(1000)
        finally:
            if saved_aff is not None:
                os.sched_getaffinity = saved_aff
            ssg._available_mb = _real_avail
            if saved_env is not None:
                os.environ["SSG_JOBS"] = saved_env

    _real_avail = ssg._available_mb
    try:
        ok &= check("pool: 4 cpus + 8 GB free -> 4 workers", jobs_with(8000), 4)
        ok &= check("pool: 4 cpus + 1.2 GB free -> 1 worker", jobs_with(1200), 1)
        ok &= check("pool: 4 cpus + 400 MB free -> 1 (never 0)", jobs_with(400), 1)
        ok &= check("pool: 4 cpus + 2.4 GB free -> 3 workers", jobs_with(2400), 3)
        os.environ["SSG_JOBS"] = "1"
        ok &= check("pool: SSG_JOBS=1 beats the RAM allowance",
                    ssg._card_jobs(1000), 1)
        os.environ.pop("SSG_JOBS", None)
        ssg._available_mb = lambda: None
        ok &= check("pool: unreadable meminfo falls back to CPU count",
                    ssg._card_jobs(1000) >= 1, True)
    finally:
        ssg._available_mb = _real_avail

    # 8. vanished-mid-lint tolerance (2026-10-23): the CTI pass agent deletes
    #    an inexpressible candidate .sigma while another job's --lint-only
    #    gate is walking its glob snapshot; the gate must skip it, not abort
    #    with FileNotFoundError (that froze a story-desk publish).
    vd = tempfile.mkdtemp(prefix="tia-vanish-")
    try:
        keep = os.path.join(vd, "keep.sigma")
        gone = os.path.join(vd, "gone.sigma")
        open(keep, "w").write("x")
        open(gone, "w").write("x")
        os.remove(gone)
        seen = list(ssg._present([keep, gone]))
        ok &= check("vanished glob entry is skipped", seen, [keep])
        ok &= check("present entries pass through untouched",
                    list(ssg._present([keep, keep])), [keep, keep])
        ok &= check("empty snapshot is fine", list(ssg._present([])), [])
    finally:
        shutil.rmtree(vd, ignore_errors=True)

    # 9. stray root-level HTML (2026-11-19): three raw scraped article dumps
    #    (cna.html/e2.html/ms.html) were swept into the repo root by the hourly
    #    publish; lint_links walks every ROOT *.html, so cna+e2 alone red-ed
    #    every Actions build for 15h (1112 unresolvable/origin-absolute links)
    #    while the render-free VPS gate stayed green. The gate must name the
    #    stray instead of letting it through.
    sd = tempfile.mkdtemp(prefix="tia-stray-")
    try:
        for n in ("index.html", "404.html", "cna.html", "ms.html"):
            open(os.path.join(sd, n), "w").write("<html></html>")
        os.makedirs(os.path.join(sd, "stories"))
        open(os.path.join(sd, "stories", "x.html"), "w").write("<html></html>")
        open(os.path.join(sd, "style.css"), "w").write("body{}")
        ok &= check("stray root html: generator-owned + subdir pages are not strays",
                    ssg.stray_root_html(sd), ["cna.html", "ms.html"])
        os.remove(os.path.join(sd, "cna.html"))
        os.remove(os.path.join(sd, "ms.html"))
        ok &= check("stray root html: clean root reports none",
                    ssg.stray_root_html(sd), [])
    finally:
        shutil.rmtree(sd, ignore_errors=True)
    ok &= check("stray root html: unreadable root is not a crash",
                ssg.stray_root_html(os.path.join(sd, "gone")), [])

    # 10. low-trust render gate reads the TRIAGE STAMP (2026-12-04): the gate
    #     tested provenance["verified"], a key the stamp never carries (triage
    #     writes verified_at), so every verified low-trust story rendered
    #     nothing. The digest still linked one, the site build failed closed on
    #     a story URL with no page, and the deploy left the whole site stale.
    lt = {"low_trust": True,
          "low_trust_reason": "source reliability: AI-drafted aggregator reposts"}
    stamp = {"url": "https://mitel.com/support/security-advisories/misa-2026-0015",
             "source": "mitel.com", "evidence": "vendor advisory MISA-2026-0015",
             "verified_at": "2026-12-04T07:04:52Z"}

    def lt_card(sid, provenance=None):
        e = dict(ev(f"e-{sid}", text=f"Body of {sid}."), **lt)
        if provenance is not None:
            e["provenance"] = provenance
        st = {"id": sid, "title": sid, "sources": ["errorbudget.io"], "cves": [],
              "score": 6.0, "last_seen": "2026-12-04T06:00:00Z", "events": []}
        return ssg._build_card(st, [e], 6.0)

    ok &= check("low-trust event without a stamp renders no card",
                lt_card("lt-unstamped"), None)
    ok &= check("triage-stamped low-trust event renders a card",
                (lt_card("lt-stamped", stamp) or {}).get("id"), "lt-stamped")
    ok &= check("legacy hand-built verified provenance still renders",
                (lt_card("lt-legacy", {"url": "https://x.example/a",
                                       "verified": True}) or {}).get("id"),
                "lt-legacy")

    # 11. digest backlinks resolve to a story the build RENDERS (2026-12-04,
    #     same function `ssg.py --lint-only` now runs before a push): a story
    #     JSON on disk is not a page. Merged-away stories stay legal — they
    #     render as redirect pages.
    real_digests, real_stories = ssg.DIGESTS_DIR, ssg.STORIES_DIR
    dg = tempfile.mkdtemp(prefix="tia-digests-")
    ls = tempfile.mkdtemp(prefix="tia-lint-stories-")
    try:
        ssg.DIGESTS_DIR, ssg.STORIES_DIR = dg, ls
        with open(os.path.join(ls, "merged-shell.json"), "w") as f:
            json.dump({"id": "merged-shell", "merged_into": "renderable-story"}, f)
        with open(os.path.join(dg, "2026-12-04.md"), "w") as f:
            f.write("[a](stories/renderable-story/) [b](stories/merged-shell/) "
                    "[c](stories/low-trust-only/)\n")
        errs = ssg.lint_backlinks([{"id": "renderable-story"}])
        ok &= check("digest link to a non-rendered story is a hard error",
                    [e for e in errs if "low-trust-only" in e],
                    ["digest 2026-12-04.md: link to unknown story low-trust-only"])
        ok &= check("digest links to rendered + merged stories stay clean",
                    [e for e in errs if "low-trust-only" not in e], [])
    finally:
        ssg.DIGESTS_DIR, ssg.STORIES_DIR = real_digests, real_stories
        shutil.rmtree(dg, ignore_errors=True)
        shutil.rmtree(ls, ignore_errors=True)

    # 12. Daily podcast player + site promotion (cronman podcast stage writes
    #     podcast/<date>.mp3 on R2; the SSG only renders the deterministic URL
    #     for dates on/after the launch date, plus the separate podcast feed
    #     links). Historical digests must never render a dead audio player.
    ok &= check("podcast audio url: historical date renders no player", 
                ssg.podcast_audio_url("2026-12-31"), "")
    launch_url = ssg.podcast_audio_url("2027-01-01")
    ok &= check("podcast audio url: launch date points at R2 custom domain",
                launch_url,
                f"{ssg.PODCAST_BASE_URL}/podcast/2027-01-01.mp3")
    digest_ctx = {
        "date": "2027-01-01", "headline": "H", "summary": "S",
        "analysis_html": "<p>body</p>", "stories": [], "audio_url": launch_url,
    }
    daily_html = ssg.env.get_template("daily.html").render(
        active="daily", digest=digest_ctx)
    ok &= check("daily page: audio player rendered for podcast date",
                ('<audio class="digest-audio"' in daily_html
                 and f'src="{launch_url}"' in daily_html
                 and 'controls' in daily_html), True)
    old_daily = ssg.env.get_template("daily.html").render(
        active="daily", digest=dict(digest_ctx, date="2026-12-31",
                                    audio_url=""))
    ok &= check("daily page: no player before launch date",
                "<audio" in old_daily, False)
    base_html = ssg.env.get_template("base.html").render(active=None)
    ok &= check("base: podcast feed alternate link in head",
                (f'href="{ssg.PODCAST_FEED_URL}"' in base_html
                 and 'Tia N. List — Podcast' in base_html), True)
    ok &= check("base: podcast feed linked in footer",
                (">Podcast <span class=\"rss\">RSS</span>" in base_html), True)
    sub_html = ssg.env.get_template("subscribe.html").render(active="subscribe")
    ok &= check("subscribe page: podcast card + feed URL",
                ('Listen to the daily digest' in sub_html
                 and ssg.PODCAST_FEED_URL in sub_html), True)
    feeds_html = ssg.env.get_template("feeds.html").render(active="feeds")
    ok &= check("feeds page: podcast feed advertised",
                ('Six feeds' in feeds_html and '>Podcast<' in feeds_html
                 and ssg.PODCAST_FEED_URL in feeds_html), True)

    print("ALL PASS" if ok else "FAILURES")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
