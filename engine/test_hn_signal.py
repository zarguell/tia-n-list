#!/usr/bin/env python3
"""Hacker News community-signal suite — offline, no network.

Owner decision 2026-11-30 (fb5609a07032): while the reddit route is rebuilt,
HN is a second, independent community source at EQUAL weight. It is
signal-only: stories land in data/hn.json for score.hot_score's article_url
match (the existing flat +0.4), never as events, and no weight is changed.

Contracts pinned here:
  * mapping — external-url stories kept with the documented shape, text/self
    posts dropped;
  * window/cap — hn.json is trimmed to the newest HN_CAP entries inside the
    rolling HN_WINDOW_H window, merging with what is already published;
  * degraded — a fetch error leaves the previous hn.json untouched (never an
    empty file);
  * store.load_social_posts() includes hn.json;
  * scoring — an HN post matching a story URL yields exactly the same
    contribution as a reddit post.

Run: python3 engine/test_hn_signal.py   (exit 0 = pass)
"""
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone

ENGINE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ENGINE)
import ingest  # noqa: E402
import score   # noqa: E402
import store   # noqa: E402

FAILURES = []
NOW = datetime.now(timezone.utc)


def check(name, got, expect):
    ok = got == expect
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}"
          + ("" if ok else f"  got {got!r} want {expect!r}"))
    if not ok:
        FAILURES.append(name)
    return ok


def hit(oid, title, *, url=None, age_h=0.5, points=10, comments=2):
    return {"objectID": str(oid), "title": title, "url": url,
            "points": points, "num_comments": comments,
            "created_at_i": int((NOW - timedelta(hours=age_h)).timestamp()),
            "created_at": (NOW - timedelta(hours=age_h)).isoformat()}


EXTERNAL = hit(50700001, "Critical RCE in a gateway appliance",
               url="https://example.com/advisory")
SELF_POST = hit(50700002, "Ask HN: how do you triage?", url=None)


class Tmp:
    def __enter__(self):
        self.dir = tempfile.mkdtemp()
        self.data = os.path.join(self.dir, "data")
        os.makedirs(self.data)
        self.saved = (ingest.DATA, ingest.HN, ingest.fetch_hn, store.DATA,
                      ingest.HN_CAP, ingest.HN_WINDOW_H, ingest.HN_PAGES)
        ingest.DATA = self.data
        ingest.HN = os.path.join(self.data, "hn.json")
        store.DATA = self.data
        return self

    def __exit__(self, *a):
        (ingest.DATA, ingest.HN, ingest.fetch_hn, store.DATA,
         ingest.HN_CAP, ingest.HN_WINDOW_H, ingest.HN_PAGES) = self.saved
        return False


def fake_fetch(hits, calls=None):
    def fetch(page=0, **kw):
        if calls is not None:
            calls.append(page)
        return {"hits": [dict(h) for h in hits], "page": page}
    return fetch


def story_with_url(url):
    return {"id": "s1", "title": "Critical RCE in a gateway appliance",
            "sources": ["example.com"], "cves": [], "n_sources": 1,
            "events": [{"event_id": "e1", "label": "original"}],
            "last_seen": NOW.isoformat().replace("+00:00", "Z"),
            "reddit_signal": {"posts": 0, "best_score": 0}}, {
        "e1": {"event_id": "e1", "url": url,
               "published_at": (NOW - timedelta(hours=1)).isoformat().replace(
                   "+00:00", "Z"),
               "content_md": "", "kind": "original", "lang": "en",
               "source": "example.com", "title": "x"}}


