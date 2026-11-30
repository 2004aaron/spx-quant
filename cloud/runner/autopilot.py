"""The autonomous account: a shadow trader that takes every new StormGlass proposal.

    autopilot.main(PROFILE, DB)      (runner.py calls it after every scan and mark)

Records ACCEPTED on each new proposal (a NO CHANGE repeat is the same position, so it is
skipped) and CLOSED on a held position once its daily mark flags an exit (the 50% profit
target). Decisions go through `spx_quant decide` with a fixed ref, so running this after every
scan and mark is safe. No orders are placed anywhere; the positions exist only in the log.
"""
from __future__ import annotations

import sqlite3
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent


def decide(profile: str, db: str, aid: str, decision: str, reason: str) -> str:
    r = subprocess.run([sys.executable, "-m", "spx_quant", "--profile", profile, "--db", db, "decide", aid, decision,
                        "--reason", reason, "--ref", f"auto-{decision}-{aid}"], cwd=ROOT, capture_output=True, text=True)
    out = (r.stdout or r.stderr).strip().splitlines()
    return out[-1] if out else f"{aid}: decide exited with {r.returncode}"


def main(profile: str, db: str) -> str:
    c = sqlite3.connect(db)
    new = [r[0] for r in c.execute(
        "SELECT alert_id FROM alert WHERE kind = 'proposal' AND repeat_of IS NULL "
        "AND alert_id NOT IN (SELECT alert_id FROM feedback) ORDER BY id")]
    exits = [(r[0], r[1]) for r in c.execute(
        "SELECT m.alert_id, m.exit_signal FROM mark m JOIN ("
        "  SELECT alert_id, MAX(id) id FROM mark GROUP BY alert_id) last ON last.id = m.id "
        "WHERE m.exit_signal IS NOT NULL AND m.settled = 0 AND m.alert_id IN ("
        "  SELECT f.alert_id FROM feedback f WHERE f.id = (SELECT MAX(id) FROM feedback WHERE alert_id = f.alert_id) "
        "  AND f.decision IN ('accepted', 'modified'))")]
    c.close()
    out = [decide(profile, db, aid, "accepted", "autonomous account: takes every new proposal") for aid in new]
    out += [decide(profile, db, aid, "closed", f"autonomous account: exit flagged ({signal})") for aid, signal in exits]
    return "\n".join(out + [f"autonomous account: {len(new)} accepted, {len(exits)} closed"])
