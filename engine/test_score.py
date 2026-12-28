#!/usr/bin/env python3
"""Hot-score contract suite — the 0-10 rebalance (2026-08-13).

The user's complaint: too much is considered hot; a story was hot because it
was NEW and MENTIONED, not because it was significant. This suite pins the
contracts that fix that:

  1. traction-only stories (fresh, multi-source, no CVEs, no content signals,
     weak outlets) never cross the hot threshold — repetition is not heat;
  2. the SAME traction profile with a severe CVE + KEV + zero-day signal IS
     hot — severity is the dominant axis;
  3. the old 6.0 cap no longer compresses the top (maxed stories exceed 6.0);
  4. the 10.0 cap holds and factor ranges stay inside their documented bands;
  5. recency still cools a hot story off.

Run: python3 engine/test_score.py   (exit 0 = pass)
Wired into CI (site-deploy.yml) and run_engine.sh.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import score  # noqa: E402

NOW = "2026-08-13T12:00:00Z"

# fixture CVE store: a severe, KEV-listed CVE (deterministic — no network)
score._cve_store = {"CVE-2026-99999": {"cvss": 9.8, "kev": True}}


def ev(eid, published, text=""):
    return {"event_id": eid, "published_at": published,
            "url": f"https://example.com/{eid}", "content_md": text,
            "kind": "original", "lang": "en", "source": "example.com",
            "title": text[:80]}


def story(sid, sources, cves, title, evs, last_seen):
    return {"id": sid, "title": title, "sources": sources, "cves": cves,
            "n_sources": len(sources), "events": [{"event_id": e["event_id"],
                                                   "label": "original"} for e in evs],
            "last_seen": last_seen, "reddit_signal": {"posts": 0, "best_score": 0}}


def check(name, got, expect):
    ok = got == expect
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}: got {got} want {expect}")
    return ok


def main():
    ok = True
    from datetime import datetime, timedelta, timezone
    base = datetime.fromisoformat(NOW.replace("Z", "+00:00"))

    def iso(hours_before):
        return (base - timedelta(hours=hours_before)).isoformat().replace("+00:00", "Z")

    # --- fixtures -----------------------------------------------------
    # traction-only: two weak outlets, no CVE, no signals, fresh
    evs_traction = [ev("t1", iso(2), "article about routine patch release"),
                    ev("t2", iso(1), "follow-up coverage of the patch release")]
    s_traction = story("traction", ["gbhackers.com", "malware.news"], [],
                       "Vendor Releases Routine Security Update",
                       evs_traction, iso(1))

    # same traction profile + severe CVE (CVSS 9.8, KEV) + zero-day signal
    evs_severe = [ev("s1", iso(2), "article about the flaw"),
                  ev("s2", iso(1), "follow-up coverage of the flaw")]
    s_severe = story("severe", ["gbhackers.com", "malware.news"], ["CVE-2026-99999"],
                     "Zero-Day Flaw Actively Exploited in the Wild",
                     evs_severe, iso(1))

    # maxed-out: high authority, many sources/events, KEV CVE
    evs_max = [ev(f"m{i}", iso(2 + i * 0.1), "coverage") for i in range(4)]
    s_max = story("maxed", ["reuters.com", "securityweek.com", "thehackernews.com"],
                  ["CVE-2026-99999"], "Zero-Day Ransomware Attack Exploits Critical Flaw",
                  evs_max, iso(0.1))

    # --- contracts ----------------------------------------------------
    r1 = score.hot_score(s_traction, {e["event_id"]: e for e in evs_traction}, [], now=base)
    ok &= check("traction-only is NOT hot (< 5.0)",
                r1["score"] < 5.0, True)
    ok &= check("traction-only severity sits at the 0.5 floor",
                r1["severity"], 0.5)

    r2 = score.hot_score(s_severe, {e["event_id"]: e for e in evs_severe}, [], now=base)
    ok &= check("same traction + severe CVE IS hot (>= 5.0)",
                r2["score"] >= 5.0, True)
    ok &= check("severity factor caps at 5.0",
                r2["severity"] <= 5.0, True)
    ok &= check("breadth factor caps at 2.0",
                r2["breadth"] <= 2.0, True)

    # maxed story breaks the old 6.0 cap and respects the new 10.0 one
    r3 = score.hot_score(s_max, {e["event_id"]: e for e in evs_max}, [], now=base)
    ok &= check("maxed story exceeds the old 6.0 cap",
                r3["score"] > 6.0, True)
    ok &= check("10.0 cap holds",
                r3["score"] <= 10.0, True)

    # recency still cools: same story judged 72h later drops
    later = base + timedelta(hours=72)
    r4 = score.hot_score(s_severe, {e["event_id"]: e for e in evs_severe}, [],
                         now=later)
    ok &= check("recency decay drops a hot story",
                r4["score"] < r2["score"], True)

    # --- weekend severity signals (2026-08-15) --------------------------
    # scale: "+" forms and org/company units (LiteLLM "2,500+ Organizations")
    evs_scale1 = [ev("x1", iso(1))]
    s_scale1 = story("scale1", ["example.com"], [],
                     "Breach Exposes 2,500+ Organizations and 434,000 CI/CD Pipelines",
                     evs_scale1, iso(1))
    r5 = score.hot_score(s_scale1, {e["event_id"]: e for e in evs_scale1}, [], now=base)
    ok &= check("scale signal fires on 'N+ organizations'",
                r5["severity"] >= 0.7, True)
    ok &= check("scale signal fires on bare 'N organizations'",
                score.hot_score(story("scale2", ["example.com"], [],
                                      "2,488 Organizations Exposed in Cloud Config Leak",
                                      [ev("x2", iso(1))], iso(1)),
                                {"x2": ev("x2", iso(1))}, [], now=base)["severity"] >= 0.7, True)
    # supply chain (LiteLLM blast radius)
    ok &= check("supply-chain signal fires",
                score.hot_score(story("sc1", ["example.com"], [],
                                      "LiteLLM Supply-Chain Breach Blast Radius",
                                      [ev("x3", iso(1))], iso(1)),
                                {"x3": ev("x3", iso(1))}, [], now=base)["severity"] >= 0.8, True)
    # security-control bypass — the VBS/HVCI research-drop body (verbatim)
    vbs_text = ("A newly disclosed Windows attack technique, dubbed \"Download More RAM,\" "
                "can undermine Virtualization-Based Security (VBS), bypass "
                "Hypervisor-Protected Code Integrity (HVCI), and disable endpoint "
                "protections including Microsoft Defender and third-party EDR products.")
    ok &= check("bypass signal fires on VBS/HVCI body",
                score.hot_score(story("bp1", ["example.com"], [],
                                      "Download More RAM Attack Bypasses Windows VBS",
                                      [ev("x4", iso(1), vbs_text)], iso(1)),
                                {"x4": ev("x4", iso(1), vbs_text)}, [], now=base)["severity"] >= 0.8, True)
    # bypass negatives — common non-control "bypass" uses never fire
    for neg_title, neg_text in [
        ("Two-Factor Authentication Bypass Phishing Kit Steals OTPs", ""),
        ("Vendor patch bypasses the workaround in the latest release", ""),
        ("Captcha bypass service advertises on Telegram", ""),
        ("MFA bypass phishing kit targets banking customers", ""),
    ]:
        neg = score.hot_score(story("neg", ["example.com"], [], neg_title,
                                    [ev("n1", iso(1), neg_text)], iso(1)),
                              {"n1": ev("n1", iso(1), neg_text)}, [], now=base)
        ok &= check(f"bypass does not fire: {neg_title[:40]}",
                    neg["severity"], 0.5)

    # --- high-impact weights (2026-10-13 owner decision fc3f6e00a8d9) ------
    # The recurring "score under-ranks high-impact" promotes: a CVSS the
    # coverage states must band like a stored one, unpatched CVSS >= 9.0
    # gets explicit weight, confirmed in-the-wild exploitation gets
    # explicit weight. Controls keep the old numbers.
    w1 = ev("w1", iso(1), "the flaw is unpatched and cvss 10")
    s_stated = story("stated", ["example.com"], ["CVE-2026-00001"],
                     "CVE-2026-00001 Erlang OTP client auth bypass (CVSS 10)",
                     [w1], iso(1))
    rw = score.hot_score(s_stated, {"w1": w1}, [], now=base)
    ok &= check("text-stated CVSS 10 bands like a stored CVE (store lacks it)",
                rw["severity"] >= 4.5, True)
    ok &= check("unpatched CVSS >= 9.0 carries the impact weight (4.5 + 0.4)",
                rw["severity"], 4.9)

    s_stated_fixed = story("stated-fixed", ["example.com"], ["CVE-2026-00001"],
                           "CVE-2026-00001 Erlang OTP client auth bypass (CVSS 10)",
                           [ev("w1b", iso(1), "the flaw is patched in this release")], iso(1))
    rf = score.hot_score(s_stated_fixed,
                         {"w1b": ev("w1b", iso(1), "the flaw is patched in this release")},
                         [], now=base)
    ok &= check("patched CVSS 10 gets no unpatched weight (control)",
                rf["severity"], 4.5)

    wild_ev = ev("w2", iso(1), "the flaw is actively exploited in the wild")
    s_wild = story("wild", ["example.com"], [], "Router Flaw Under Attack",
                   [wild_ev], iso(1))
    neutral_ev = ev("w3", iso(1), "attackers probe devices at scale")
    s_neutral = story("neutral", ["example.com"], [], "Router Flaw Under Attack",
                      [neutral_ev], iso(1))
    rwild = score.hot_score(s_wild, {"w2": wild_ev}, [], now=base)
    rneutral = score.hot_score(s_neutral, {"w3": neutral_ev}, [], now=base)
    ok &= check("in-the-wild exploitation carries explicit weight",
                round(rwild["severity"] - rneutral["severity"], 2), 0.7)
    ok &= check("severity still caps at 5.0 with weights",
                score.hot_score(s_severe, {e["event_id"]: e for e in evs_severe},
                                [], now=base)["severity"] <= 5.0, True)

    # --- corroborated no-CVE novelty (2026-10-17 owner decision f5f2bc09664a)
    # audit Rec 3: multi-source first-of-kind TTP coverage with no CVE sat
    # at the 0.5 floor beside routine traction. Two sources + TTP terms
    # earns half a severity step; every control below must stay floored.
    nov_ev = [ev("v1", iso(3), "tox-c2 loader drops the payload"),
              ev("v2", iso(2), "researchers detail the c2 loader")]
    s_nov = story("nov", ["example.com", "example.org"], [],
                  "Avisloader Windows Malware Uses Tox C2 to Survive Takedown",
                  nov_ev, iso(2))
    rnov = score.hot_score(s_nov, {e["event_id"]: e for e in nov_ev}, [],
                           now=base)
    ok &= check("corroborated no-CVE TTP earns the novelty bonus",
                (rnov["novelty"], rnov["severity"]), (0.5, 1.0))
    plain_ev = [ev("p1", iso(3), "routine patch release notes"),
                ev("p2", iso(2), "vendor posts the update")]
    rplain = score.hot_score(
        story("plain", ["example.com", "example.org"], [],
              "Vendor Releases Routine Security Update", plain_ev, iso(2)),
        {e["event_id"]: e for e in plain_ev}, [], now=base)
    ok &= check("multi-source traction without TTP terms earns nothing",
                (rplain["novelty"], rplain["severity"]), (0.0, 0.5))
    solo = score.hot_score(
        story("solo", ["example.com"], [],
              "Avisloader Windows Malware Uses Tox C2 to Survive Takedown",
              [ev("v1", iso(3), "tox-c2 loader drops the payload")], iso(3)),
        {"v1": ev("v1", iso(3), "tox-c2 loader drops the payload")},
        [], now=base)
    ok &= check("single-source TTP earns nothing (uncorroborated)",
                (solo["novelty"], solo["severity"]), (0.0, 0.5))
    cve_tt = score.hot_score(
        story("cvett", ["example.com", "example.org"], ["CVE-2026-99999"],
              "Tox C2 Loader Exploits CVE-2026-99999", nov_ev, iso(2)),
        {e["event_id"]: e for e in nov_ev}, [], now=base)
    ok &= check("CVE-carrying TTP earns nothing (severity already prices it)",
                cve_tt["novelty"], 0.0)
    ok &= check("traction-only still floored with novelty live",
                r1["severity"], 0.5)

    # --- A4: engine NVD cache merges into the CVE store (kev stays kev-only)
    saved_store = score._cve_store
    score._cve_store = None
    merged = score._load_cve_store()
    vbs_info = merged.get("CVE-2026-23670")
    ok &= check("nvd-cache fallback supplies CVSS for fresh CVEs",
                vbs_info is not None and bool(vbs_info.get("cvss")), True)
    ok &= check("nvd-cache fallback never asserts kev",
                vbs_info is None or vbs_info.get("kev"), False)
    score._cve_store = saved_store

    # --- A5: incoherent event-sink penalty (2026-10-23 audit Issue 1 + Rec
    # 2, owner decision 065758633baa). A broad pile of unrelated headlines
    # must not be paid breadth/velocity for its size; a coherent multi-outlet
    # incident must keep them.
    def _evt(eid, title, hours_before, text=""):
        return {"event_id": eid, "published_at": iso(hours_before),
                "url": f"https://outlet.example/{eid}", "content_md": text,
                "kind": "original", "lang": "en", "source": "example.com",
                "title": title}

    # negative: the `machine-speed-attacks-...` sink shape — the title is the
    # founding event's headline, and the other events are unrelated stories
    # (botnet writeup, CVE advisory, breach claim, RAT research, job ads)
    sink_title = "Machine speed attacks require machine speed detection and response"
    sink_evs = [_evt("s0", sink_title, 10),
                _evt("s1", "Egyptian botnet spreads through pirated software", 20),
                _evt("s2", "Signal RingRTC CVE-2026-113380 patched", 21),
                _evt("s3", "GitLab security advisory AV26-1074", 22),
                _evt("s4", "PingCAP breach claim under investigation", 23),
                _evt("s5", "DarkCore RAT research notes", 24),
                _evt("s6", "K0T steals FortiGate credentials", 25),
                _evt("s7", "Senior security engineer, remote, apply now", 26),
                _evt("s8", "Staff incident response analyst, hybrid", 27)]
    sink = {"id": "sink", "title": sink_title,
            "sources": [f"outlet{i}.example" for i in range(24)],
            "n_sources": 24, "cves": [],
            "events": [{"event_id": e["event_id"], "label": "update"}
                       for e in sink_evs],
            "last_seen": iso(10),
            "reddit_signal": {"posts": 0, "best_score": 0}}
    r_sink = score.hot_score(sink, {e["event_id"]: e for e in sink_evs}, [],
                             now=base)
    ok &= check("event sink is flagged incoherent", r_sink["incoherent"], True)
    ok &= check("breadth+velocity reward is cancelled (penalty visible)",
                r_sink["incoherent_penalty"],
                round(r_sink["breadth"] + r_sink["velocity"], 2))
    # same story with the size floor lifted (penalty cannot fire): the paid
    # score must be strictly higher than the penalised one
    saved_min = score.INCOHERENT_MIN_EVENTS
    score.INCOHERENT_MIN_EVENTS = 999          # simulate "coherent"
    r_paid = score.hot_score(sink, {e["event_id"]: e for e in sink_evs}, [],
                             now=base)
    score.INCOHERENT_MIN_EVENTS = saved_min
    ok &= check("incoherence removes the reward (paid score is higher)",
                (r_paid["incoherent"], r_paid["score"] > r_sink["score"]),
                (False, True))
    ok &= check("penalised sink drops below the hot gate",
                r_sink["score"] < 5.0, True)

    # positive: a coherent multi-outlet incident — every event headline echoes
    # the story's own discriminators, so breadth/velocity still pay
    good_title = "Chrome 156 Security Update Fixes Critical Vulnerabilities"
    good_evs = [_evt(f"g{i}",
                     f"Chrome 156 Security Update Fixes {i + 3} Critical "
                     f"Vulnerabilities", 5 + i)
                for i in range(10)]
    good = {"id": "good", "title": good_title,
            "sources": [f"outlet{i}.example" for i in range(10)],
            "n_sources": 10, "cves": [],
            "events": [{"event_id": e["event_id"], "label": "original"}
                       for e in good_evs],
            "last_seen": iso(5),
            "reddit_signal": {"posts": 0, "best_score": 0}}
    r_good = score.hot_score(good, {e["event_id"]: e for e in good_evs}, [],
                             now=base)
    ok &= check("coherent multi-outlet incident is not flagged",
                (r_good["incoherent"], r_good["incoherent_penalty"]),
                (False, 0.0))
    ok &= check("coherent incident keeps its breadth/velocity reward",
                (r_good["breadth"], r_good["velocity"]), (2.0, 2.0))
    ok &= check("coherent incident scores above the penalised sink",
                r_good["score"] > r_sink["score"], True)

    # positive: a 3-CHAR PRODUCT NAME is the echo (2026-10-24 review of this
    # PR). `php-warns-admins-of-two-critical-flaws-emergency-patches-coming`
    # is a genuine 327-event / 153-source incident whose only repeatable token
    # is "PHP"; the dedup tokenizer's 4-char floor deletes it, which scored
    # the story 0.13 and dropped a real hot story 7.5 -> 4.6. ECHO_TOKEN_MIN
    # keeps it, so the incident keeps its reward.
    php_title = "PHP warns admins of two critical flaws, emergency patches coming tomorrow"
    php_evs = [_evt(f"p{i}",
                    f"PHP2Shell: PHP RCE flaws CVE-2026-109618/-109619 {i} "
                    f"outlets report the PHP patch release", 5 + i)
               for i in range(9)]
    php = {"id": "php", "title": php_title,
           "sources": [f"outlet{i}.example" for i in range(30)],
           "n_sources": 30, "cves": ["CVE-2026-109618", "CVE-2026-109619"],
           "events": [{"event_id": e["event_id"], "label": "update"}
                      for e in php_evs],
           "last_seen": iso(5),
           "reddit_signal": {"posts": 0, "best_score": 0}}
    r_php = score.hot_score(php, {e["event_id"]: e for e in php_evs}, [],
                            now=base)
    ok &= check("genuine incident echoed through a 3-char product name is not flagged",
                (r_php["incoherent"], r_php["incoherent_penalty"]),
                (False, 0.0))

    # negative: echoing the story's CVEs must NOT rescue the sink — those
    # advisories are absorbed INTO the sink, so a CVE-based echo test would
    # lift it over the share floor (measured 0.02 -> 0.33) and stop firing on
    # the story this card is about. CVEs stay out of the discriminator set.
    cve_sink_evs = [_evt(f"c{i}",
                         f"CVE-2026-113380 — Threat Radar {i} scanner roundup", 20 + i)
                    for i in range(10)]
    cve_sink = {"id": "cve-sink", "title": sink_title,
                "sources": [f"outlet{i}.example" for i in range(12)],
                "n_sources": 12, "cves": ["CVE-2026-113380"],
                "events": [{"event_id": e["event_id"], "label": "update"}
                           for e in cve_sink_evs],
                "last_seen": iso(20),
                "reddit_signal": {"posts": 0, "best_score": 0}}
    r_cve_sink = score.hot_score(cve_sink,
                                 {e["event_id"]: e for e in cve_sink_evs}, [],
                                 now=base)
    ok &= check("CVE echo alone does not rescue the sink",
                r_cve_sink["incoherent"], True)

    # guard: a small reworded story is never flagged (below the size floor)
    small_evs = [_evt("m0", "HPE patches critical RCE flaws in AOS-CX", 3),
                 _evt("m1", "Aruba networking bug lets attackers run code", 4)]
    small = {"id": "small", "title": "HPE patches critical RCE vulnerabilities in AOS-CX",
             "sources": ["example.com", "example.org"], "n_sources": 2,
             "cves": [], "events": [{"event_id": e["event_id"], "label": "update"}
                                    for e in small_evs],
             "last_seen": iso(3),
             "reddit_signal": {"posts": 0, "best_score": 0}}
    r_small = score.hot_score(small, {e["event_id"]: e for e in small_evs}, [],
                              now=base)
    ok &= check("small story never trips the incoherence floor",
                (r_small["incoherent"], r_small["incoherent_penalty"]),
                (False, 0.0))
    # --- A6: single-source leak-site / actor-claim penalty (2026-10-23 audit
    # Rec 3, owner decision 2e4fa50d91a0, second half). The digest agent
    # demoted 5 unverified single-source leak claims by hand on 10-23; the
    # score now says so, and official primary sources are never touched.
    def _evt2(eid, title, hours_before, text=""):
        return {"event_id": eid, "published_at": iso(hours_before),
                "url": f"https://example.example/{eid}", "content_md": text,
                "kind": "original", "lang": "en", "source": "example.example",
                "title": title}

    def _claim_story(title, sources, cves=(), body="", eid="lc1"):
        e = _evt2(eid, title, 3, body)
        s = {"id": "lc", "title": title, "sources": list(sources),
             "n_sources": len(sources), "cves": list(cves),
             "events": [{"event_id": eid, "label": "original"}],
             "last_seen": iso(3),
             "reddit_signal": {"posts": 0, "best_score": 0}}
        return s, {eid: e}

    lc_title = "153 Million Driver's License Records Allegedly Leaked"
    st, evs = _claim_story(lc_title, ["go.darkwebsonar.io"])
    r_lc = score.hot_score(st, evs, [], now=base)
    ok &= check("single-source leak claim is flagged",
                (r_lc["leak_claim"], r_lc["leak_claim_penalty"] > 0), (True, True))
    saved = score.LEAK_CLAIM_FACTOR
    score.LEAK_CLAIM_FACTOR = 1.0
    r_unpenalised = score.hot_score(st, evs, [], now=base)
    score.LEAK_CLAIM_FACTOR = saved
    # 0.75 factor to within one 0.1 score-rounding step
    ok &= check("the penalty trims the score (not removes it)",
                (abs(r_lc["score"] / r_unpenalised["score"] - 0.75) < 0.05,
                 r_lc["leak_claim_penalty"]),
                (True, round(r_unpenalised["score"] * 0.25, 2)))

    st2, evs2 = _claim_story(lc_title, ["go.darkwebsonar.io", "example.org"])
    ok &= check("a corroborated claim (2 sources) is not penalised",
                score.hot_score(st2, evs2, [], now=base)["leak_claim"], False)

    st3, evs3 = _claim_story("Everest Ransomware Group Claims PwC Breach",
                             ["cisa.gov"])
    ok &= check("an official primary source is never touched (.gov)",
                score.hot_score(st3, evs3, [], now=base)["leak_claim"], False)
    st3b, evs3b = _claim_story("Everest Ransomware Group Claims PwC Breach",
                               ["bleepingcomputer.com"])
    ok &= check("named reporting by a major outlet is never touched",
                score.hot_score(st3b, evs3b, [], now=base)["leak_claim"], False)

    st4, evs4 = _claim_story("Critical RCE Allegedly Exploited in GitLab",
                             ["vendor.example"], cves=["CVE-2026-99999"])
    ok &= check("an advisory-backed story is not a 'claim' (has a CVE)",
                score.hot_score(st4, evs4, [], now=base)["leak_claim"], False)

    st5, evs5 = _claim_story("Dealing with AI-generated extortion: a defensive "
                             "framework", ["recordedfuture.com"],
                             body="Ransomware groups claim victims daily.")
    ok &= check("a defensive explainer is not a claim (no claim in the headline)",
                score.hot_score(st5, evs5, [], now=base)["leak_claim"], False)

    # --- A7: covered-advisory re-report flood (2026-10-25 audit Issue 2 +
    # Rec 2, decision 18586e7f4b21). The zero-delta demotion only fired on 48h
    # of COMPLETE silence, so a story whose newest events merely restated an
    # advisory it already covers (the audit's PHP2Shell story: 339 events /
    # 159 sources, 9.10, top of the slate, demoted by hand three days running)
    # kept the echoes' velocity and decay anchor and ranked first. Subject
    # identity (SUBJECT_SHARE) closes it; the deltas still exempt.
    def _adv(eid, title, hours_before, cves=(), text=""):
        return {"event_id": eid, "published_at": iso(hours_before),
                "url": f"https://example.example/{eid}", "content_md": text,
                "kind": "original", "lang": "en", "source": "example.example",
                "title": title, "cves": list(cves)}

    php_title = "PHP warns admins of two critical flaws, emergency patches coming tomorrow"
    php_evs = [_adv("p0", php_title, 120, ["CVE-2026-99999"]),
               _adv("p1", "PHP2Shell: two critical RCE flaws in the PHP runtime",
                    114, ["CVE-2026-99999"], "PHP2Shell affects PHP 8.x."),
               _adv("p2", "PHP2Shell exploitation telemetry keeps climbing", 100,
                    (), "The PHP2Shell runtime flaw is unpatched."),
               _adv("p3", "PHP shares mitigation for new RCE vulnerability", 30,
                    (), "php2shell mitigation posted."),
               _adv("p4", "Important news! PHP2Shell is already being abused", 6,
                    (), "Make sure your systems are up to date.")]
    php = {"id": "php-flood", "title": php_title,
           "sources": ["example.example", "example.org"], "n_sources": 2,
           "cves": ["CVE-2026-99999"],
           "events": [{"event_id": e["event_id"], "label": "update"}
                      for e in php_evs],
           "last_seen": iso(6),
           "reddit_signal": {"posts": 0, "best_score": 0}}
    r_php = score.hot_score(php, {e["event_id"]: e for e in php_evs}, [],
                            now=base)
    ok &= check("a cve-covering story flooded by subject re-tells is demoted",
                r_php["zero_delta"], True)
    ok &= check("...and it drops below the digest hot gate (3.3)",
                r_php["score"] < 3.3, True)
    ok &= check("...earning no velocity from the re-tells",
                r_php["velocity"], 0.0)

    # ...but the newest event that carries a real development still keeps it
    php_dev_evs = php_evs[:4] + [_adv("p4", "PHP2Shell web shells planted on "
                                          "4,100 victims", 6, (), "php2shell.")]
    php_dev = dict(php, events=[{"event_id": e["event_id"], "label": "update"}
                                for e in php_dev_evs], last_seen=iso(6))
    r_php_dev = score.hot_score(php_dev, {e["event_id"]: e for e in php_dev_evs},
                                [], now=base)
    ok &= check("a re-tell carrying a NEW victim count blocks the demotion",
                (r_php_dev["zero_delta"], r_php_dev["score"] > r_php["score"]),
                (False, True))

    # scope guard: no covered advisory (no cve in the story's coverage) -> the
    # subject leg is silent, a breach/claim story keeps today's behaviour
    nb_evs = [_adv("n0", "Ticketmaster breach exposed 8.8 million records", 60),
              _adv("n1", "Regulators open an inquiry into the Ticketmaster "
                         "incident", 6)]
    nb = {"id": "nb", "title": "Ticketmaster breach exposed 8.8 million records",
          "sources": ["example.example"], "n_sources": 1, "cves": [],
          "events": [{"event_id": e["event_id"], "label": "update"}
                     for e in nb_evs],
          "last_seen": iso(6),
          "reddit_signal": {"posts": 0, "best_score": 0}}
    r_nb = score.hot_score(nb, {e["event_id"]: e for e in nb_evs}, [], now=base)
    ok &= check("a story covering no advisory is not demoted by the subject leg",
                r_nb["zero_delta"], False)

    # --- A8: cross-digest repeat demotion (2026-11-19 audit Rec 3,
    # decision 0ecd4d1a7dc8). The per-event legs cannot see that the digest
    # already demoted the same story on consecutive days: the 39-decision
    # logs of 11-17..20 carry 4/6/8/9 such stories and NONE was published or
    # promoted the next day. Pin one of them (operation-shadowcloud, streak
    # 2 on 11-19/11-20) with a bounded 25% cut and its own breakdown keys.
    def _streak_ev(eid, hours_before, title, cves=()):
        e = ev(eid, iso(hours_before), title)
        e["cves"] = list(cves)
        return e

    streak_slug = "operation-shadowcloud-cloud-service-based-backdoors-targeting-go"
    st_title = "CVE-2026-99999 zero-day ransomware hits cloud tenants"
    se0 = _streak_ev("sd0", 120, st_title, ["CVE-2026-99999"])
    # A genuine in-window development that names NO new CVE, actor, victim
    # count or IOC: the digest's repeat-demote verdict still stands.
    se1 = _streak_ev("sd1", 6, "Guidance issued for affected customers, "
                                 "advisory restated")
    se_story = {"id": streak_slug, "title": st_title,
                "sources": ["reuters.com", "securityweek.com",
                             "bleepingcomputer.com"], "n_sources": 3,
                "cves": ["CVE-2026-99999"],
                "events": [{"event_id": e["event_id"]} for e in (se0, se1)],
                "last_seen": iso(6),
                "reddit_signal": {"posts": 0, "best_score": 0}}
    se_events = {e["event_id"]: e for e in (se0, se1)}
    streak_plain = score.hot_score(se_story, se_events, [], now=base,
                                   demote_streaks={})
    streak_hit = score.hot_score(se_story, se_events, [], now=base,
                                 demote_streaks={streak_slug: 2})
    ok &= check("a 2-digest demote streak with no new discriminator cuts the score",
                (streak_hit["repeat_demote"], streak_hit["score"]
                 < streak_plain["score"]), (True, True))
    ok &= check("...by a bounded 25% with its own breakdown keys",
                (streak_hit["demote_streak"],
                 streak_hit["repeat_demote_penalty"]),
                (2, round(streak_plain["score"] * 0.25, 2)))
    ok &= check("a single demote is not a streak",
                score.hot_score(se_story, se_events, [], now=base,
                                demote_streaks={streak_slug: 1})
                ["repeat_demote"], False)
    # Every delta the other legs honour also disarms this one: no second
    # rule engine, just _StoryIndex's CVE/actor/victim/IOC facts.
    for name, title, extra_cves in (
            ("new CVE", "CVE-2026-99998 disclosed in a separate advisory",
             ["CVE-2026-99998"]),
            ("new actor", "Akira claims the intrusions", []),
            ("new victim count", "Cloud incident hits 4,100 victims", []),
            ("new IOC", "Operators used 8.8.8.8 for C2", [])):
        e_new = _streak_ev("sd1", 6, title, extra_cves)
        r_new = score.hot_score(
            se_story, {**se_events, "sd1": e_new}, [], now=base,
            demote_streaks={streak_slug: 2})
        ok &= check(f"{name} in the window disarms the streak penalty",
                    r_new["repeat_demote"], False)

    # Campaign aliases (2026-11-16 audit Issue 4 / Rec 4, decision
    # 16a609e24bf1): a wfx-loot re-tell of a GhostAction story must not look
    # like a NEW actor attribution at the re-report floors.
    import merge
    ga_title = "GhostAction campaign steals GitHub Actions secrets from GitHub users"
    wfx_title = "wfx-loot campaign steals GitHub Actions secrets from GitHub users"
    ga_disc = merge.title_discriminators(ga_title)
    wfx_disc = merge.title_discriminators(wfx_title)
    ok &= check("wfx-loot discriminators carry no literal ghostaction token",
                "ghostaction" in wfx_disc, False)
    ok &= check("alias table maps wfx-loot to the canonical actor",
                score._actor_tokens(wfx_disc, wfx_title), {"ghostaction"})
    ok &= check("prior GhostAction and new wfx-loot share one actor identity",
                score._actor_tokens(wfx_disc, wfx_title)
                & score._prior_actor_tokens([{"title": ga_title}]),
                {"ghostaction"})
    old_ev = ev("ga-old", iso(96), ga_title)
    new_ev = ev("wfx-new", iso(2), wfx_title)
    ok &= check("an aliased re-tell is a re-report, not a new development",
                score.is_rereport(new_ev, [old_ev],
                                  story_title=ga_title), True)

    # 2026-12-11 review of #256: aliasing a DISCRIMINATOR SET (rather than the
    # raw title) mapped the single words 'action'/'ghost'/'loot' to the
    # campaign, folding unrelated headlines into ghostaction and moving echo
    # flags on 38 titles. Aliases must match a whole phrase in the raw title.
    for bad_title in ("class action steals GitHub CI secrets",
                      "Ghost CMS zero-day exploit patched",
                      "GitHub Action RCE hits CI runners"):
        bad_disc = merge.title_discriminators(bad_title)
        ok &= check(f"no campaign alias for {bad_title!r}",
                    score._aliased_discriminators(bad_disc, bad_title),
                    bad_disc)
    generic_ev = ev("generic-new", iso(2),
                    "class action steals GitHub CI secrets")
    ok &= check("a generic 'action' headline is not demoted as an alias echo",
                score.is_rereport(generic_ev, [old_ev],
                                  subject_echo=False), False)

    # ── single-source count-only breach notice (2026-11-28 audit Rec 2,
    # decision 169cc755320c). A one-outlet notice whose whole reporting is a
    # victim/impact count, with no CVE, IOC, ATT&CK id, KEV or CVSS, stays
    # below the digest's 3.3 gate instead of spending an override slot.
    def _count_ev(eid, hours_ago, text, host="securityweek.com"):
        e = ev(eid, iso(hours_ago), text)
        e["source"] = host
        e["url"] = f"https://{host}/{eid}"
        e["title"] = text[:80]
        return e

    count_title = "100,000 Potentially Impacted by Colorado Data Breach"
    count_body = ("Colorado officials said approximately 100,000 individuals "
                  "notified; 2.1 million users of the state app affected.")
    co_ev = _count_ev("co1", 1, count_body)
    co_story = story("co-count-only", ["securityweek.com"], [],
                     count_title, [co_ev], iso(1))
    co_events = {"co1": co_ev}

    def _co_score(s, evs, factor):
        saved = score.COUNT_ONLY_FACTOR
        score.COUNT_ONLY_FACTOR = factor
        try:
            return score.hot_score(s, evs, [], now=base, demote_streaks={})
        finally:
            score.COUNT_ONLY_FACTOR = saved

    co_baseline = _co_score(co_story, co_events, 1.0)
    co_hit = _co_score(co_story, co_events, score.COUNT_ONLY_FACTOR)
    ok &= check("count-only notice would otherwise cross the 3.3 gate",
                co_baseline["score"] >= 3.3, True)
    ok &= check("single-source count-only notice loses its override slot",
                (co_hit["count_only"], co_hit["score"] < 3.3), (True, True))
    ok &= check("...by a bounded 25% shown in the breakdown",
                (co_hit["count_only_penalty"], co_hit["score"]),
                (round(co_baseline["score"] * 0.25, 2),
                 round(co_baseline["score"] * 0.75, 1)))

    cve_ev = _count_ev("co-cve", 1, count_body)
    cve_story = story("co-cve-grounded", ["securityweek.com"],
                      ["CVE-2026-99999"], count_title, [cve_ev], iso(1))
    cve_hit = _co_score(cve_story, {"co-cve": cve_ev},
                        score.COUNT_ONLY_FACTOR)
    ok &= check("single-source CVE-grounded story is unchanged",
                (cve_hit["count_only"], cve_hit["count_only_penalty"],
                 cve_hit["score"]),
                (False, 0.0, cve_hit["score"]))
    ok &= check("...and keeps its gate-clearing score",
                cve_hit["score"] >= 3.3, True)

    co_ev_a = _count_ev("co2a", 1, count_body, "securityweek.com")
    co_ev_b = _count_ev("co2b", 1, count_body, "bleepingcomputer.com")
    two_story = story("co-two-source", ["securityweek.com",
                                        "bleepingcomputer.com"], [],
                      count_title, [co_ev_a, co_ev_b], iso(1))
    two_hit = _co_score(two_story, {"co2a": co_ev_a, "co2b": co_ev_b},
                        score.COUNT_ONLY_FACTOR)
    two_base = _co_score(two_story, {"co2a": co_ev_a, "co2b": co_ev_b}, 1.0)
    ok &= check("two-source count-only story is unchanged",
                (two_hit["count_only"], two_hit["score"]),
                (False, two_base["score"]))

    # No IOC / no ATT&CK id and no CVSS/KEV: any grounded signal disarms it.
    for name, body in (
            ("an IOC", count_body + " C2 at 8.8.8.8"),
            ("an ATT&CK technique", count_body + " technique T1566"),
            ("a stated CVSS", count_body + " CVSS 9.8")):
        g_ev = _count_ev("co-g", 1, body)
        g_story = story("co-grounded", ["securityweek.com"], [],
                        count_title, [g_ev], iso(1))
        ok &= check(f"{name} disarms the count-only penalty",
                    _co_score(g_story, {"co-g": g_ev},
                              score.COUNT_ONLY_FACTOR)["count_only"], False)

    # ── stale-advisory recency anchor guard (2026-12-06 audit Issue 1 / Rec
    # 1). BerriAI LiteLLM's GHSA was disclosed 2026-10-27 (last real
    # development 2026-11-04); on 2026-12-06 a newly assigned CVE tag on
    # radar.offseq.com plus two habsmarthome.de /cve/<id> bot echoes tried to
    # re-anchor its 36h decay clock and 48h velocity at #1 (9.1) on day one.
    # A first-day guard must exclude those items and keep the stale advisory
    # below a genuinely new advisory, while a real fixed version or IOC still
    # earns normal recency.
    berri_now = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)

    def _berri_ev(eid, published, source, url, title, cves=(), body=""):
        return {"event_id": eid, "id": eid, "published_at": published,
                "source": source, "url": url, "title": title,
                "content_md": body, "cves": list(cves),
                "kind": "original", "lang": "en"}

    berri_real = [
        _berri_ev("desk:e72741e163ae", "2026-10-27T00:00:00Z", "github.com",
                  "https://github.com/BerriAI/litellm/security/advisories/GHSA-w4c7-34wj-hqm8",
                  "Unauthenticated file read leaks master key on Enterprise proxy"),
        _berri_ev("desk:32e467704c98", "2026-10-27T00:00:00Z", "newruntime.com",
                  "https://newruntime.com/posts/litellm-enterprise-proxy-flaw-let-unauthenticated-requests-leak-971578/",
                  "LiteLLM Enterprise proxy flaw let unauthenticated requests leak the master key (GHSA-w4c7-34wj-hqm8)"),
        _berri_ev("desk:ada4225800e2", "2026-10-28T11:01:29Z", "dailysecurityreview.com",
                  "https://dailysecurityreview.com/resources/litellm-patches-cvss-10-0-flaw-exposing-proxy-master-key/",
                  "LiteLLM Patches CVSS 10.0 Flaw Exposing Proxy Master Key"),
        _berri_ev("desk:9afc1f7d3ed6", "2026-10-29T00:00:00Z", "writeble.com",
                  "https://writeble.com/2026/10/29/litellm-enterprise-proxy-ghsa-w4c7-master-key-file-read",
                  "LiteLLM's Enterprise Proxy Let Unauthenticated Requests Pick Where Failure Logs Went, Master Key Included"),
        _berri_ev("desk:b0192d47332d", "2026-11-04T12:00:00Z", "spandock.com",
                  "https://www.spandock.com/blog/litellm-enterprise-proxy-unauthenticated-file-read",
                  "LiteLLM's Enterprise proxy could leak its master key to an unauthenticated request"),
        _berri_ev("masto:117737838568028133", "2026-12-06T06:00:41.000Z",
                  "radar.offseq.com",
                  "https://radar.offseq.com/threat/berriai-litellm-before-110310-1104x-before-11048-1105x-before-11056-and-1106x-before-11065-contains-7f80972176e1250e",
                  "CVE-2026-145672: CRITICAL vuln in BerriAI LiteLLM (Enterprise proxies) enables unauthenticated file reads",
                  ["CVE-2026-145672"],
                  "CVE-2026-145672: CRITICAL vuln in BerriAI LiteLLM before 1.103.10 "
                  "via Mastodon https://radar.offseq.com/threat/berriai-litellm"),
        _berri_ev("masto:117738071791634938", "2026-12-06T07:00:02.109Z",
                  "habsmarthome.de",
                  "https://habsmarthome.de/cve/CVE-2026-145672?utm_source=mastodon&utm_medium=social&utm_campaign=bot_cve",
                  "Critical vulnerability: CVE-2026-145672 (CVSS 10.0) BerriAI LiteLLM before 1.103.10",
                  ["CVE-2026-145672"],
                  "Critical vulnerability: CVE-2026-145672 (CVSS 10.0) "
                  "BerriAI LiteLLM before 1.103.10 via Mastodon "
                  "https://habsmarthome.de/cve/CVE-2026-145672?utm_campaign=bot_cve"),
        _berri_ev("masto:117738072226280568", "2026-12-06T07:00:08.745Z",
                  "habsmarthome.de",
                  "https://habsmarthome.de/cve/CVE-2026-145672?lang=en&utm_source=mastodon_en&utm_medium=social&utm_campaign=bot_cve",
                  "Critical vulnerability: CVE-2026-145672 (CVSS 10.0) BerriAI LiteLLM before 1.103.10",
                  ["CVE-2026-145672"],
                  "Critical vulnerability: CVE-2026-145672 (CVSS 10.0) "
                  "BerriAI LiteLLM before 1.103.10 via Mastodon "
                  "https://habsmarthome.de/cve/CVE-2026-145672?utm_campaign=bot_cve"),
    ]

    def _berri_story(sid, evs, title=None, cves=("CVE-2026-145672",)):
        return {"id": sid,
                "title": title or "CVE-2026-145672: critical unauthenticated file read in BerriAI LiteLLM enterprise proxies",
                "sources": ["radar.offseq.com", "github.com", "newruntime.com",
                            "dailysecurityreview.com", "writeble.com",
                            "spandock.com", "habsmarthome.de"],
                "n_sources": 7, "cves": list(cves),
                "events": [{"event_id": e["event_id"], "label": "update"}
                           for e in evs],
                "first_seen": evs[0]["published_at"],
                "last_seen": evs[-1]["published_at"],
                "reddit_signal": {"posts": 0, "best_score": 0}}

    berri_s = _berri_story("cve-2026-145672-critical-unauthenticated-file-read-in-berriai-li",
                           berri_real)
    berri_events = {e["event_id"]: e for e in berri_real}
    rb = score.hot_score(berri_s, berri_events, [], now=berri_now,
                         demote_streaks={})
    ok &= check("stale-advisory bot/CVE-tag echoes are flagged in the breakdown",
                (rb["stale_advisory_echo"], rb["stale_advisory_excluded"]),
                (True, 3))
    ok &= check("stale advisory earns no velocity and keeps decayed recency",
                (rb["velocity"], rb["recency"] < 0.3),
                (0.0, True))
    ok &= check("stale advisory drops below the digest hot gate (3.3)",
                rb["score"] < 3.3, True)

    # A genuinely new advisory of the same severity/breadth keeps full
    # velocity and recency, so the stale story cannot outrank it.
    fresh_anchor = _berri_ev("fresh:advisory", "2026-12-06T05:00:00Z",
                             "github.com",
                             "https://github.com/Example/proj/security/advisories/GHSA-aaaa-bbbb-cccc",
                             "Unauthenticated file read leaks master key on Enterprise proxy",
                             ["CVE-2026-99998"], "CVSS 10.0 unpatched flaw")
    fresh_evs = [fresh_anchor] + [
        _berri_ev(f"fresh:{i}", "2026-12-06T06:00:00Z",
                  f"outlet{i}.example",
                  f"https://outlet{i}.example/post",
                  f"CVE-2026-99998 CVSS 10.0 unauthenticated file read in the proxy {i}",
                  ["CVE-2026-99998"]) for i in range(6)]
    fresh_s = _berri_story("fresh-advisory", fresh_evs, cves=("CVE-2026-99998",))
    rf = score.hot_score(fresh_s, {e["event_id"]: e for e in fresh_evs}, [],
                         now=berri_now, demote_streaks={})
    ok &= check("a genuinely new advisory outranks the stale BerriAI story",
                (rf["stale_advisory_echo"], rb["score"] < rf["score"]),
                (False, True))

    # Positive control: a newly patched CVE with a real fixed version (or a
    # new IOC) on a 40-day-old advisory still receives normal recency.
    for name, body in (
            ("a real fixed version", "LiteLLM patched in 1.103.10, CVE-2026-145672 fixed"),
            ("a new IOC", "exploitation uses C2 at 8.8.8.8 for CVE-2026-145672")):
        patched_evs = berri_real[:5] + [
            _berri_ev("masto:117737838568028133",
                      "2026-12-06T06:00:41.000Z", "github.com",
                      "https://github.com/BerriAI/litellm/security/advisories/GHSA-w4c7-34wj-hqm8",
                      "LiteLLM release patches CVE-2026-145672",
                      ["CVE-2026-145672"], body)]
        ps = _berri_story("patched-cve", patched_evs)
        rp = score.hot_score(ps, {e["event_id"]: e for e in patched_evs}, [],
                             now=berri_now, demote_streaks={})
        ok &= check(f"a 40-day-old advisory with {name} is not flagged",
                    (rp["stale_advisory_echo"], rp["velocity"] > 0,
                     rp["recency"] > 0.8), (False, True, True))

    # Narrowness: the same bot echo inside 14 days of the primary advisory
    # is untouched (a fresh disclosure's CVE-bot pickup is normal velocity).
    young_evs = [dict(e, published_at="2026-12-01T00:00:00Z")
                 for e in berri_real[:5]]
    young_evs += [dict(e, published_at="2026-12-06T06:00:41.000Z" if i == 0
                       else "2026-12-06T07:00:02.109Z")
                  for i, e in enumerate(berri_real[5:7])]
    ys = _berri_story("young-advisory", young_evs)
    ry = score.hot_score(ys, {e["event_id"]: e for e in young_evs}, [],
                         now=berri_now, demote_streaks={})
    ok &= check("an advisory younger than 14 days is untouched by the guard",
                ry["stale_advisory_echo"], False)

    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
