"""Core review pipeline: invokes LangGraph and writes results to Supabase.

Called from dispatch.py (background thread locally, Lambda in production).
No Celery dependency — plain Python function.
"""

import contextlib
import logging
import time
from datetime import UTC, datetime

from app.graph.graph import compiled_graph
from app.graph.nodes import reviewed_findings
from app.graph.state import ReviewState
from app.graph.verification import confirmation_notes

logger = logging.getLogger(__name__)

# 10 minutes — keeps Lambda well within its 15-minute hard timeout.
_GRAPH_TIMEOUT_SECONDS = 600


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _emit_event(run_id: str, event_type: str, payload: dict) -> None:  # type: ignore[type-arg]
    from app.core.supabase import get_service_client
    get_service_client().table("run_events").insert({
        "run_id": run_id,
        "event_type": event_type,
        "payload": payload,
    }).execute()


def _insert_findings(run_id: str, findings: list[dict]) -> None:  # type: ignore[type-arg]
    """Bulk-insert specialist findings into the findings table."""
    if not findings:
        return
    from app.core.supabase import get_service_client
    rows = [
        {
            "run_id": run_id,
            "specialist": f.get("specialist"),
            "severity": f.get("severity"),
            "file_path": f.get("file_path"),
            "line_start": f.get("line_start"),
            "line_end": f.get("line_end"),
            "title": f.get("title"),
            "explanation": f.get("explanation"),
            "suggested_fix": f.get("suggested_fix"),
            "confidence": f.get("confidence"),
        }
        for f in findings
    ]
    get_service_client().table("findings").insert(rows).execute()


def _update_run_status(run_id: str, status: str, extra: dict | None = None) -> None:  # type: ignore[type-arg]
    from app.core.supabase import get_service_client
    updates: dict = {"status": status}  # type: ignore[type-arg]
    if status == "running":
        updates["started_at"] = _now()
    elif status in ("completed", "failed", "cancelled"):
        updates["completed_at"] = _now()
    if extra:
        updates.update(extra)
    get_service_client().table("runs").update(updates).eq("id", run_id).execute()


