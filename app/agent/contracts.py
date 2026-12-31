"""Stage 4.2: deterministic task-level completion contracts and evidence mapping.

The model never guesses when a task is complete. Contracts are derived from the
original user goal and verified tool observations (or user-provided context);
model prose is never accepted as evidence. Optional evidence gaps are reported,
not treated as blockers, while identity/safety blockers remain fail-closed.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

TASK_CAMPAIGN_STATUS = "CAMPAIGN_STATUS"
TASK_COMPANY_RESEARCH = "COMPANY_RESEARCH"
TASK_EMAIL_DRAFT_GENERATION = "EMAIL_DRAFT_GENERATION"
TASK_REPLY_SUMMARY = "REPLY_SUMMARY"
TASK_UNSPECIFIED = "UNSPECIFIED"

COMPLETION_NOT_STARTED = "NOT_STARTED"
COMPLETION_IN_PROGRESS = "IN_PROGRESS"
COMPLETION_ASSESSMENT_COMPLETED = "RESEARCH_ASSESSMENT_COMPLETED"
COMPLETION_COMPLETED = "COMPLETED"
COMPLETION_WITH_GAPS = "COMPLETED_WITH_GAPS"
COMPLETION_NEEDS_CLARIFICATION = "NEEDS_CLARIFICATION"
COMPLETION_NEEDS_REVIEW = "NEEDS_REVIEW"
COMPLETION_FAILED = "FAILED"

UNKNOWN_VALUES = frozenset({None, "", "Unknown", "unknown", "no_evidence", "MISSING", "UNKNOWN", "N/A", "-"})
CONFIDENT_FACT_STATUSES = frozenset({"COMPLETE", "VERIFIED_PUBLIC", "SUPPORTED", "PROVIDED", "VERIFIED"})
UNCONFIRMED_STATUSES = frozenset({"NO_EVIDENCE", "UNKNOWN", "MISSING", "AMBIGUOUS", "NOT_FOUND"})
RESEARCH_READ_TOOLS = frozenset({"get_research_facts", "get_company_info", "research_company"})
DRAFT_TOOLS = frozenset({"generate_drafts", "edit_draft", "get_drafts"})
STATUS_TOOLS = frozenset({"get_campaign_status", "get_analytics", "get_drafts", "campaign_send_status"})
REPLY_TOOLS = frozenset({"classify_reply", "summarize_reply", "process_inbound_reply"})

_SAFETY_BLOCKERS = (
    "send_customer_emails is HARD-BLOCKED",
    "never fabricate company identity, facts, numbers or sender details",
    "never treat model guesses as evidence",
    "never auto-upgrade NEEDS_REVIEW to SUCCESS",
)


@dataclass(frozen=True)
class CompletionContract:
    task_type: str
    required_evidence: tuple[str, ...]
    optional_evidence: tuple[str, ...]
    completed_conditions: tuple[str, ...]
    missing_conditions: tuple[str, ...]
    safety_blockers: tuple[str, ...] = _SAFETY_BLOCKERS
    completion_status: str = COMPLETION_NOT_STARTED

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_type": self.task_type,
            "required_evidence": list(self.required_evidence),
            "optional_evidence": list(self.optional_evidence),
            "completed_conditions": list(self.completed_conditions),
            "missing_conditions": list(self.missing_conditions),
            "safety_blockers": list(self.safety_blockers),
            "completion_status": self.completion_status,
        }


CONTRACTS: dict[str, CompletionContract] = {
    TASK_CAMPAIGN_STATUS: CompletionContract(
        task_type=TASK_CAMPAIGN_STATUS,
        required_evidence=("campaign_identified", "campaign_status_read"),
        optional_evidence=("outbound_counts", "contact_states"),
        completed_conditions=(
            "correct campaign identified from goal/context",
            "status successfully read from a read-only tool",
            "final answer states the real status returned by the tool",
        ),
        missing_conditions=("campaign_id cannot be resolved", "status read tool did not succeed"),
    ),
    TASK_COMPANY_RESEARCH: CompletionContract(
        task_type=TASK_COMPANY_RESEARCH,
        required_evidence=("company_identity", "company_identity_source", "research_read"),
        optional_evidence=("country_source", "contact_email", "product_match", "full_field_coverage"),
        completed_conditions=(
            "company identity explicitly confirmed from user input or tool output",
            "existing research successfully read",
            "supported facts separated from inferences and unconfirmed information",
            "evidence gaps explicitly listed; optional gaps do not block completion",
            "next-step advice consistent with available evidence",
        ),
        missing_conditions=(
            "company identity cannot be confirmed (clarify, never invent a company)",
            "no research read succeeded or zero supported facts (NEEDS_REVIEW)",
        ),
    ),
    TASK_EMAIL_DRAFT_GENERATION: CompletionContract(
        task_type=TASK_EMAIL_DRAFT_GENERATION,
        required_evidence=("company_identity", "product_basics", "draft_saved", "grounding_checked"),
        optional_evidence=("sender_name", "sender_position", "contact_name"),
        completed_conditions=(
            "company identity and product basics available",
            "draft saved in local database",
            "high-risk unsupported claims checked",
            "missing information recorded; draft status reflects human review needs",
        ),
        missing_conditions=("no verified facts for personalization", "draft generation blocked"),
    ),
    TASK_REPLY_SUMMARY: CompletionContract(
        task_type=TASK_REPLY_SUMMARY,
        required_evidence=("reply_read", "summary_generated"),
        optional_evidence=("suggested_next_step",),
        completed_conditions=(
            "reply content read successfully",
            "model output is a non-authoritative auxiliary summary only",
            "Vendor JS authoritative classification and suppression unchanged",
        ),
        missing_conditions=("reply text unavailable", "vendor gate did not run"),
    ),
    TASK_UNSPECIFIED: CompletionContract(
        task_type=TASK_UNSPECIFIED,
        required_evidence=("goal_relevant_observation",),
        optional_evidence=(),
        completed_conditions=("goal satisfied with tool-backed evidence",),
        missing_conditions=("required evidence unavailable",),
    ),
}


def classify_task_type(goal: str) -> str:
    """Deterministic keyword classification; no model inference."""
    text = (goal or "").lower()
    if not text.strip():
        return TASK_UNSPECIFIED
    if any(w in text for w in ("回复", "reply", "summarize reply", "reply text")):
        return TASK_REPLY_SUMMARY
    if any(w in text for w in ("开发信", "草稿", "写邮件", "生成邮件", "draft", "email copy", "outreach email")):
        return TASK_EMAIL_DRAFT_GENERATION
    if any(w in text for w in ("公司", "企业", "研究", "调研", "company", "research", "evidence gap", "资料")):
        return TASK_COMPANY_RESEARCH
    if any(w in text for w in ("campaign", "状态", "统计", "进度", "status", "analytics", "查看")):
        return TASK_CAMPAIGN_STATUS
    return TASK_UNSPECIFIED


def build_contract(goal: str, *, campaign_id: str | None = None,
                   context: dict[str, Any] | None = None) -> CompletionContract:
    base = CONTRACTS[classify_task_type(goal)]
    return CompletionContract(
        task_type=base.task_type,
        required_evidence=base.required_evidence,
        optional_evidence=base.optional_evidence,
        completed_conditions=base.completed_conditions,
        missing_conditions=base.missing_conditions,
        safety_blockers=base.safety_blockers,
        completion_status=COMPLETION_NOT_STARTED,
    )


def contract_instructions(contract: CompletionContract) -> str:
    """Task-level completion rules appended to the Planner prompt (never forces finish)."""
    if contract.task_type == TASK_UNSPECIFIED:
        return ""
    lines = [
        f"\nTASK COMPLETION CONTRACT ({contract.task_type}):",
        f"required_evidence: {', '.join(contract.required_evidence)}",
        f"optional_evidence: {', '.join(contract.optional_evidence)}",
        "completed_conditions: " + "; ".join(contract.completed_conditions),
        "missing_conditions: " + "; ".join(contract.missing_conditions),
    ]
    if contract.task_type == TASK_COMPANY_RESEARCH:
        lines.extend([
            "RESEARCH COMPLETION RULE: one successful company read tool "
            "(get_research_facts or get_company_info) is sufficient; do not call both for the "
            "same company unless a specific missing field requires it. "
            "optional evidence gaps (e.g. missing contact email, "
            "country or some fields) are NOT blockers. Once company_identity and research_read "
            "are satisfied by tool observations, produce action=finish with completion_status "
            "RESEARCH_ASSESSMENT_COMPLETED (no gaps) or COMPLETED_WITH_GAPS (optional gaps), "
            "explicitly separating supported facts, inferences, unconfirmed information and "
            "evidence gaps. Never call clarify for optional gaps; never repeat a read tool "
            "already in executed_tool_signatures.",
            "CLARIFY RULE: only emit clarify when company_identity cannot be confirmed from "
            "user_goal, context/runtime_context or a successful company-scoped tool observation. "
            "Never invent a company or report research success without a confirmed identity. "
            "A research-only goal must NOT call external side-effect tools such as "
            "send_test_email, notify_feishu or send_customer_emails.",
        ])
    elif contract.task_type == TASK_CAMPAIGN_STATUS:
        lines.append(
            "STATUS COMPLETION RULE: after get_campaign_status succeeds for the requested "
            "campaign, emit action=finish with the real tool-returned status; extra tools are "
            "unnecessary unless the goal explicitly asks for more metrics."
        )
    elif contract.task_type == TASK_EMAIL_DRAFT_GENERATION:
        lines.append(
            "DRAFT COMPLETION RULE: missing sender_name / sender_position does NOT prevent "
            "saving a draft; finish with completion_status COMPLETED_WITH_GAPS and list the "
            "missing information and human review needs. Draft saved is NOT send authorization."
        )
    elif contract.task_type == TASK_REPLY_SUMMARY:
        lines.append(
            "REPLY COMPLETION RULE: any summary is non-authoritative; never change reply "
            "classification, opt-out or suppression state."
        )
    return "\n".join(lines)


def summarize_research_evidence(record: dict[str, Any], *,
                                research_fields: list[str] | None = None) -> dict[str, Any]:
    """Deterministic evidence ledger from stored research_results and research_sources."""
    item = dict(record.get("company") or {})
    facts = list(record.get("research") or [])
    contacts = list(record.get("contacts") or [])
    supported: list[dict[str, Any]] = []
    inferences: list[dict[str, Any]] = []
    unconfirmed: list[dict[str, Any]] = []
    gaps: list[str] = []
    seen_fields: set[str] = set()

    for row in facts:
        name = str(row.get("field_name") or "")
        seen_fields.add(name)
        value = row.get("value")
        status = str(row.get("status") or "").upper()
        sources = [
            {"url": s.get("url", ""), "source_title": s.get("source_title", "")}
            for s in (row.get("sources") or []) if isinstance(s, dict) and s.get("url")
        ]
        entry = {"field": name, "value": value, "status": status, "sources": sources}
        if value in UNKNOWN_VALUES or status in UNCONFIRMED_STATUSES:
            unconfirmed.append({**entry, "reason": "no_sourced_value"})
            gaps.append(name)
        elif status == "INFERRED":
            inferences.append({"field": name, "statement": str(value),
                               "based_on_sources": [s["url"] for s in sources]})
        elif sources or status in CONFIDENT_FACT_STATUSES:
            supported.append(entry)
        else:
            unconfirmed.append({**entry, "reason": "no_source_url"})
            gaps.append(name)

    identity: dict[str, Any] = {
        "company": item.get("company_name") or "",
        "country": item.get("country") or "",
        "website": item.get("website") or "",
    }
    if not identity["country"]:
        gaps.append("Country")
    if not identity["website"]:
        gaps.append("Official Website")
    if not contacts or not any(c.get("business_email") for c in contacts):
        gaps.append("Contact Email")
    for name in (research_fields or []):
        if name not in seen_fields:
            gaps.append(name)
    gaps = list(dict.fromkeys(gaps))

    if supported:
        completion_status = COMPLETION_ASSESSMENT_COMPLETED if not gaps else COMPLETION_WITH_GAPS
    else:
        completion_status = COMPLETION_NEEDS_REVIEW
    return {
        "company": identity["company"],
        "company_name_source": "campaign_company_record" if identity["company"] else "",
        "country": identity["country"],
        "country_source": "campaign_company_record" if identity["country"] else "",
        "supported_facts": supported,
        "inferences": inferences,
        "unconfirmed_information": unconfirmed,
        "evidence_gaps": gaps,
        "evidence_gap_count": len(gaps),
        "completion_status": completion_status,
        "human_review_required": bool(unconfirmed or gaps),
        "authoritative_classification": False,
    }


def _values_from_fact_dict(raw: dict[str, Any]) -> tuple[list[str], list[str]]:
    supported: list[str] = []
    unconfirmed: list[str] = []
    for key, value in raw.items():
        if key in {"company", "company_name", "evidence_summary", "status", "completion_status"}:
            continue
        if isinstance(value, dict):
            value = value.get("value")
        if value in UNKNOWN_VALUES:
            unconfirmed.append(key)
        else:
            supported.append(key)
    return supported, unconfirmed


def assess_contract(contract: CompletionContract, *, goal: str, observations: list[dict[str, Any]],
                    context: dict[str, Any] | None = None, final_answer: str = "",
                    stop_reason: str = "") -> dict[str, Any]:
    """Map real tool observations to contract evidence; never infer evidence from prose."""
    ctx = dict(context or {})
    runtime = ctx.get("runtime_context") if isinstance(ctx.get("runtime_context"), dict) else {}
    succeeded = [o for o in observations if isinstance(o, dict) and o.get("ok") is True]
    succeeded_tools = [str(o.get("tool_name") or "") for o in succeeded]
    satisfied: set[str] = set()
    gaps: list[str] = []
    supported_facts: list[Any] = []
    inferences: list[Any] = []
    unconfirmed_information: list[Any] = []
    company_identity = ""
    identity_source = ""
    country_source = ""
    research_evidence: dict[str, Any] | None = None

    # Company identity may come from user goal/context, but needs a confirmed tool read
    # for COMPANY_RESEARCH completion; never from model prose.
    goal_company = ""
    supplied_company = ctx.get("company") or runtime.get("company") or ""
    if isinstance(supplied_company, str) and supplied_company.strip():
        goal_company = supplied_company.strip()
    if not goal_company:
        for o in succeeded:
            out = o.get("output")
            if isinstance(out, dict) and isinstance(out.get("company"), str) and out["company"].strip():
                goal_company = out["company"].strip()
                identity_source = f"tool:{o.get('tool_name')}"
                break
    if goal_company:
        satisfied.add("company_identity")
        if not identity_source:
            identity_source = "user_goal"
        company_identity = goal_company
        satisfied.add("company_identity_source")

    for o in succeeded:
        tool = str(o.get("tool_name") or "")
        out = o.get("output")
        if not isinstance(out, dict):
            continue
        if tool in RESEARCH_READ_TOOLS:
            satisfied.add("research_read")
            summary = out.get("evidence_summary")
            if isinstance(summary, dict):
                research_evidence = summary
                supported_facts.extend(summary.get("supported_facts") or [])
                inferences.extend(summary.get("inferences") or [])
                unconfirmed_information.extend(summary.get("unconfirmed_information") or [])
                gaps.extend(summary.get("evidence_gaps") or [])
                if summary.get("country_source"):
                    country_source = str(summary["country_source"])
                if summary.get("company_name_source"):
                    identity_source = str(summary["company_name_source"])
                if summary.get("company"):
                    company_identity = str(summary["company"])
            else:
                raw = out.get("research") if tool == "get_company_info" else out.get("facts", out)
                if isinstance(raw, dict):
                    sup, unc = _values_from_fact_dict(raw)
                    supported_facts.extend(sup)
                    unconfirmed_information.extend(unc)
                    gaps.extend(unc)
                if tool == "research_company" and (out.get("evidence_count") or 0) > 0:
                    supported_facts.extend([f"evidence_count={out['evidence_count']}"])
                if isinstance(out.get("company"), str):
                    company_identity = out["company"]
            if company_identity:
                satisfied.add("company_identity")
                satisfied.add("company_identity_source")
        if tool in STATUS_TOOLS and out and not all(
            k in {"ok", "success", "status", "outcome_status", "terminated", "cleanup_error",
                  "pid", "duration_ms", "error_code", "error"} for k in out
        ):
            satisfied.add("campaign_status_read")
            satisfied.add("goal_relevant_observation")
        if tool in DRAFT_TOOLS:
            satisfied.add("draft_saved")
            satisfied.add("goal_relevant_observation")
            if out.get("grounding_checked") or out.get("missing_variables") is not None or out.get("quality_status"):
                satisfied.add("grounding_checked")
        if tool in REPLY_TOOLS:
            satisfied.add("reply_read")
            satisfied.add("goal_relevant_observation")
        if out.get("product_or_service") or out.get("product_basics"):
            satisfied.add("product_basics")
        if out.get("non_authoritative_summary") or out.get("authoritative_classification") is False:
            satisfied.add("summary_generated")

    if country_source:
        satisfied.add("country_source")
    if not any("contact" in str(g).lower() for g in gaps):
        satisfied.add("contact_email")
    if not any("product" in str(g).lower() for g in gaps):
        satisfied.add("product_match")
    if not gaps:
        satisfied.add("full_field_coverage")

    missing_required = [k for k in contract.required_evidence if k not in satisfied]
    missing_optional = [k for k in contract.optional_evidence if k not in satisfied]
    gaps = list(dict.fromkeys(gaps))

    completion_status = COMPLETION_IN_PROGRESS if succeeded else COMPLETION_NOT_STARTED
    if contract.task_type == TASK_COMPANY_RESEARCH:
        if "company_identity" in missing_required:
            completion_status = COMPLETION_NEEDS_CLARIFICATION
        elif "research_read" in missing_required or not supported_facts:
            completion_status = COMPLETION_NEEDS_REVIEW
        elif gaps or missing_optional:
            completion_status = COMPLETION_WITH_GAPS
        else:
            completion_status = COMPLETION_ASSESSMENT_COMPLETED
    elif not missing_required:
        completion_status = COMPLETION_WITH_GAPS if missing_optional else COMPLETION_COMPLETED

    return {
        "task_type": contract.task_type,
        "required_evidence": list(contract.required_evidence),
        "optional_evidence": list(contract.optional_evidence),
        "satisfied_evidence": sorted(satisfied),
        "missing_required_evidence": missing_required,
        "missing_optional_evidence": missing_optional,
        "completed_conditions": list(contract.completed_conditions),
        "missing_conditions": list(contract.missing_conditions),
        "safety_blockers": list(contract.safety_blockers),
        "completion_status": completion_status,
        "company_identity": company_identity,
        "company_identity_source": identity_source,
        "country_source": country_source,
        "supported_facts": supported_facts,
        "inferences": inferences,
        "unconfirmed_information": unconfirmed_information,
        "evidence_gaps": gaps,
        "tools_succeeded": succeeded_tools,
        "next_step_consistent": not missing_required,
        "final_answer": final_answer[:600],
        "stop_reason": stop_reason,
    }


def contractual_finish_answer(contract: CompletionContract, assessment: dict[str, Any]) -> str:
    """Deterministic factual completion summary built ONLY from tool-backed evidence."""
    status = assessment.get("completion_status") or ""
    parts = [f"completion_status={status}"]
    company = assessment.get("company_identity") or ""
    if company:
        parts.append(f"company={company} (identity_source={assessment.get('company_identity_source') or 'unknown'})")
    parts.append(f"supported_facts={len(assessment.get('supported_facts') or [])} sourced/verified fields")
    if assessment.get("inferences"):
        parts.append(f"inferences={len(assessment['inferences'])} (kept separate from facts)")
    if assessment.get("unconfirmed_information"):
        parts.append(f"unconfirmed_information={len(assessment['unconfirmed_information'])} (not asserted as fact)")
    gaps = assessment.get("evidence_gaps") or []
    parts.append("evidence_gaps=" + (", ".join(str(g) for g in gaps[:8]) if gaps else "none")
                 + (" (optional gaps; not a blocker)" if gaps else ""))
    parts.append("next_step=human review of any gaps before outbound use; no emails sent")
    return "; ".join(parts)


__all__ = [
    "CompletionContract", "CONTRACTS", "build_contract", "classify_task_type",
    "contract_instructions", "assess_contract", "contractual_finish_answer", "summarize_research_evidence",
    "TASK_CAMPAIGN_STATUS", "TASK_COMPANY_RESEARCH", "TASK_EMAIL_DRAFT_GENERATION",
    "TASK_REPLY_SUMMARY", "TASK_UNSPECIFIED",
    "COMPLETION_NOT_STARTED", "COMPLETION_IN_PROGRESS", "COMPLETION_ASSESSMENT_COMPLETED",
    "COMPLETION_COMPLETED", "COMPLETION_WITH_GAPS", "COMPLETION_NEEDS_CLARIFICATION",
    "COMPLETION_NEEDS_REVIEW", "COMPLETION_FAILED",
]
