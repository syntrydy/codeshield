"""LangGraph node implementations: planner, specialist wrapper, verifier, aggregator."""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_openai import ChatOpenAI

from app.core.config import get_settings
from app.graph.prompts import get_prompt
from app.graph.state import ReviewState
from app.graph.tools import ALL_TOOLS, GitHubError, fetch_file, set_github_context
from app.graph.verification import apply_decisions, relevant_code

logger = logging.getLogger(__name__)

_MAX_TOOL_ITERATIONS = 6


# Model split: gpt-4o for planner, verifier + aggregator (judgment calls),
# gpt-4o-mini for the 4 specialists (they fan out in parallel and were
# blowing the gpt-4o TPM cap on Tier 1). See CLAUDE.md rule on LLM choice.
_PRIMARY_MODEL = "gpt-4o"
_SPECIALIST_MODEL = "gpt-4o-mini"


def _get_llm(model: str = _PRIMARY_MODEL) -> BaseChatModel:
    from pydantic import SecretStr
    settings = get_settings()
    primary: BaseChatModel = ChatOpenAI(
        model=model,
        api_key=SecretStr(settings.openai_api_key),
        max_tokens=2048,  # type: ignore[call-arg]
        max_retries=5,
    )
    anthropic_key = settings.anthropic_api_key
    if anthropic_key:
        from langchain_anthropic import ChatAnthropic
        fallback = ChatAnthropic(  # type: ignore[call-arg]
            model="claude-sonnet-4-5",
            api_key=SecretStr(anthropic_key),
            max_tokens=2048,
        )
        return primary.with_fallbacks([fallback])  # type: ignore[return-value]
    return primary


def _extract_json(text: str) -> Any:
    """Extract the first JSON object or array from a string."""
    match = re.search(r"(\{[\s\S]*\}|\[[\s\S]*\])", text)
    if match:
        return json.loads(match.group(1))
    return json.loads(text)


def planner_node(state: ReviewState) -> dict[str, Any]:
    """Call the LLM with the planner prompt to classify the PR and list changed files.

    Returns the parsed plan dict and changed_files list so specialist nodes can focus
    their reviews. On parse failure, falls back to a safe default so the run continues.
    """
    logger.info("Planner started", extra={"run_id": state["run_id"]})
    _t0 = time.perf_counter()

    set_github_context(
        installation_id=state["github_installation_id"],
        repo_full_name=state["repo_full_name"],
        pr_head_sha=state["pr_head_sha"],
        pr_url=state["pr_url"],
    )

    from app.graph.tools import get_changed_files, get_pr_metadata  # local to avoid import cycle

    pr_meta = get_pr_metadata.invoke({"pr_url": state["pr_url"]})
    changed = get_changed_files.invoke({"pr_url": state["pr_url"]})

    system = get_prompt("planner").format(locale=state["locale"])
    user_msg = f"PR metadata:\n{pr_meta}\n\nChanged files:\n{changed}"

    llm = _get_llm()
    ai_resp: AIMessage = llm.invoke([SystemMessage(content=system), HumanMessage(content=user_msg)])  # type: ignore[assignment]

    meta: dict[str, Any] = ai_resp.usage_metadata or {}  # type: ignore[assignment]
    input_tokens: int = meta.get("input_tokens", 0)
    output_tokens: int = meta.get("output_tokens", 0)

    try:
        parsed = _extract_json(str(ai_resp.content))
        plan = {
            "change_type": parsed.get("change_type", "unknown"),
            "focus_areas": parsed.get("focus_areas", []),
            "skip_specialists": parsed.get("skip_specialists", []),
        }
        changed_files: list[str] = parsed.get("changed_files", [])
    except (json.JSONDecodeError, AttributeError, TypeError) as exc:
        logger.warning("Planner JSON parse failed, using defaults", extra={"error": str(exc)})
        plan = {"change_type": "unknown", "focus_areas": [], "skip_specialists": []}
        changed_files = []

    logger.info(
        "Planner complete",
        extra={"run_id": state["run_id"], "plan": plan, "duration_ms": round((time.perf_counter() - _t0) * 1000)},
    )
    return {
        "plan": plan,
        "changed_files": changed_files,
        "total_input_tokens": input_tokens,
        "total_output_tokens": output_tokens,
    }