def run_review(
    run_id: str,
    project_id: str,
    installation_id: int | None,
    repo_full_name: str,
    pr_url: str,
    pr_head_sha: str,
    pr_base_sha: str,
    locale: str,
    enabled_specialists: list[str],
) -> dict:  # type: ignore[type-arg]
    """Run the full LangGraph review pipeline for one pull request."""
    from app.core.github import (
        create_check_run,
        findings_to_annotations,
        map_verdict_to_conclusion,
        update_check_run,
    )
    from app.core.supabase import get_service_client

    logger.info("Review task started", extra={"run_id": run_id, "pr_url": pr_url})

    # Guard against duplicate execution (SQS retry after a transient Supabase failure).
    existing = (
        get_service_client()
        .table("runs")
        .select("status")
        .eq("id", run_id)
        .maybe_single()
        .execute()
    )
    existing_status = (existing.data or {}).get("status")
    if existing_status in ("completed", "failed"):
        logger.info(
            "Skipping already-finished run",
            extra={"run_id": run_id, "status": existing_status},
        )
        return {"run_id": run_id, "verdict": None, "findings_count": 0}

    # Create a queued Check Run on GitHub (best-effort — don't fail the task if GitHub is down)
    check_run_id: int | None = None
    if installation_id:
        try:
            check_run_id = create_check_run(
                installation_id=installation_id,
                repo_full_name=repo_full_name,
                head_sha=pr_head_sha,
                run_id=run_id,
            )
            get_service_client().table("runs").update(
                {"github_check_run_id": check_run_id}
            ).eq("id", run_id).execute()
            _emit_event(run_id, "github.check_run_updated", {"check_run_id": check_run_id, "status": "queued"})
        except Exception as exc:
            logger.warning("Failed to create Check Run", extra={"run_id": run_id, "error": str(exc)})

    _update_run_status(run_id, "running")
    _emit_event(run_id, "run.started", {"pr_url": pr_url})

    if installation_id and check_run_id:
        try:
            update_check_run(
                installation_id=installation_id,
                repo_full_name=repo_full_name,
                check_run_id=check_run_id,
                status="in_progress",
            )
            _emit_event(run_id, "github.check_run_updated", {"check_run_id": check_run_id, "status": "in_progress"})
        except Exception as exc:
            logger.warning("Failed to update Check Run to in_progress", extra={"run_id": run_id, "error": str(exc)})

    # Accumulated incrementally via streaming so the except block can read them on failure.
    total_input = 0
    total_output = 0
    total_cost = 0.0

    try:
        # Fetch project settings before graph invocation — specialists need severity_threshold
        project_resp = get_service_client().table("projects").select("severity_threshold").eq("id", project_id).maybe_single().execute()
        severity_threshold: str = (project_resp.data or {}).get("severity_threshold", "low")

        state: ReviewState = {
            "run_id": run_id,
            "project_id": project_id,
            "pr_url": pr_url,
            "pr_head_sha": pr_head_sha,
            "pr_base_sha": pr_base_sha,
            "locale": locale,  # type: ignore[typeddict-item]
            "enabled_specialists": enabled_specialists,
            "github_installation_id": installation_id,
            "repo_full_name": repo_full_name,
            "severity_threshold": severity_threshold,
            "plan": None,
            "changed_files": [],
            "findings": [],
            "specialist_errors": [],
            "verified_findings": None,
            "dismissed_findings": [],
            "final_review": None,
            "total_input_tokens": 0,
            "total_output_tokens": 0,
        }

        # Stream instead of invoke so token counts accumulate before any exception propagates.
        result: dict = {}  # type: ignore[type-arg]
        deadline = time.monotonic() + _GRAPH_TIMEOUT_SECONDS
        for chunk in compiled_graph.stream(state, stream_mode="values"):
            if time.monotonic() > deadline:
                raise TimeoutError(f"Review timed out after {_GRAPH_TIMEOUT_SECONDS}s")
            result = chunk
            total_input = chunk.get("total_input_tokens", 0)
            total_output = chunk.get("total_output_tokens", 0)
            total_cost = _estimate_cost(total_input, total_output)

        final_review = result.get("final_review") or {}
        findings = reviewed_findings(result)
        dismissed = result.get("dismissed_findings") or []
        findings_count = len(findings)
        errors = result.get("specialist_errors", [])

        _insert_findings(run_id, findings)
        if dismissed:
            _emit_event(run_id, "findings.dismissed", {"findings": dismissed})
        _update_run_status(run_id, "completed", {
            "total_input_tokens": total_input,
            "total_output_tokens": total_output,
            "total_cost_usd": total_cost,
        })
        _emit_event(run_id, "run.completed", {
            "verdict": final_review.get("verdict"),
            "findings_count": findings_count,
            "specialist_errors": errors,
        })

        # Complete the Check Run on GitHub
        if installation_id and check_run_id:
            try:
                conclusion = map_verdict_to_conclusion(final_review.get("verdict"))
                annotations = findings_to_annotations(findings, severity_threshold)
                summary = final_review.get("summary", f"Review complete. {findings_count} finding(s) found.")
                if notes := confirmation_notes(dismissed, locale):
                    summary = f"{summary}\n\n{notes}"
                update_check_run(
                    installation_id=installation_id,
                    repo_full_name=repo_full_name,
                    check_run_id=check_run_id,
                    status="completed",
                    conclusion=conclusion,
                    title="AI Code Review",
                    summary=summary,
                    annotations=annotations,
                )
                _emit_event(run_id, "github.check_run_updated", {
                    "check_run_id": check_run_id,
                    "status": "completed",
                    "conclusion": conclusion,
                })
            except Exception as exc:
                logger.warning("Failed to complete Check Run", extra={"run_id": run_id, "error": str(exc)})

        logger.info(
            "Review task completed",
            extra={
                "run_id": run_id,
                "verdict": final_review.get("verdict"),
                "findings": findings_count,
                "errors": len(errors),
                "input_tokens": total_input,
                "output_tokens": total_output,
                "cost_usd": total_cost,
            },
        )

        return {
            "run_id": run_id,
            "verdict": final_review.get("verdict"),
            "findings_count": findings_count,
        }

    except Exception as exc:
        _update_run_status(run_id, "failed", {
            "error_message": str(exc),
            "total_input_tokens": total_input,
            "total_output_tokens": total_output,
            "total_cost_usd": total_cost,
        })
        _emit_event(run_id, "run.failed", {"error": str(exc)})
        if installation_id and check_run_id:
            with contextlib.suppress(Exception):
                update_check_run(
                    installation_id=installation_id,
                    repo_full_name=repo_full_name,
                    check_run_id=check_run_id,
                    status="completed",
                    conclusion="failure",
                    title="AI Code Review",
                    summary=f"Review failed: {exc}",
                )
        logger.error("Review task failed", extra={"run_id": run_id, "error": str(exc)})
        raise


def _estimate_cost(input_tokens: int, output_tokens: int) -> float:
    """Rough cost estimate for the mixed-model split.

    Specialists (gpt-4o-mini, $0.15/$0.60 per M tokens) run 4-way parallel
    with ReAct tool loops, so they dominate token volume. Planner + aggregator
    use gpt-4o ($2.50/$10 per M) on ~20% of tokens. Blended rate:
      input  ≈ 0.8 * 0.15 + 0.2 * 2.50 = $0.62 / M
      output ≈ 0.8 * 0.60 + 0.2 * 10.00 = $2.48 / M
    Upper-bounded slightly to stay honest on cost UI.
    """
    return round(input_tokens * 0.7e-6 + output_tokens * 2.5e-6, 6)
