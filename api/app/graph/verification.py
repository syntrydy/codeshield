"""Pure helpers for the end of a review: verification decisions, notes and the verdict."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

Finding = dict[str, Any]

_SEVERITIES = ["info", "low", "medium", "high", "critical"]
_CONTEXT_LINES = 40
_MIN_QUOTE_CHARS = 5


def _severity_rank(finding: Finding) -> int:
    severity = finding.get("severity")
    return _SEVERITIES.index(severity) if severity in _SEVERITIES else 0


def verdict_for(findings: list[Finding], dismissed: Sequence[Finding] = ()) -> str:
    """The verdict follows from the worst finding, so it can't contradict the list.

    A change is never approved while a dismissed serious finding awaits confirmation.
    """
    worst = max((_severity_rank(f) for f in findings), default=0)
    if worst >= _SEVERITIES.index("high"):
        return "request_changes"
    unconfirmed = any(f.get("needs_confirmation") for f in dismissed)
    return "comment" if worst == _SEVERITIES.index("medium") or unconfirmed else "approve"


def needs_own_check(finding: Finding) -> bool:
    """Findings that can stop an approval get a check of their own."""
    return _severity_rank(finding) >= _SEVERITIES.index("medium")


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

    A finding is kept unless a decision clearly removes it. Only minor findings can be
    dismissed here: the others get their own check. Of several findings about one problem,
    the most severe is kept, or the one the verifier chose if they are equal.
    """
    by_id = {d["id"]: d for d in decisions if isinstance(d, dict) and isinstance(d.get("id"), int)}
    dismissed: dict[int, str] = {}
    groups: dict[int, list[int]] = {}

    for i in range(len(findings)):
        decision = by_id.get(i, {})
        reason = str(decision.get("reason") or "").strip()
        if decision.get("decision") == "dismiss" and reason and not needs_own_check(findings[i]):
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
    for chosen, members in groups.items():
        best = max(members, key=lambda i: (_severity_rank(findings[i]), i == chosen))
        kept.append(best)
        for i in members:
            if i != best:
                dismissed[i] = f"Same problem as: {findings[best].get('title')}"

    return (
        [findings[i] for i in sorted(kept)],
        [{**findings[i], "dismissed_because": dismissed[i]} for i in sorted(dismissed)],
    )


def _is_quoted_from(quote: Any, content: str) -> bool:
    text = " ".join(str(quote or "").split())
    return len(text) >= _MIN_QUOTE_CHARS and any(
        text in " ".join(line.split()) for line in content.splitlines()
    )


def dismissal_reason(check: dict[str, Any], content: str) -> str | None:
    """Why this check removes its finding, or None to keep it.

    A claim that the code prevents the problem counts only if it quotes a line of the file.
    """
    reason = str(check.get("reason") or "").strip()
    outcome = check.get("outcome")
    if not reason:
        return None
    if outcome == "prevented" and _is_quoted_from(check.get("protecting_line"), content):
        return f"{reason} Prevented by: {str(check['protecting_line']).strip()}"
    return reason if outcome == "unfounded" else None


def dismiss_after_check(finding: Finding, reason: str) -> Finding:
    """Record a dismissal. A high or critical finding stays visible for a person to confirm."""
    serious = _severity_rank(finding) >= _SEVERITIES.index("high")
    return {**finding, "dismissed_because": reason, "needs_confirmation": serious}


_NOTES = {
    "en": ("Please confirm", "The verifier thinks the code already handles these. It can be wrong, "
           "so the change is not approved until a person has looked."),
    "fr": ("À confirmer", "Le vérificateur pense que le code traite déjà ces points. Il peut se tromper, "
           "donc la modification n'est pas approuvée avant qu'une personne ait regardé."),
}


def confirmation_notes(dismissed: list[Finding], locale: str) -> str:
    """Markdown that lists the serious findings the verifier dismissed, or an empty string."""
    flagged = [f for f in dismissed if f.get("needs_confirmation")]
    if not flagged:
        return ""
    title, introduction = _NOTES.get(locale, _NOTES["en"])
    lines = [f"### {title}", "", introduction, ""]
    for f in flagged:
        place = f"`{f.get('file_path')}:{f.get('line_start')}`"
        lines.append(f"- **{f.get('title')}** ({f.get('severity')}, {place}). {f['dismissed_because']}")
    return "\n".join(lines)