def safe_specialist(specialist_name: str) -> Callable[[ReviewState], dict[str, Any]]:
    """Return a node function that runs the named specialist with full error isolation.

    If the specialist raises for any reason the node:
      (a) logs the error,
      (b) emits a specialist_errors entry so the aggregator knows what failed,
      (c) returns an empty findings list so the aggregator keeps working.

    One specialist failing must never kill the whole run.
    """

    def node(state: ReviewState) -> dict[str, Any]:
        logger.info(
            "Specialist started",
            extra={"run_id": state["run_id"], "specialist": specialist_name},
        )
        try:
            return _run_specialist(specialist_name, state)
        except Exception as exc:
            logger.error(
                "Specialist failed",
                extra={
                    "run_id": state["run_id"],
                    "specialist": specialist_name,
                    "error": str(exc),
                },
            )
            return {
                "specialist_errors": [{"specialist": specialist_name, "error": str(exc)}],
                "findings": [],
                "total_input_tokens": 0,
                "total_output_tokens": 0,
            }

    node.__name__ = f"specialist_{specialist_name}"
    return node


def _run_specialist(specialist_name: str, state: ReviewState) -> dict[str, Any]:
    """Execute one specialist's ReAct loop (up to _MAX_TOOL_ITERATIONS tool rounds).

    The specialist is given its system prompt and the plan context. It may call any tool
    from ALL_TOOLS to inspect the PR. After the loop, the final AI message is parsed for
    a JSON array of findings.
    """
    _t0 = time.perf_counter()
    set_github_context(
        installation_id=state["github_installation_id"],
        repo_full_name=state["repo_full_name"],
        pr_head_sha=state["pr_head_sha"],
        pr_url=state["pr_url"],
    )

    system_template = get_prompt(specialist_name)
    system = system_template.format(
        plan=json.dumps(state["plan"]),
        changed_files="\n".join(state["changed_files"]),
        severity_threshold=state["severity_threshold"],
        locale=state["locale"],
    )

    llm = _get_llm(_SPECIALIST_MODEL).bind_tools(ALL_TOOLS)

    messages: list[Any] = [
        SystemMessage(content=system),
        HumanMessage(content=f"PR URL: {state['pr_url']}\n\nBegin your review."),
    ]

    total_in = 0
    total_out = 0

    for _ in range(_MAX_TOOL_ITERATIONS):
        response: AIMessage = llm.invoke(messages)  # type: ignore[assignment]
        if response.usage_metadata:
            total_in += response.usage_metadata.get("input_tokens", 0)
            total_out += response.usage_metadata.get("output_tokens", 0)

        messages.append(response)

        if not response.tool_calls:
            break

        for tc in response.tool_calls:
            tool_map = {t.name: t for t in ALL_TOOLS}
            tool = tool_map.get(tc["name"])
            result = f"Unknown tool: {tc['name']}" if tool is None else str(tool.invoke(tc["args"]))
            messages.append(ToolMessage(content=result, tool_call_id=tc["id"]))

    # Parse findings from the last AI message
    last_content = str(response.content) if response.content else "[]"
    try:
        findings = _extract_json(last_content)
        if not isinstance(findings, list):
            findings = []
    except (json.JSONDecodeError, TypeError):
        findings = []

    # Stamp specialist name on each finding in case the model omitted it
    for f in findings:
        f.setdefault("specialist", specialist_name)

    duration_ms = round((time.perf_counter() - _t0) * 1000)

    logger.info(
        "Specialist complete",
        extra={
            "run_id": state["run_id"],
            "specialist": specialist_name,
            "findings_count": len(findings),
            "duration_ms": duration_ms,
        },
    )

    # Emit a per-specialist completion event so the DB has per-specialist
    # observability without needing a LangSmith trace to diagnose empty runs.
    try:
        from app.core.supabase import get_service_client
        get_service_client().table("run_events").insert({
            "run_id": state["run_id"],
            "event_type": "specialist.completed",
            "payload": {
                "specialist": specialist_name,
                "findings_count": len(findings),
                "duration_ms": duration_ms,
                "input_tokens": total_in,
                "output_tokens": total_out,
            },
        }).execute()
    except Exception as exc:
        logger.warning(
            "Failed to emit specialist.completed event",
            extra={"run_id": state["run_id"], "specialist": specialist_name, "error": str(exc)},
        )

    return {
        "findings": findings,
        "specialist_errors": [],
        "total_input_tokens": total_in,
        "total_output_tokens": total_out,
    }


