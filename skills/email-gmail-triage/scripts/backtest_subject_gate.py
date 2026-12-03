#!/usr/bin/env python3
"""Backtest a subject regex against every stored (from, subject) in triage state.

Read-only: never calls Gmail and never writes the state file. Use it before
shipping a new subject gate to see how many historical emails would flip.

Usage:
  python3 scripts/backtest_subject_gate.py '<regex>'
  python3 scripts/backtest_subject_gate.py '<regex>' --normalized
  python3 scripts/backtest_subject_gate.py '<regex>' --target ReadLater --all
  python3 scripts/backtest_subject_gate.py '<regex>' --state /path/to/state.json

Default matches the string categorize() calls `subject`: lowercased, whitespace
collapsed, punctuation kept. --normalized applies gmail_triage.normalize_subject()
instead, for gates that match on `subject_norm` (renewal, security).
"""
import argparse
import importlib.util
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path

DEFAULT_STATE = Path.home() / ".hermes" / "scripts" / "gmail_triage_state.json"
DEFAULT_TRIAGE = Path.home() / ".hermes" / "scripts" / "gmail_triage.py"


def load_normalizer():
    """Return gmail_triage.normalize_subject, or a local fallback."""
    path = os.environ.get("GMAIL_TRIAGE_PATH", str(DEFAULT_TRIAGE))
    try:
        spec = importlib.util.spec_from_file_location("gt_backtest", path)
        gt = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gt)
        return gt.normalize_subject
    except Exception as exc:  # keep the probe usable without the real script
        print(f"[warn] using fallback normalizer ({exc})", file=sys.stderr)
        return lambda s: re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("pattern", help="Python regex to test against subjects")
    ap.add_argument("--state", default=str(DEFAULT_STATE))
    ap.add_argument("--target", default="Auto-filed",
                    help="category a match should have (default: Auto-filed)")
    ap.add_argument("--normalized", action="store_true",
                    help="match against normalize_subject() output instead")
    ap.add_argument("--all", action="store_true", help="show every match, not only flips")
    args = ap.parse_args()

    rx = re.compile(args.pattern)
    normalize = load_normalizer() if args.normalized else None

    data = json.loads(Path(args.state).read_text())
    entries = data.get("processed_ids") or []
    rows, legacy = [], 0
    for entry in entries:
        if isinstance(entry, str):
            legacy += 1
            continue
        if not isinstance(entry, dict) or not entry.get("subject"):
            continue
        subj = " ".join(str(entry["subject"]).split()).lower()
        if normalize:
            subj = normalize(subj)
        rows.append((subj, entry))

    hits = [(s, e) for s, e in rows if rx.search(s)]
    flips = [(s, e) for s, e in hits if e.get("category") != args.target]

    print(f"entries={len(entries)} usable={len(rows)} legacy_str={legacy} matches={len(hits)}")
    print(f"categories: {dict(Counter(e.get('category', '?') for _, e in hits))}")
    print(f"flips to {args.target}: {len(flips)}")
    for _, e in (hits if args.all else flips):
        print(f"  {str(e.get('category', '?')):10s} {str(e.get('from', ''))[:45]:45s} | {str(e['subject'])[:90]}")
    if legacy:
        print("note: legacy string entries carry no subject and cannot be backtested",
              file=sys.stderr)


if __name__ == "__main__":
    main()
