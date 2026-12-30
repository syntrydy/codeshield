"""Apply the current verdict rules to saved reports. Free: no model is called.

    cd api && PYTHONPATH=.. uv run python -m evals.rescore ../evals/reports/2026-12-30-verifier/*.json

Use it only when the code that runs after the last model answer has changed. A change to a
prompt, a tool or a model needs a new evaluation.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from app.graph.verification import dismiss_after_check, verdict_for
from evals.run import load_fixtures
from evals.scoring import score, summarize

_REPEAT = "Same problem as: "  # merged findings, which were never dismissed on their merits


def rescore(reports: list[dict[str, Any]]) -> list[dict[str, Any]]:
    fixtures = {f["id"]: f for f in load_fixtures()}
    rows = []
    for row in (row for report in reports for row in report["fixtures"]):
        dismissed = [
            f if f["dismissed_because"].startswith(_REPEAT)
            else dismiss_after_check(f, f["dismissed_because"])
            for f in row["dismissed"]
        ]
        result = {
            "findings": row["findings"] + dismissed,
            "verified_findings": row["findings"],
            "dismissed_findings": dismissed,
            "final_review": {"verdict": verdict_for(row["findings"], dismissed)},
        }
        rows.append({**row, **score(fixtures[row["fixture_id"]], result)})
    return rows


if __name__ == "__main__":
    saved = [json.loads(Path(path).read_text()) for path in sys.argv[1:]]
    print(json.dumps(summarize(rescore(saved)), indent=2))
