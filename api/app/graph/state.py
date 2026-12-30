"""ReviewState TypedDict definition — the single shared state object for the LangGraph pipeline."""

from operator import add
from typing import Annotated, Any, Literal, TypedDict


class ReviewState(TypedDict):
    # ── Inputs (set by the worker before graph invocation) ──────────────
    run_id: str
    project_id: str
    pr_url: str
    pr_head_sha: str
    pr_base_sha: str
    locale: Literal["en", "fr"]
    enabled_specialists: list[str]
    github_installation_id: int | None
    repo_full_name: str
    severity_threshold: str

    # ── Planner output ────────────────────────────────────────────────────────
    plan: dict[str, Any] | None          # {change_type, focus_areas, skip_specialists}
    changed_files: list[str]

    # ── Specialist outputs — Annotated reducer concatenates across branches ──
    # Do NOT change these to plain list[...]; the reducer is what makes
    # parallel fan-out safe (last writer would otherwise overwrite earlier ones).
    findings: Annotated[list[dict[str, Any]], add]
    specialist_errors: Annotated[list[dict[str, Any]], add]

    # ── Verifier output — None until the verifier has run ─────────────────────
    verified_findings: list[dict[str, Any]] | None
    dismissed_findings: list[dict[str, Any]]  # each with a "dismissed_because" reason

    # ── Token accumulators — int + add reducer sums across parallel branches ──
    total_input_tokens: Annotated[int, add]
    total_output_tokens: Annotated[int, add]

    # ── Aggregator output ─────────────────────────────────────────────────────
    final_review: dict[str, Any] | None  # {summary, findings_by_severity, verdict}
