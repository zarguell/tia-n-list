#!/usr/bin/env python3
"""Digest summary-echo render guard (2026-11-28 audit Issue 1 / Rec 1).

The 11-28 repair copied the deck's 430-character summary into the body's
opening paragraph; daily.html prints the summary as .lead AND the body
verbatim, so the same paragraph shipped twice. The guard drops a leading body
paragraph equal to meta.summary (whitespace-normalized) at RENDER time only.

This suite pins three cases with the real stored digests:
  1. 2026-11-28 renders the paragraph once (and opens on its [NEW] entry);
  2. a 2026-11-27-shaped pair renders byte-identically to the old path;
  3. neither stored .md nor .json changes after the render.

Run: python3 engine/test_ssg_digest_summary_echo.py  (exit 0 = pass)
"""
import hashlib
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ssg  # noqa: E402

DIGESTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "data", "digests")


def check(name, got, expect, detail=""):
    ok = got == expect
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}: got {got!r} want {expect!r} {detail}")
    return ok


def digest_pair(date):
    with open(os.path.join(DIGESTS_DIR, date + ".md")) as f:
        body = f.read()
    with open(os.path.join(DIGESTS_DIR, date + ".json")) as f:
        meta = json.load(f)
    return body, meta


def analysis_html(body, summary=None):
    """The ssg digest render path; summary=None reproduces the old path."""
    if summary is not None:
        body = ssg.strip_summary_echo(ssg.strip_provenance(body), summary)
    return ssg.digest_markers_html(
        ssg.sanitize(ssg.md_to_html(body, output_format="html5")))


def daily_page(date, meta, html):
    """Render exactly what ssg.main() writes to daily/<date>/index.html."""
    return ssg.render("daily.html", active="daily",
                      og_url=ssg.site_url(f"daily/{date}/"), digest={
        "date": date,
        "headline": meta.get("headline") or f"Daily threat landscape — {date}",
        "summary": meta.get("summary", ""),
        "analysis_html": html,
        "stories": [],
    })


def main():
    ok = True
    stored = {}
    for date in ("2026-11-27", "2026-11-28"):
        for ext in (".md", ".json"):
            path = os.path.join(DIGESTS_DIR, date + ext)
            with open(path, "rb") as f:
                stored[path] = f.read()

    # 1. The canonical 11-28 echo: one deck lead, no echoed body paragraph.
    body28, meta28 = digest_pair("2026-11-28")
    summary28 = meta28["summary"]
    ok &= check("2026-11-28 summary is 430 characters", len(summary28), 430)
    ok &= check("body opens on the echoed summary",
                " ".join(body28.split("\n\n", 1)[0].split()) == summary28, True)
    html28 = analysis_html(body28, summary28)
    page28 = daily_page("2026-11-28", meta28, html28)
    ok &= check("430-char paragraph renders exactly once in the daily page",
                page28.count(summary28), 1)
    ok &= check("lead paragraph phrase appears once",
                page28.count("Today adds eight new items"), 1)
    ok &= check("body no longer opens with the echo", summary28 not in html28, True)
    ok &= check("body opens on its first [NEW] story",
                html28.lstrip().startswith("<p><span class=\"dg-badge dg-new\">NEW"),
                True, html28[:90])

    # Whitespace normalization is applied to the comparison, not the prose.
    ok &= check("whitespace-only differences still count as an echo",
                ssg.strip_summary_echo(summary28.replace(" ", "  ") + "\n\n[NEW] rest\n",
                                       summary28), "[NEW] rest\n")
    ok &= check("a later repeat is not dropped",
                ssg.strip_summary_echo("[NEW] first\n\n" + summary28 + "\n", summary28),
                "[NEW] first\n\n" + summary28 + "\n")

    # 2. 2026-11-27-shaped pair: identical bytes old path vs guarded path.
    body27, meta27 = digest_pair("2026-11-27")
    ok &= check("2026-11-27 first paragraph differs from its summary",
                " ".join(body27.split("\n\n", 1)[0].split()) == meta27["summary"],
                False)
    legacy_html27 = analysis_html(body27)
    guarded_html27 = analysis_html(body27, meta27["summary"])
    ok &= check("2026-11-27 analysis HTML unchanged", guarded_html27, legacy_html27)
    ok &= check("2026-11-27 daily page unchanged",
                daily_page("2026-11-27", meta27, guarded_html27),
                daily_page("2026-11-27", meta27, legacy_html27))

    # 3. Render-time only: the stored pair is the fixture, never the target.
    for path, before in stored.items():
        with open(path, "rb") as f:
            now = f.read()
        ok &= check(f"{os.path.basename(path)} unchanged after render",
                    hashlib.sha256(now).hexdigest(),
                    hashlib.sha256(before).hexdigest())

    print("ALL PASS" if ok else "FAILURES")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
