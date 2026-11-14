"""#56: within-sub-goal explained variance of the baseline's selection-time values, by stretch of training updates.

The on-line counterpart of the offline table number (docs/results/exp-candidate-structure.md 11 (다): +0.26 over T,
-0.07 / +0.51 / +0.26 by thirds). Works for either baseline: `value_rows` holds whatever the run subtracted.
A decision is listed in the update where its return became known; a segment still open at the end of training is not listed.

    python tools/exp/baseline_ev.py artifacts/exp/NAME/summary.json [stretches=3]
"""
import json
import sys

from mc_diamond.signal_diagnostics import within_goal_ev

updates = json.load(open(sys.argv[1]))["updates"]
stretches = int(sys.argv[2]) if len(sys.argv) > 2 else 3
size = max(1, -(-len(updates) // stretches))
for start in [*range(0, len(updates), size), None]:
    part = updates if start is None else updates[start:start + size]
    rows = [tuple(row) for update in part for row in update["value_rows"]]
    score = within_goal_ev(rows)
    print(f"updates {'all' if start is None else f'{start + 1}-{start + len(part)}'}: n={len(rows)} within-goal EV "
          + ("not scored (no sub-goal with enough rows and spread)" if score is None else f"{score:+.3f}"))