def verifier_node(state: ReviewState) -> dict[str, Any]:
    """Check every finding against the code, and drop those it contradicts or repeats.

    If this stage fails, every finding is kept and the error is recorded: a review with
    false alarms is safer than one that silently lost a real problem.
    """
    findings = state["findings"]
    if not findings:
        return {"verified_findings": [], "dismissed_findings": []}

    _t0 = time.perf_counter()
    input_tokens = output_tokens = 0
    try:
        set_github_context(
            installation_id=state["github_installation_id"],
            repo_full_name=state["repo_full_name"],
            pr_head_sha=state["pr_head_sha"],
            pr_url=state["pr_url"],
        )
        sections = []
        for path in dict.fromkeys(f["file_path"] for f in findings if f.get("file_path")):
            try:
                code = relevant_code(fetch_file(path), [f for f in findings if f.get("file_path") == path])
            except GitHubError as exc:
                code = str(exc)
            sections.append(f"### {path}\n{code}")
        listed = [{"id": i, **finding} for i, finding in enumerate(findings)]
        user_msg = "Code:\n" + "\n\n".join(sections) + "\n\nFindings:\n" + json.dumps(listed)

        system = get_prompt("verifier").format(locale=state["locale"])
        response: AIMessage = _get_llm().invoke([SystemMessage(content=system), HumanMessage(content=user_msg)])  # type: ignore[assignment]
        usage: dict[str, Any] = response.usage_metadata or {}  # type: ignore[assignment]
        input_tokens, output_tokens = usage.get("input_tokens", 0), usage.get("output_tokens", 0)
        kept, dismissed = apply_decisions(findings, _extract_json(str(response.content))["decisions"])
        errors = []
    except Exception as exc:
        logger.error("Verifier failed, keeping all findings", extra={"run_id": state["run_id"], "error": str(exc)})
        kept, dismissed = findings, []
        errors = [{"specialist": "verifier", "error": f"{type(exc).__name__}: {exc}"}]

    logger.info(
        "Verifier complete",
        extra={
            "run_id": state["run_id"],
            "kept": len(kept),
            "dismissed": len(dismissed),
            "duration_ms": round((time.perf_counter() - _t0) * 1000),
        },
    )
    return {
        "verified_findings": kept,
        "dismissed_findings": dismissed,
        "specialist_errors": errors,
        "total_input_tokens": input_tokens,
        "total_output_tokens": output_tokens,
    }


def reviewed_findings(state: ReviewState | dict[str, Any]) -> list[dict[str, Any]]:
    """The findings to publish: the verified ones, or all of them if none were verified."""
    verified = state.get("verified_findings")
    findings: list[dict[str, Any]] = state.get("findings") or []
    return findings if verified is None else verified


def aggregator_node(state: ReviewState) -> dict[str, Any]:
    """Call the LLM with the aggregator prompt to deduplicate, rank, and summarise findings.

    Produces the final review object with verdict, summary, and cleaned finding list.
    """
    findings = reviewed_findings(state)
    logger.info(
        "Aggregator started",
        extra={"run_id": state["run_id"], "findings_count": len(findings)},
    )
    _t0 = time.perf_counter()

    system_template = get_prompt("aggregator")
    system = system_template.format(
        findings=json.dumps(findings),
        plan=json.dumps(state["plan"]),
        locale=state["locale"],
    )

    llm = _get_llm()
    agg_resp: AIMessage = llm.invoke([SystemMessage(content=system), HumanMessage(content="Produce the final review.")])  # type: ignore[assignment]

    agg_meta: dict[str, Any] = agg_resp.usage_metadata or {}  # type: ignore[assignment]
    input_tokens: int = agg_meta.get("input_tokens", 0)
    output_tokens: int = agg_meta.get("output_tokens", 0)

    try:
        parsed = _extract_json(str(agg_resp.content))
        final_review: dict[str, Any] = {
            "summary": parsed.get("summary", ""),
            "verdict": parsed.get("verdict", "comment"),
            "findings": parsed.get("findings", findings),
        }
    except (json.JSONDecodeError, AttributeError, TypeError) as exc:
        logger.warning("Aggregator JSON parse failed, using raw findings", extra={"error": str(exc)})
        final_review = {
            "summary": "Review complete.",
            "verdict": "comment",
            "findings": findings,
        }

    logger.info(
        "Aggregator complete",
        extra={
            "run_id": state["run_id"],
            "verdict": final_review["verdict"],
            "duration_ms": round((time.perf_counter() - _t0) * 1000),
        },
    )
    return {
        "final_review": final_review,
        "total_input_tokens": input_tokens,
        "total_output_tokens": output_tokens,
    }
