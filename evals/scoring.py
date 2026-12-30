"""Compares the findings of a review with the labels of its fixture."""

from __future__ import annotations

from statistics import median
from typing import Any

from app.graph.verification import verdict_for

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


def _compare(fixture: dict[str, Any], findings: list[dict[str, Any]], verdict: str) -> dict[str, Any]:
    expected: list[dict[str, Any]] = fixture["expected_findings"]
    return {
        "expected_findings": len(expected),
        "matched_findings": sum(any(finding_matches(f, e) for f in findings) for e in expected),
        "produced_findings": len(findings),
        "unexpected_findings": sum(not any(finding_matches(f, e) for e in expected) for f in findings),
        "produced_verdict": verdict,
        "verdict_correct": verdict == fixture["expected_verdict"],
    }


def _listed(findings: list[dict[str, Any]], *extra: str) -> list[dict[str, Any]]:
    keys = ("specialist", "severity", "file_path", "line_start", "line_end", "title", *extra)
    return [{k: f.get(k) for k in keys} for f in findings]


def score(fixture: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    """Score what a review publishes, and the same review before its findings were verified."""
    proposed: list[dict[str, Any]] = result["findings"]
    verified = result.get("verified_findings")
    findings = proposed if verified is None else verified
    dismissed: list[dict[str, Any]] = result.get("dismissed_findings") or []
    flagged = [f for f in dismissed if f.get("needs_confirmation")]
    return {
        **_compare(fixture, findings, result["final_review"]["verdict"]),
        "flagged_findings": len(flagged),
        "matched_or_flagged": _compare(fixture, findings + flagged, "")["matched_findings"],
        "expected_verdict": fixture["expected_verdict"],
        "before_verification": _compare(fixture, proposed, verdict_for(proposed)),
        "findings": _listed(findings),
        "dismissed": _listed(dismissed, "dismissed_because", "needs_confirmation"),
    }


def _totals(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Add up scored rows. A ratio with nothing to measure is None, not 0 or 1."""

    def total(key: str) -> int:
        return sum(r[key] for r in rows)

    def ratio(part: int, whole: int) -> float | None:
        return round(part / whole, 3) if whole else None

    produced = total("produced_findings")
    return {
        "expected_findings": total("expected_findings"),
        "matched_findings": total("matched_findings"),
        "recall": ratio(total("matched_findings"), total("expected_findings")),
        "produced_findings": produced,
        "unexpected_findings": total("unexpected_findings"),
        "precision": ratio(produced - total("unexpected_findings"), produced),
        "correct_verdicts": total("verdict_correct"),
        "verdict_accuracy": ratio(total("verdict_correct"), len(rows)),
    }


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    scored = [r for r in rows if r["status"] == "scored"]
    clean = [r for r in scored if not r["expected_findings"]]
    return {
        "fixtures": len(rows),
        "scored": len(scored),
        "incomplete": len(rows) - len(scored),
        **_totals(scored),
        "flagged_findings": sum(r["flagged_findings"] for r in scored),
        "matched_or_flagged": sum(r["matched_or_flagged"] for r in scored),
        "clean_examples": len(clean),
        "clean_examples_not_approved": sum(not r["verdict_correct"] for r in clean),
        "before_verification": {
            **_totals([r["before_verification"] for r in scored]),
            "clean_examples_not_approved": sum(
                not r["before_verification"]["verdict_correct"] for r in clean
            ),
        },
        "median_latency_s": round(median(r["latency_s"] for r in scored), 1) if scored else None,
        "estimated_cost_usd": round(sum(r.get("estimated_cost_usd", 0) for r in rows), 4),
    }
