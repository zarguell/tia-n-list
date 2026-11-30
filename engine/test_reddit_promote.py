#!/usr/bin/env python3
"""Reddit promotion regression suite — link-posts must become events
(queued for merge like RSS entries), self-posts stay signal-only.

Background (2026-09-08): reddit was demoted to a hot-score subsignal
(reddit.json only). Promoted to a full source: ingest_reddit now writes
events (rd:<id>) for posts with an outbound article link so reddit
pickups land in story timelines and genuinely-new links become story
candidates — same treatment as X (x-collector) and miniflux.

Route (owner decision 2026-11-30, c27e72ce7117): Reddit's own .rss
endpoints are gone (404/429) and OAuth is off the table, so the leg reads
the Arctic Shift archive. Because that is a THIRD-PARTY archive, the leg
fails safe: a failed call, or a sub whose newest post is older than
REDDIT_STALE_H, keeps the cached snapshot for that sub and never writes a
stale or empty file.

No network: every case injects ingest.fetch_arctic.

Run: python3 engine/test_reddit_promote.py   (exit 0 = pass)
"""
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ingest  # noqa: E402

FAILURES = []
NOW = datetime.now(timezone.utc)


def check(name, got, expect):
    ok = got == expect
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}"
          + ("" if ok else f"  got {got!r} want {expect!r}"))
    if not ok:
        FAILURES.append(name)


def post(pid, title, *, url=None, dest=None, is_self=False, age_h=0.5,
         selftext=""):
    """One Arctic Shift post record (fields the leg reads)."""
    return {"name": pid, "id": pid.split("_", 1)[-1], "title": title,
            "url": url, "url_overridden_by_dest": dest, "is_self": is_self,
            "selftext": selftext,
            "subreddit": "cybersecurity",
            "created_utc": int((NOW - timedelta(hours=age_h)).timestamp())}


LINK_POST = post("t3_abc123", "Vendor discloses critical RCE in gateway appliance",
                 url="https://example.com/advisory",
                 dest="https://example.com/advisory")
SELF_POST = post("t3_def456", "Discussion: is a career in IR still worth it?",
                 url="https://www.reddit.com/r/cybersecurity/comments/xyz",
                 is_self=True)


class Tmp:
    def __enter__(self):
        self.dir = tempfile.mkdtemp()
        self.data = os.path.join(self.dir, "data")
        self.events = os.path.join(self.data, "events")
        os.makedirs(self.events)
        self.saved = (ingest.DATA, ingest.EVENTS, ingest.STATE,
                      ingest.QUEUE, ingest.REDDIT, ingest.REDDIT_SUBS,
                      ingest.fetch_arctic)
        ingest.DATA = self.data
        ingest.EVENTS = self.events
        ingest.STATE = os.path.join(self.data, "state.json")
        ingest.QUEUE = os.path.join(self.data, "new-events.json")
        ingest.REDDIT = os.path.join(self.data, "reddit.json")
        ingest.REDDIT_SUBS = ("cybersecurity",)
        return self

    def __exit__(self, *a):
        (ingest.DATA, ingest.EVENTS, ingest.STATE, ingest.QUEUE,
         ingest.REDDIT, ingest.REDDIT_SUBS, ingest.fetch_arctic) = self.saved
        return False


def fake_fetch(posts, calls=None):
    def fetch(sub, **kw):
        if calls is not None:
            calls.append(sub)
        return {"data": [dict(p) for p in posts]}
    return fetch


