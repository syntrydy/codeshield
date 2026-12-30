"""Pure helpers for the verification stage: which code to show, and how to apply its decisions."""

from __future__ import annotations

from typing import Any

Finding = dict[str, Any]

_SEVERITIES = ["info", "low", "medium", "high", "critical"]
_CONTEXT_LINES = 40


def _severity_rank(finding: Finding) -> int:
    severity = finding.get("severity")
    return _SEVERITIES.index(severity) if severity in _SEVERITIES else 0


def relevant_code(content: str, findings: list[Finding]) -> str:
    """Return the numbered lines around the findings. A small file is returned whole."""
    lines = content.splitlines()
    shown: set[int] = set()
    for finding in findings:
        start = finding.get("line_start")
        start = start if isinstance(start, int) else 1
        end = finding.get("line_end")
        end = end if isinstance(end, int) else start
        shown.update(range(max(1, start - _CONTEXT_LINES), min(len(lines), end + _CONTEXT_LINES) + 1))

    numbered: list[str] = []
    previous = 0
    for number in sorted(shown):
        if number != previous + 1:
            numbered.append("...")
        numbered.append(f"{number:4d} | {lines[number - 1]}")
        previous = number
    if previous < len(lines):
        numbered.append("...")
    return "\n".join(numbered)


def apply_decisions(
    findings: list[Finding], decisions: list[dict[str, Any]]
) -> tuple[list[Finding], list[Finding]]:
    """Split findings into kept and dismissed.

    A finding is kept unless a decision clearly removes it. Of several findings about
    one problem, the most severe is kept.
    """
    by_id = {d["id"]: d for d in decisions if isinstance(d, dict) and isinstance(d.get("id"), int)}
    dismissed: dict[int, str] = {}
    groups: dict[int, list[int]] = {}

    for i in range(len(findings)):
        decision = by_id.get(i, {})
        reason = str(decision.get("reason") or "").strip()
        if decision.get("decision") == "dismiss" and reason:
            dismissed[i] = reason

    for i in range(len(findings)):
        if i in dismissed:
            continue
        decision = by_id.get(i, {})
        target = decision.get("duplicate_of") if decision.get("decision") == "duplicate" else None
        # Only merge into a finding that stands on its own, so no problem disappears.
        stands = (
            isinstance(target, int)
            and target != i
            and 0 <= target < len(findings)
            and target not in dismissed
            and by_id.get(target, {}).get("decision") != "duplicate"
        )
        groups.setdefault(target if stands and isinstance(target, int) else i, []).append(i)

    kept: list[int] = []
    for members in groups.values():
        best = max(members, key=lambda i: _severity_rank(findings[i]))
        kept.append(best)
        for i in members:
            if i != best:
                dismissed[i] = f"Same problem as: {findings[best].get('title')}"

    return (
        [findings[i] for i in sorted(kept)],
        [{**findings[i], "dismissed_because": dismissed[i]} for i in sorted(dismissed)],
    )
