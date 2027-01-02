# Tia N. List

Story-centric cybersecurity news and remediation tracker. Stories are
first-class entities with timelines (original reporting → updates from multiple
outlets), hot-scored by a custom static site generator (no Hugo), and published
with RSS feeds, a CTI/detection tier, an enriched KEV catalog and a
vendor-patch tracker.

Everything is static: the hourly jobs commit data, CI renders the site from that
data on every push, and GitHub Pages serves it.

## What's on the site

| Path | What it is |
|---|---|
| `/` `/stories/` | Hot ranking, then the full archive — every story with its timeline |
| `/daily/` | Daily briefs: landscape analysis plus the stories that moved |
| `/kev/` | CISA KEV + ENISA EU KEV catalog, enriched per CVE (PoC, exploitation preconditions, SSVC, BOD 26-04 timelines, hunting hypotheses), annotated with which list(s) each CVE is on |
| `/kev/deadlines/` | Remediation deadline board — every KEV entry counting down to CISA's due date (EU-only entries have no CISA due date), bucketed past-due / ≤2d / ≤7d / ≤30d |
| `/kev/candidates/` | Exploited CVEs neither CISA KEV nor EU KEV has listed yet |
| `/cti/` | ATT&CK coverage matrix, per-case detections (Sigma/SPL/KQL/YARA), IOC sets and immutable daily STIX snapshots |
| `/megapatch/` | Vendor patch trackers (Microsoft, Adobe, Oracle, Cisco, Red Hat, SUSE, Siemens): per-release CVE tables with filtering, vendor-advisory links and an all-fields CSV export |
| `/feeds/sources/` | Every publication and official CERT feed we poll, with 30-day activity — and the list itself as a downloadable OPML |
| `/methodology/` `/about/` | How the process works, and why it exists |

## Structure

- `engine/ssg.py` — site generator (logic only; all markup in `engine/templates/`)
- `engine/templates/` — Jinja2 templates + design system (`style.css`, light default, dark toggle)
- `engine/kev.py` — `/kev/` section: dashboard, deadline board, per-CVE pages, candidates, pipeline/schema pages
- `engine/megapatch.py` — `/megapatch/` section: release pages, tracker indexes, per-release JSON
- `engine/cti.py`, `engine/ioc.py`, `engine/sigma.py` — ATT&CK matrix, IOC extraction, detection-variant derivation
- `engine/ingest.py` — hourly RSS polling of `engine/feeds/cyber.opml` (the curated cyber source list) + Reddit/X/Mastodon legs
- `engine/merge.py`, `engine/triage.py`, `engine/score.py` — clustering, editorial decisions, hot scoring
- `engine/store.py` — the one loader for the event store (content is markdown, metadata is JSON)
- `engine/stage_pages.py` — stages only the published surface for the Pages artifact and fails the build on a dangling reference
- `engine/feeds/cyber.opml` — the source list the ingest pass polls, published at `/feeds/sources/`

Data lives beside the code:

- `engine/data/events/<id>.json` + `<id>.md` — the article store (markdown body, JSON metadata)
- `engine/data/stories/<id>.json` — story metadata and ordered event refs
- `engine/data/{analysis,digests,cti,audit}…` — analyst prose, daily briefs, CTI records, audit reports
- `kevrichment/data/cves/CVE-*.json` — per-CVE enrichment (CISA KEV + EU KEV membership in
  `kev_lists`, `eu_kev_id`, per-list dates); `index.json` feeds the dashboard;
  `epss-history.json` is the compact 21-day EPSS series the CVE pages chart
- `engine/data/megapatch/<track>/<release>.json` — normalized vendor releases

Settled reference conditions (owner decisions that later audits should not
re-raise as rot) live in `known-ref-states.md`.

### IOC curation: candidates are a review queue, not a published backlog

IOC handling is deliberately two-stage:

- `engine/ioc.py` extracts observables from every event in our curated coverage
  on each CTI pass and diffs them against `engine/data/iocs-curated.json`. The
  difference is written to `engine/data/iocs-candidates.json`.
- `/cti/iocs/` and its JSON/CSV/TXT/STIX exports render ONLY
  `engine/data/iocs-curated.json`. A candidate is not an indicator we stand
  behind until an analyst has read its source story, judged it to be attacker
  infrastructure rather than a product name, source link, version string or
  prose fragment, and recorded a one-line `reason`.

So candidates outnumbering the published feed is the normal steady state, not
an undrained backlog: extraction is high-recall and unbounded (every pass adds
whatever its new stories mention), while promotion is deliberately low-recall
and capped — the daily CTI pass (cronman `prompts/cti-pass.md`) judges at most
60 candidates per run, "precision over recall — when in doubt, drop". The
candidate file grows when coverage grows; the curated set grows at the review
rate, and a candidate that keeps failing review stays in the queue rather than
being silently promoted. Publishing the candidate file directly is the one
thing this pipeline must not do: it is how source links, victim brands and
version numbers end up in a feed defenders are expected to trust.

## Regenerate

```bash
uv venv ~/.local/venvs/tia-engine && uv pip install jinja2 "markdown==3.10.3" bleach
~/.local/venvs/tia-engine/bin/python engine/ssg.py            # full site
~/.local/venvs/tia-engine/bin/python engine/ssg.py --kev      # /kev/ only (automation pre-push verify)
~/.local/venvs/tia-engine/bin/python engine/ssg.py --megapatch  # /megapatch/ only
~/.local/venvs/tia-engine/bin/python engine/ssg.py --lint-only  # source-level lints, no render
```

A full build also derives the Sigma/Splunk/KQL variants, which needs the pinned
detection stack (`sigma-cli`, `pysigma`, `pyparsing`, the Splunk/Kusto backends,
`yara-x` — exact pins in `.github/workflows/site-deploy.yml`). Without it the
build skips derivation and only re-renders committed variants.

Generated site lands at the repo root (GitHub Pages serves `/`; all generated
paths are gitignored). CI builds on every push and fails on any lint violation:
link resolution, path-absolute URLs, chip contents, CTI joins, Sigma parity,
YARA, prose.

## Pipeline

The schedule that drives this repo is [cronman](https://github.com/zarguell/cronman-core),
a small scheduled-job framework built around deterministic cron jobs with
bounded agent steps where judgment is needed. The framework core is public;
the site-specific job definitions, prompts, and configuration stay private.
The pipeline runs hourly ingest → merge → triage → analysis → publish, a KEV
catalog watch, daily KEV enrichment and EPSS refresh, plus supporting digest
and maintenance jobs. Every job commits data here; CI does the rendering.

## Tests

```bash
.venv/bin/python -m pytest kevrichment/tests       # pipeline + site unit tests
for f in engine/test_*.py; do python3 "$f" || break; done   # engine contract suites
NODE_PATH=… node engine/tests/verify-kev.js        # jsdom suites (CI runs these)
```

<!-- ci PR smoke test: exercises the pull_request workflow; this PR is closed unmerged -->