def main():
    global FAILURES

    print("== external-link mapping: link post promoted, self post signal-only")
    with Tmp() as tmp:
        ingest.fetch_arctic = fake_fetch([LINK_POST, SELF_POST])
        st = ingest.load_state()
        n, ids = ingest.ingest_reddit(st)
        check("posts fetched", n, 2)
        check("one event promoted", ids, ["rd:t3_abc123"])
        ev = json.load(open(os.path.join(tmp.events, "rd:t3_abc123.json")))
        check("event url = url_overridden_by_dest", ev["url"],
              "https://example.com/advisory")
        check("event id keeps the Atom form (rd:t3_<id>)", ev["id"],
              "rd:t3_abc123")
        check("event source = article domain", ev["source"], "example.com")
        check("event kind pending", ev["kind"], "pending")
        check("event published_at from created_utc",
              ev["published_at"].endswith("Z"), True)
        check("self post did NOT become an event",
              os.path.exists(os.path.join(tmp.events, "rd:t3_def456.json")),
              False)
        sig = json.load(open(ingest.REDDIT))
        check("both posts in signal file", len(sig), 2)
        check("signal keeps sub tag", sig[0].get("sub"), "cybersecurity")
        check("self post has no article_url",
              [p["article_url"] for p in sig if p["id"] == "t3_def456"], [None])
        check("event md written",
              os.path.exists(os.path.join(tmp.events, "rd:t3_abc123.md")), True)
        check("state records source + newest age",
              (st["reddit_last_fetch"]["source"],
               st["reddit_last_fetch"]["newest_age_min"]), ("arctic-shift", 30.0))
        check("seen-ring recorded", st["seen_reddit"], ["t3_abc123", "t3_def456"])

        print("== second run: seen dedupe — nothing re-promoted")
        ingest.save_state(st)  # main() persists the watermark between runs
        st = ingest.load_state()
        n2, ids2 = ingest.ingest_reddit(st)
        check("no new posts on rerun", n2, 0)
        check("no new events on rerun", ids2, [])

    print("== fallback url: non-self post without url_overridden_by_dest")
    with Tmp() as tmp:
        p = post("t3_fb1", "Researcher posts PoC",
                 url="https://research.example/poc", is_self=False)
        ingest.fetch_arctic = fake_fetch([p])
        n, ids = ingest.ingest_reddit({})
        check("fallback url promoted", ids, ["rd:t3_fb1"])

    print("== non-external target: a non-self post pointing at reddit is signal-only")
    with Tmp() as tmp:
        p = post("t3_fb2", "Crosspost", url="https://www.reddit.com/r/netsec/x",
                 is_self=False)
        ingest.fetch_arctic = fake_fetch([p])
        n, ids = ingest.ingest_reddit({})
        check("reddit-hosted target not promoted", ids, [])
        check("still in the signal layer", n, 1)

    print("== stale response (newest post > 6h): cached snapshot kept, no write")
    with Tmp() as tmp:
        cached = [{"id": "t3_old", "title": "Old hot post", "sub": "cybersecurity",
                   "article_url": "https://example.com/old",
                   "published_at": "2026-11-30T00:00:00Z"}]
        json.dump(cached, open(ingest.REDDIT, "w"))
        before = os.stat(ingest.REDDIT).st_mtime_ns
        ingest.fetch_arctic = fake_fetch(
            [post("t3_stale1", "Stale post", dest="https://example.com/stale",
                  age_h=8.0)])
        st = {}
        n, ids = ingest.ingest_reddit(st)
        check("stale sub produces no new event", ids, [])
        check("cached snapshot re-published", n, 1)
        check("file still holds the cached snapshot (not the stale one)",
              [p["id"] for p in json.load(open(ingest.REDDIT))], ["t3_old"])
        check("degraded run counted as an error",
              st["reddit_last_fetch"]["errors"], 1)
        check("ok count reflects the degraded sub",
              st["reddit_last_fetch"]["ok"], 0)
        check("newest age not reported for a stalled archive",
              st["reddit_last_fetch"]["newest_age_min"], None)
        check("stats recorded (source + ok/errors only)",
              sorted(st["reddit_last_fetch"]),
              ["errors", "newest_age_min", "ok", "source"])
        check("file untouched on disk", os.stat(ingest.REDDIT).st_mtime_ns,
              before)

    print("== API error -> degraded, previous file kept, never blanked")
    with Tmp() as tmp:
        cached = [{"id": "t3_keep", "title": "Keep me",
                   "sub": "cybersecurity",
                   "article_url": "https://example.com/keep",
                   "published_at": "2026-11-30T00:00:00Z"}]
        json.dump(cached, open(ingest.REDDIT, "w"))

        def boom(sub, **kw):
            raise OSError("connection reset")

        ingest.fetch_arctic = boom
        st = {}
        n, ids = ingest.ingest_reddit(st)
        check("no events on a dead source", ids, [])
        check("cached post survives", [p["id"] for p in
                                       json.load(open(ingest.REDDIT))],
              ["t3_keep"])
        check("degraded recorded", st["reddit_last_fetch"]["errors"], 1)

    print("== API error with NO cached file: nothing is written at all")
    with Tmp() as tmp:
        ingest.fetch_arctic = lambda sub, **kw: (_ for _ in ()).throw(
            OSError("dns failure"))
        st = {}
        n, ids = ingest.ingest_reddit(st)
        check("no empty reddit.json", os.path.exists(ingest.REDDIT), False)
        check("nothing published", n, 0)

    print("== an empty payload is degraded, not a blank write")
    with Tmp() as tmp:
        json.dump([{"id": "t3_seed", "sub": "cybersecurity",
                    "article_url": "https://example.com/seed"}],
                  open(ingest.REDDIT, "w"))
        ingest.fetch_arctic = fake_fetch([])
        n, ids = ingest.ingest_reddit({})
        check("empty response keeps the snapshot",
              [p["id"] for p in json.load(open(ingest.REDDIT))], ["t3_seed"])

    print("== the two subs share one promotion pass (no double events)")
    with Tmp() as tmp:
        ingest.REDDIT_SUBS = ("cybersecurity", "netsec")
        real_sleep = ingest.time.sleep
        ingest.time.sleep = lambda s: None
        try:
            ingest.fetch_arctic = fake_fetch([LINK_POST])
            n, ids = ingest.ingest_reddit({})
        finally:
            ingest.time.sleep = real_sleep
        check("same article from both subs promotes once",
              ids, ["rd:t3_abc123"])
        check("seen-ring dedupe keeps one signal entry per post id", n, 1)

    print()
    if FAILURES:
        print(f"FAILED: {len(FAILURES)}: {FAILURES}")
        sys.exit(1)
    print("ALL PASS")


if __name__ == "__main__":
    main()
