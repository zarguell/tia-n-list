# Reddit collector: Arctic Shift lag accepted as a standing constraint

Owner decision `1807ce965659` (2026-12-18 audit Issue 4, minor).

Make no code change: `engine/ingest.py` is untouched. The Arctic Shift lag
(22h as of 2026-12-18) and the intermittent HTTP 422s are accepted as the
standing constraint. The collector already serves cached signal, keeps the
last good posts in `reddit.json`, and logs `reddit DEGRADED` each hour for
visibility. Do not delete `reddit.json`, do not change `REDDIT_STALE_H`, and
do not skip any sub.

## Re-probe

One week from today, re-probe with this command from a tia-n-list checkout:

```bash
python3 -c "import sys; sys.path.insert(0,'engine'); import ingest, json; p=ingest.fetch_arctic('netsec'); print(max(float(x['created_utc']) for x in p['data']))"
```

Convert the newest `created_utc` to age. If the newest post is still older
than 6h, reopen this card and run option b instead.
