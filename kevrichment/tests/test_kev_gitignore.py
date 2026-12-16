"""Rejected KEV records stay as working data, never publishable content.

cronman/lib/kevguard.quarantine_records() moves a record that failed the KEV
gate into kevrichment/data/quarantine/ so kevrichment/main.py re-researches it.
The path must be ignored: a repo-wide add must not commit a record the gate
withheld (the 2026-11-18 Perforce Puppet Enterprise rejection is still there).
"""
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
RECORD = ("kevrichment/data/quarantine/"
          "CVE-2026-115731.20261118T203353Z.json")


def test_quarantine_record_is_ignored_not_committed():
    ignored = subprocess.run(
        ["git", "-C", str(REPO), "check-ignore", "-q", "--", RECORD],
        capture_output=True, text=True)
    assert ignored.returncode == 0, (
        f"{RECORD} must be ignored: {ignored.stderr.strip()}")

    tracked = subprocess.run(
        ["git", "-C", str(REPO), "ls-files", "--", RECORD],
        capture_output=True, text=True)
    assert tracked.returncode == 0, tracked.stderr.strip()
    assert tracked.stdout.strip() == ""
