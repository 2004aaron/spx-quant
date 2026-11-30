"""Side-by-side check for the cutover: the Lambda's parallel run against the old runner's log, one slot.

    python cloud/runner/compare.py BUCKET DATE SLOT KEY [KEY ...]      (AWS credentials in the environment)

For each user key it loads logs/<key>.sql (the GitHub Actions runner's copy) and
parallel/<DATE>/<SLOT>/<key>.sql (the Lambda's), takes the scan of that date and slot from each and
prints outcome, structure, strikes, contracts and credit next to each other. MATCH needs the same
outcome, structure, strikes and contracts, and credits within 10% (the two read quotes seconds apart).
Exit 1 if any user differs or a copy is missing.
"""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "deploy" / "cloud"))
import logdoc  # noqa: E402


def scan(db: str, day: str, slot: str) -> dict | None:
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    s = c.execute("SELECT * FROM scan WHERE market_date=? AND slot=? ORDER BY id DESC LIMIT 1", (day, slot)).fetchone()
    if not s:
        return None
    a = c.execute("SELECT * FROM alert WHERE alert_id=?", (s["alert_id"],)).fetchone() if s["alert_id"] else None
    out = {"outcome": s["outcome"]}
    if a and a["legs"]:
        legs = json.loads(a["legs"])
        out.update(strategy=a["strategy"], strikes="/".join(f"{l['strike']:g}{l['right']}" for l in sorted(legs, key=lambda l: l["strike"])),
                   contracts=a["contracts"], credit=a["credit"])
    return out


def same(a: dict, b: dict) -> bool:
    keys = ("outcome", "strategy", "strikes", "contracts")
    if any(a.get(k) != b.get(k) for k in keys):
        return False
    return not a.get("credit") or abs(a["credit"] - b["credit"]) <= 0.10 * abs(a["credit"])


def main(bucket: str, day: str, slot: str, keys: list[str]) -> int:
    import boto3
    s3, bad = boto3.client("s3"), 0
    for key in keys:
        got = {}
        for side, obj in (("actions", f"logs/{key}.sql"), ("lambda", f"parallel/{day}/{slot}/{key}.sql")):
            with tempfile.TemporaryDirectory() as tmp:
                src, db = Path(tmp) / "log.sql", Path(tmp) / "log.db"
                try:
                    s3.download_file(bucket, obj, str(src))
                    logdoc.load(str(src), str(db))
                    got[side] = scan(str(db), day, slot)
                except Exception as e:
                    got[side] = {"error": f"{type(e).__name__}: {e}"[:120]}
        a, b = got["actions"], got["lambda"]
        ok = bool(a and b) and "error" not in a and "error" not in b and same(a, b)
        bad += not ok
        label = key if "@" not in key else "pilot"
        print(f"{'MATCH' if ok else 'DIFF '}  {label:<6} actions {a}\n               lambda  {b}")
    return 1 if bad else 0


if __name__ == "__main__":
    if len(sys.argv) < 5:
        raise SystemExit(__doc__)
    sys.exit(main(sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4:]))
