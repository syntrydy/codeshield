"""Compares the findings of a review with the labels of its fixture."""

from __future__ import annotations

from statistics import median
from typing import Any

SEVERITIES = ["info", "low", "medium", "high", "critical"]
MIN_LINE_OVERLAP = 0.5


def line_overlap(produced: tuple[int, int], expected: tuple[int, int]) -> float:
    """Return the share of the expected lines that the produced range covers."""
    shared = min(produced[1], expected[1]) - max(produced[0], expected[0]) + 1
    return max(shared, 0) / (expected[1] - expected[0] + 1)


def finding_matches(finding: dict[str, Any], expected: dict[str, Any]) -> bool:
    """Same file, at least half of the expected lines, severity within one level."""
    if finding.get("file_path") != expected["file"]:
        return False
    start = finding.get("line_start")
    if not isinstance(start, int):
        return False
    end = finding.get("line_end")
    produced = (start, end if isinstance(end, int) else start)
    first, last = expected["line_range"]
    if line_overlap(produced, (first, last)) < MIN_LINE_OVERLAP:
        return False
    severity = finding.get("severity")
    if severity not in SEVERITIES:
        return False
    return abs(SEVERITIES.index(severity) - SEVERITIES.index(expected["severity"])) <= 1


def incomplete_reason(result: dict[str, Any]) -> str | None:
    """Explain why a review can't be scored, or return None if it can."""
    if errors := result.get("specialist_errors"):
        return "; ".join(f"{e['specialist']}: {e['error']}" for e in errors)
    if not (result.get("final_review") or {}).get("verdict"):
        return "the review produced no verdict"
    if not result.get("total_output_tokens"):
        return "no model output was recorded"
    return None


def score(fixture: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    findings: list[dict[str, Any]] = result["findings"]
    expected: list[dict[str, Any]] = fixture["expected_findings"]
    matched = sum(any(finding_matches(f, e) for f in findings) for e in expected)
    unexpected = [f for f in findings if not any(finding_matches(f, e) for e in expected)]
    verdict = result["final_review"]["verdict"]
    return {
        "expected_findings": len(expected),
        "matched_findings": matched,
        "produced_findings": len(findings),
        "unexpected_findings": len(unexpected),
        "expected_verdict": fixture["expected_verdict"],
        "produced_verdict": verdict,
        "verdict_correct": verdict == fixture["expected_verdict"],
        "findings": [
            {k: f.get(k) for k in
             ("specialist", "severity", "file_path", "line_start", "line_end", "title")}
            for f in findings
        ],
    }


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate the scored rows. A ratio with nothing to measure is None, not 0 or 1."""
    scored = [r for r in rows if r["status"] == "scored"]

    def total(key: str) -> int:
        return sum(r[key] for r in scored)

    def ratio(part: int, whole: int) -> float | None:
        return round(part / whole, 3) if whole else None

    produced = total("produced_findings")
    return {
        "fixtures": len(rows),
        "scored": len(scored),
        "incomplete": len(rows) - len(scored),
        "expected_findings": total("expected_findings"),
        "matched_findings": total("matched_findings"),
        "recall": ratio(total("matched_findings"), total("expected_findings")),
        "produced_findings": produced,
        "unexpected_findings": total("unexpected_findings"),
        "precision": ratio(produced - total("unexpected_findings"), produced),
        "correct_verdicts": total("verdict_correct"),
        "verdict_accuracy": ratio(total("verdict_correct"), len(scored)),
        "median_latency_s": round(median(r["latency_s"] for r in scored), 1) if scored else None,
        "estimated_cost_usd": round(sum(r.get("estimated_cost_usd", 0) for r in rows), 4),
    }