def main():
    print("== mapping: external url kept, text/self post dropped")
    with Tmp() as tmp:
        calls = []
        ingest.fetch_hn = fake_fetch([EXTERNAL, SELF_POST], calls)
        st = {}
        n = ingest.ingest_hn(st)
        posts = json.load(open(ingest.HN))
        check("one post published", n, 1)
        check("self/text post dropped", [p["id"] for p in posts],
              ["hn:50700001"])
        p = posts[0]
        check("id shape", p["id"], "hn:50700001")
        check("article_url", p["article_url"], "https://example.com/advisory")
        check("title", p["title"], "Critical RCE in a gateway appliance")
        check("points", p["points"], 10)
        check("comments", p["comments"], 2)
        check("source tag", p["source"], "hn")
        check("published_at is ISO-Z", p["published_at"].endswith("Z"), True)
        check("state records the fetch",
              (st["hn_last_fetch"]["source"], st["hn_last_fetch"]["ok"],
               st["hn_last_fetch"]["posts"]), ("hn-algolia", 1, 1))
        check("single short page stops paging", calls, [0])
        check("no events directory was written",
              os.path.exists(os.path.join(tmp.data, "events")), False)

    print("== window trim: entries older than 72h are dropped on merge")
    with Tmp() as tmp:
        stale = {"id": "hn:1", "title": "old", "article_url": "https://a.example/1",
                 "points": 1, "comments": 0, "source": "hn",
                 "published_at": (NOW - timedelta(hours=100)).isoformat().replace(
                     "+00:00", "Z")}
        recent = {"id": "hn:2", "title": "recent",
                  "article_url": "https://a.example/2", "points": 1,
                  "comments": 0, "source": "hn",
                  "published_at": (NOW - timedelta(hours=30)).isoformat().replace(
                      "+00:00", "Z")}
        json.dump([stale, recent], open(ingest.HN, "w"))
        ingest.fetch_hn = fake_fetch([EXTERNAL])
        n = ingest.ingest_hn({})
        ids = [p["id"] for p in json.load(open(ingest.HN))]
        check("100h-old entry trimmed, 30h-old kept, fresh merged",
              ids, ["hn:50700001", "hn:2"])
        check("published count", n, 2)

    print("== cap: hn.json holds at most the newest HN_CAP entries")
    with Tmp() as tmp:
        ingest.HN_CAP = 3
        many = [hit(60000000 + i, f"story {i}", url=f"https://a.example/{i}",
                    age_h=0.1 * i) for i in range(6)]
        ingest.fetch_hn = fake_fetch(many)
        n = ingest.ingest_hn({})
        got = json.load(open(ingest.HN))
        check("capped at HN_CAP", (n, len(got)), (3, 3))
        check("newest first", [p["title"] for p in got],
              ["story 0", "story 1", "story 2"])

    print("== paging: short page stops, full pages continue up to HN_PAGES")
    with Tmp() as tmp:
        calls = []
        ingest.HN_PER_PAGE = 2
        full = [hit(70000000 + i, f"s{i}", url=f"https://a.example/{i}")
                for i in range(2)]
        ingest.fetch_hn = fake_fetch(full, calls)
        ingest.ingest_hn({})
        check("stops at the page budget", calls, [0, 1, 2, 3, 4])
        calls.clear()
        ingest.fetch_hn = fake_fetch(full[:1], calls)
        ingest.ingest_hn({})
        check("short page ends paging", calls, [0])

    print("== degraded: fetch error keeps the previous hn.json untouched")
    with Tmp() as tmp:
        json.dump([{"id": "hn:keep", "title": "Keep",
                    "article_url": "https://example.com/keep",
                    "published_at": NOW.isoformat().replace("+00:00", "Z")}],
                  open(ingest.HN, "w"))
        before = os.stat(ingest.HN).st_mtime_ns

        def boom(page=0, **kw):
            raise OSError("connection reset")

        ingest.fetch_hn = boom
        st = {}
        n = ingest.ingest_hn(st)
        check("nothing published", n, 0)
        check("previous file intact", [p["id"] for p in
                                       json.load(open(ingest.HN))], ["hn:keep"])
        check("file untouched on disk", os.stat(ingest.HN).st_mtime_ns, before)
        check("degraded recorded",
              (st["hn_last_fetch"]["ok"], st["hn_last_fetch"]["errors"]), (0, 1))

    print("== degraded with no previous file: nothing is written at all")
    with Tmp() as tmp:
        ingest.fetch_hn = lambda page=0, **kw: (_ for _ in ()).throw(
            OSError("dns failure"))
        ingest.ingest_hn({})
        check("no empty hn.json", os.path.exists(ingest.HN), False)

    print("== store.load_social_posts() includes hn.json")
    with Tmp() as tmp:
        json.dump([{"id": "hn:9", "article_url": "https://c.example/9",
                    "source": "hn"}], open(ingest.HN, "w"))
        json.dump([{"id": "r1", "article_url": "https://a.example/1"}],
                  open(os.path.join(tmp.data, "reddit.json"), "w"))
        got = store.load_social_posts()
        check("hn + reddit combined", sorted(p["id"] for p in got),
              ["hn:9", "r1"])

    print("== scoring: an HN match yields the same +0.4 as a reddit match")
    url = "https://example.com/advisory"
    s, events = story_with_url(url)
    reddit_post = {"id": "rd:1", "article_url": url, "sub": "netsec"}
    hn_post = {"id": "hn:1", "article_url": url, "source": "hn"}
    base = score.hot_score(s, events, [], now=NOW)
    with_reddit = score.hot_score(s, events, [reddit_post], now=NOW)
    with_hn = score.hot_score(s, events, [hn_post], now=NOW)
    check("no social match -> 0 community", base["reddit"], 0.0)
    check("reddit match -> +0.4", with_reddit["reddit"], 0.4)
    check("hn match -> +0.4 (equal weight)", with_hn["reddit"], 0.4)
    check("identical total score", with_hn["score"], with_reddit["score"])
    check("hn adds nothing extra to the base",
          round(with_hn["score"] - base["score"], 1), 0.4)

    print()
    if FAILURES:
        print(f"FAILED: {len(FAILURES)}: {FAILURES}")
        sys.exit(1)
    print("ALL PASS")


if __name__ == "__main__":
    main()
