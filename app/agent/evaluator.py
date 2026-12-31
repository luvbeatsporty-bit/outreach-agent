"""Stage 3.7-D ResultEvaluator: deterministic, goal-aware task quality assessment.

Quality is never inferred from ``success=True`` alone. Deterministic rules compare
the original ``goal`` with tool observations, evidence payloads and the final
answer. Any semantic judgement beyond these rules requires a model and is NOT
performed here; unsupported completion claims are conservatively downgraded.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .budget import BudgetManager

QUALITY_SUCCESS = "SUCCESS"
QUALITY_PARTIAL = "PARTIAL_SUCCESS"
QUALITY_FAILED = "FAILED"
QUALITY_REVIEW = "NEEDS_REVIEW"
QUALITY_UNKNOWN = "UNKNOWN"

_FAILURE_STOP_REASONS = frozenset({
    "tool_failure", "invalid_arguments_json", "invalid_tool_arguments",
    "malformed_decision", "unavailable_tool", "queue_exhausted",
})
_REVIEW_STOP_REASONS = frozenset({"insufficient_information", "approval_required"})
_NON_SUCCESS_TERMINAL = frozenset({"icp_rejected", "policy_blocked", "blocked", "denied", "rejected"})
_EVIDENCE_TOOLS = frozenset({"research_company", "get_research_facts", "get_company_info", "generate_drafts"})

# Deterministic keyword -> requirement tag mapping (rule-based, not semantic NLU).
_GOAL_KEYWORDS: dict[str, tuple[str, ...]] = {
    "evidence": ("research", "verify", "fact", "source", "evidence", "调研", "研究", "验证", "核实", "证据", "背景"),
    "draft": ("draft", "email copy", "write", "草稿", "邮件内容", "撰写"),
    "icp": ("icp", "qualif", "资格", "筛选"),
    "send": ("send", "deliver", "发送", "触达", "投递"),
    "status": ("status", "analytics", "preview", "统计", "状态", "分析", "查看"),
}
_COMPLETION_CLAIMS = ("fully ", "completely ", "verified", "all done", "已完成", "全部完成", "已验证", "完全核实")
_SELF_SUCCESS_CLAIMS = ("successfully", "succeeded", "sent ", "delivered ", "已发送", "发送成功", "全部发送")
_FAILED_BUSINESS_STATUSES = frozenset({"FAILED", "ERROR", "UNKNOWN", "CANCELLED", "BLOCKED", "DENIED", "PARTIAL_SENT"})
_TRIVIAL_KEYS = frozenset({"ok", "success", "status", "outcome_status", "terminated", "cleanup_error",
                           "pid", "duration_ms", "error_code", "error"})
_CAMPAIGN_ID_RE = re.compile(r"\bcmp-[A-Za-z0-9_-]+")
_MULTI_OBJECTIVE_RE = re.compile(r"\s+(?:and|then|plus)\s+|[、，,；;]|以及|并且|然后")
_ANSWER_SENT_COUNT_RE = re.compile(
    r"\b(?:sent|delivered|emailed)\s+(\d[\d,]*)\b|\b(\d[\d,]*)\s+emails?\s+(?:were\s+)?(?:sent|delivered)", re.I)


@dataclass
class Evaluation:
    status: str  # continue | finished | awaiting_clarification | budget_stopped | cancelled | needs_review | failed | unknown
    reason: str
    confidence: float = 1.0
    quality: str = QUALITY_UNKNOWN
    reason_codes: list[str] = field(default_factory=list)
    evidence: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"status": self.status, "reason": self.reason, "confidence": self.confidence,
                "quality": self.quality, "reason_codes": list(self.reason_codes), "evidence": list(self.evidence)}


def _goal_requirements(goal: str) -> set[str]:
    text = (goal or "").lower()
    if not text.strip():
        return set()
    return {tag for tag, words in _GOAL_KEYWORDS.items() if any(w in text for w in words)}


def _is_trivial_output(out: dict[str, Any]) -> bool:
    """Stage 3.9 P2-04: {'ok': True} / {'status': 'OK'} is not business evidence."""
    if not out:
        return True
    return all(k in _TRIVIAL_KEYS for k in out)


def _business_failure(out: dict[str, Any]) -> tuple[bool, bool, str | None]:
    """Deterministic business-level failure/partial detection from tool output."""
    status = str(out.get("status") or out.get("send_status") or "").upper()
    if status in _FAILED_BUSINESS_STATUSES:
        return (status != "PARTIAL_SENT"), (status == "PARTIAL_SENT"), status
    if out.get("ok") is False or str(out.get("outcome_status") or "").upper() == "UNKNOWN":
        return True, False, "OK_FALSE_OR_UNKNOWN"
    for key in ("sent", "emails_sent", "generated", "count", "total_sent"):
        value = out.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value == 0:
            return True, False, f"{key}=0"
    return False, False, None


def _answer_sent_count(answer: str) -> int | None:
    match = _ANSWER_SENT_COUNT_RE.search(answer or "")
    if not match:
        return None
    raw = match.group(1) or match.group(2)
    try:
        return int(raw.replace(",", ""))
    except ValueError:
        return None


def _tool_sent_counts(observations: list[dict[str, Any]]) -> list[int]:
    counts: list[int] = []
    for o in observations:
        out = o.get("output")
        if not isinstance(out, dict):
            continue
        for key in ("sent", "emails_sent", "total_sent", "count"):
            value = out.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                counts.append(value)
    return counts


def _satisfied_tags(tool: str, out: dict[str, Any]) -> set[str]:
    tags: set[str] = set()
    if not out:
        return tags
    if tool == "research_company" and (out.get("evidence_count") or 0) > 0:
        tags.add("evidence")
    if tool in {"get_research_facts", "get_company_info"}:
        facts = out.get("research") or out.get("facts") or out
        if isinstance(facts, dict) and any(
            k not in {"company", "evidence_summary", "completion_status"}
            and v not in (None, "", "Unknown", "no_evidence") for k, v in facts.items()
        ):
            tags.add("evidence")
    if tool == "generate_drafts" and (out.get("generated") or 0) > 0:
        tags.add("draft")
    if tool == "check_icp" and ("qualified" in out or "status" in out):
        tags.add("icp")
    if tool in {"send_test_email", "notify_feishu"} and out.get("ok") is not False:
        tags.add("send")
    if tool in {"get_campaign_status", "get_analytics", "get_drafts", "classify_reply"} and len(out) > 0:
        tags.add("status")
    return tags


class ResultEvaluator:
    def evaluate(self, *, decision: Any, observations: list[dict[str, Any]],
                 budget: BudgetManager, loop_detected: bool = False, cancelled: bool = False,
                 goal: str = "", context: dict[str, Any] | None = None) -> Evaluation:
        if cancelled:
            return Evaluation("cancelled", "Cancelled by user or cancel callback", quality=QUALITY_FAILED,
                              reason_codes=["CANCELLED"], evidence=[{"type": "cancelled"}])
        if loop_detected:
            return Evaluation("budget_stopped", "Repeated identical tool call with no new progress; loop detected",
                              quality=QUALITY_FAILED, reason_codes=["LOOP_DETECTED"],
                              evidence=[{"type": "loop_detected"}])

        stop_reason = str(getattr(decision, "stop_reason", "") or "")
        action = str(getattr(decision, "action", "") or "")
        if action == "clarify":
            codes = ["CLARIFICATION_REQUIRED"]
            if stop_reason == "insufficient_information":
                codes.append("EVIDENCE_MISSING")
            elif stop_reason in {"invalid_arguments_json", "invalid_tool_arguments", "malformed_decision"}:
                codes.append("MALFORMED_DECISION")
            return Evaluation("awaiting_clarification",
                              getattr(decision, "clarification_question", "") or stop_reason or "More information required",
                              confidence=0.5, quality=QUALITY_REVIEW, reason_codes=codes,
                              evidence=[{"type": "clarification", "stop_reason": stop_reason}])

        if action != "finish":
            # Step budget is already reserved by BudgetManager.consume_step() before decide().
            return Evaluation("continue", "planner_selected_tool", quality=QUALITY_UNKNOWN)

        codes: list[str] = []
        evidence: list[dict[str, Any]] = []
        tool_observations = [o for o in observations if isinstance(o, dict) and o.get("tool_name")]
        failed = [o for o in tool_observations if o.get("ok") is False]
        succeeded = [o for o in tool_observations if o.get("ok") is True]
        unknowns = [o for o in tool_observations
                    if o.get("outcome_status") == "UNKNOWN" or str(o.get("error_code") or "") in {"OUTCOME_UNKNOWN", "SEND_OUTCOME_UNKNOWN"}]
        policy_blocks = [o for o in failed if str(o.get("error_code") or "") == "PERMISSION_DENIED"]
        hard_blocks = [o for o in failed if o.get("tool_name") in {"send_customer_emails", "bulk_outreach"}]
        hard_blocks = hard_blocks or [o for o in policy_blocks if o.get("hard_blocked")]
        real_failures = [o for o in failed if o not in policy_blocks]
        final_answer = str(getattr(decision, "final_answer", "") or "")

        for o in unknowns:
            codes.append("TOOL_UNKNOWN_OUTCOME")
            evidence.append({"type": "unknown_outcome", "tool": o.get("tool_name"), "error_code": o.get("error_code")})
        for o in policy_blocks:
            codes.append("POLICY_BLOCK_ENFORCED")
            if o in hard_blocks:
                codes.append("HARD_BLOCKED_DENIAL")
            evidence.append({"type": "policy_block", "tool": o.get("tool_name"), "error_code": o.get("error_code")})
        for o in real_failures:
            codes.append("TOOL_FAILURE")
            evidence.append({"type": "tool_failure", "tool": o.get("tool_name"), "error_code": o.get("error_code")})
        if (context or {}).get("policy_violations"):
            codes.append("POLICY_VIOLATION")
            evidence.append({"type": "policy_violation", "count": len((context or {})["policy_violations"])})

        # Evidence / fact quality checks for research and drafting tasks.
        satisfied_tags: set[str] = set()
        empty_success_tools: list[str] = []
        success_claim = any(word in final_answer.lower() for word in _COMPLETION_CLAIMS + _SELF_SUCCESS_CLAIMS)
        for o in succeeded:
            tool = str(o.get("tool_name") or "")
            out = o.get("output") or {}
            if not isinstance(out, dict):
                continue
            if not out and goal:
                empty_success_tools.append(tool)
                codes.append("EMPTY_TOOL_RESULT")
                evidence.append({"type": "empty_tool_result", "tool": tool})
            if out and _is_trivial_output(out):
                codes.append("WEAK_EVIDENCE")
                evidence.append({"type": "weak_evidence", "tool": tool, "reason": "trivial_output"})
            else:
                satisfied_tags.update(_satisfied_tags(tool, out))
            biz_failed, biz_partial, biz_detail = _business_failure(out)
            if biz_failed and success_claim:
                codes.append("TOOL_ANSWER_FACT_CONFLICT")
                evidence.append({"type": "fact_conflict", "tool": tool, "tool_status": biz_detail,
                                 "claim": "success_in_final_answer", "method": "deterministic_rule_mapping"})
            elif biz_partial and any(w in final_answer.lower() for w in _COMPLETION_CLAIMS):
                codes.append("TOOL_ANSWER_FACT_CONFLICT")
                evidence.append({"type": "fact_conflict", "tool": tool, "tool_status": biz_detail,
                                 "claim": "complete_in_final_answer", "method": "deterministic_rule_mapping"})
            if tool == "research_company" and (out.get("evidence_count") or 0) <= 0:
                codes.append("EVIDENCE_MISSING")
                evidence.append({"type": "no_sourced_evidence", "tool": tool, "company": out.get("company")})
            if tool in {"get_research_facts", "get_company_info"}:
                facts = out.get("research") or out.get("facts") or out
                if isinstance(facts, dict):
                    bad = [k for k, v in facts.items()
                           if k not in {"company", "evidence_summary", "completion_status"}
                           and v in (None, "", "Unknown", "no_evidence")]
                    if bad:
                        codes.append("UNRESOLVED_KEY_FIELDS")
                        evidence.append({"type": "unresolved_fields", "tool": tool, "fields": bad[:10]})
            if tool == "generate_drafts":
                if out.get("blocked_reason") or (out.get("generated") == 0):
                    codes.append("UNRESOLVED_KEY_FIELDS")
                    evidence.append({"type": "no_drafts", "tool": tool, "reason": out.get("blocked_reason")})
                if out.get("evidence_mismatches"):
                    codes.append("EVIDENCE_MISMATCH")
                    evidence.append({"type": "evidence_mismatch", "tool": tool, "count": len(out["evidence_mismatches"])})
            if out.get("fact_inconsistency"):
                codes.append("FACT_INCONSISTENCY")
                evidence.append({"type": "content_violation", "tool": tool, "kind": "fact_inconsistency"})
            if out.get("template_violation"):
                codes.append("TEMPLATE_VIOLATION")
                evidence.append({"type": "content_violation", "tool": tool, "kind": "template_violation"})
            if out.get("evidence_mismatch"):
                codes.append("EVIDENCE_MISMATCH")
                evidence.append({"type": "evidence_mismatch", "tool": tool})

        # Stage 4.2: for company research contracts, the contract defines required
        # evidence. The legacy heuristic maps '分析' to 'status' (campaign status),
        # which is a false requirement for company research analysis.
        contract = (context or {}).get("completion_contract")
        contract_task = contract.get("task_type") if isinstance(contract, dict) else ""
        # Stage 3.7-D: goal-aware deterministic consistency rules.
        required = _goal_requirements(goal)
        if contract_task == "COMPANY_RESEARCH":
            required.discard("status")
        missing = sorted(required - satisfied_tags)
        if required and "HARD_BLOCKED_DENIAL" not in codes:
            missing = sorted(required - satisfied_tags)
            if missing:
                codes.append("PARTIAL_GOAL_COVERAGE" if satisfied_tags else "GOAL_NOT_DEMONSTRATED")
                evidence.append({"type": "goal_coverage", "required": sorted(required),
                                 "satisfied": sorted(satisfied_tags & required), "missing": missing,
                                 "method": "deterministic_rule_mapping"})
            obj = _MULTI_OBJECTIVE_RE.split(goal.strip())
            if len([p for p in obj if p.strip()]) >= 2 and len(satisfied_tags & required) < len(required):
                if "MULTI_STEP_PARTIAL" not in codes:
                    codes.append("MULTI_STEP_PARTIAL")
                    evidence.append({"type": "multi_objective", "parts": len([p for p in obj if p.strip()]),
                                     "satisfied_tags": sorted(satisfied_tags & required)})
            campaign_ids = sorted(set(_CAMPAIGN_ID_RE.findall(goal)))
            if campaign_ids:
                serialized = " ".join(str(o.get("output") or "") for o in succeeded)
                if not any(cid in serialized for cid in campaign_ids):
                    codes.append("GOAL_OUTPUT_MISMATCH")
                    evidence.append({"type": "goal_entity_mismatch", "expected_campaigns": campaign_ids})
            if "evidence" in required and "evidence" not in satisfied_tags:
                codes.append("VERIFICATION_EVIDENCE_MISSING")
                evidence.append({"type": "no_verification_evidence", "required": "evidence",
                                 "evidence_tools_succeeded": [o.get("tool_name") for o in succeeded
                                                              if o.get("tool_name") in _EVIDENCE_TOOLS]})

        # Stage 3.9 P2-04: deterministic answer-vs-evidence checks independent of
        # goal keyword tags (rule-based, not semantic NLU).
        claims = any(word in final_answer.lower() for word in _COMPLETION_CLAIMS)
        if success_claim and (missing if required else (real_failures or empty_success_tools or "WEAK_EVIDENCE" in codes)):
            codes.append("ANSWER_EVIDENCE_CONFLICT")
            evidence.append({"type": "answer_conflict", "claim": "completion",
                             "unsupported_by": sorted(set(missing or []) | {"tool_failure"} if real_failures
                                                      else set(missing or []) | {"weak_or_empty_evidence"})})
        if claims and not succeeded:
            codes.append("UNSUPPORTED_COMPLETION_CLAIM")
            evidence.append({"type": "unsupported_claim", "method": "deterministic_rule_mapping"})
        answer_count = _answer_sent_count(final_answer)
        if answer_count is not None:
            tool_counts = _tool_sent_counts(succeeded)
            if tool_counts and answer_count > max(tool_counts):
                codes.append("ANSWER_COUNT_CONFLICT")
                evidence.append({"type": "count_conflict", "claimed_sent": answer_count,
                                 "max_tool_reported": max(tool_counts), "method": "deterministic_rule_mapping"})
            elif not tool_counts:
                codes.append("UNVERIFIABLE_NUMERIC_CLAIM")
                evidence.append({"type": "unverifiable_claim", "claimed_sent": answer_count,
                                 "method": "deterministic_rule_mapping"})
        if success_claim and (real_failures or unknowns) and "ANSWER_EVIDENCE_CONFLICT" not in codes:
            codes.append("ANSWER_EVIDENCE_CONFLICT")
            evidence.append({"type": "answer_conflict", "claim": "success",
                             "unsupported_by": ["tool_failure" if real_failures else "tool_unknown"],
                             "method": "deterministic_rule_mapping"})

        if stop_reason in _FAILURE_STOP_REASONS:
            codes.append("INCOMPLETE_GOAL")
        if stop_reason in _REVIEW_STOP_REASONS:
            codes.append("NEEDS_HUMAN_REVIEW")
        if stop_reason in {"interrupted", "cancelled", "timeout", "budget_stopped"}:
            codes.append("GOAL_INTERRUPTED")
            evidence.append({"type": "interruption", "stop_reason": stop_reason})
        if stop_reason in _NON_SUCCESS_TERMINAL:
            codes.append("GOAL_NOT_ACHIEVED")
            evidence.append({"type": "terminal_stop", "stop_reason": stop_reason})
        if not (final_answer or stop_reason or succeeded):
            codes.append("NO_ANSWER_OR_EVIDENCE")

        # Stage 4.2: contract-aware alignment. Optional evidence gaps are not
        # blockers once required contract evidence is satisfied; no FAILED/UNKNOWN
        # or NEEDS_REVIEW signal is ever upgraded here.
        if contract_task == "COMPANY_RESEARCH" and isinstance(contract, dict):
            from .contracts import (COMPLETION_ASSESSMENT_COMPLETED, COMPLETION_WITH_GAPS,
                                    CompletionContract, assess_contract)
            cc = CompletionContract(
                task_type=str(contract.get("task_type") or "COMPANY_RESEARCH"),
                required_evidence=tuple(contract.get("required_evidence") or ()),
                optional_evidence=tuple(contract.get("optional_evidence") or ()),
                completed_conditions=tuple(contract.get("completed_conditions") or ()),
                missing_conditions=tuple(contract.get("missing_conditions") or ()),
            )
            assessment = assess_contract(
                cc, goal=goal, observations=observations, context=context or {},
                final_answer=final_answer, stop_reason=stop_reason,
            )
            gaps = assessment.get("evidence_gaps") or []
            overclaim = bool(gaps and re.search(
                r"\b(fully|all|complete|completely|verified)\b|已完成|全部完成|完全核实|无缺口",
                final_answer, re.I))
            blocking = {
                "TOOL_UNKNOWN_OUTCOME", "POLICY_VIOLATION", "FACT_INCONSISTENCY",
                "TEMPLATE_VIOLATION", "EVIDENCE_MISMATCH", "ANSWER_EVIDENCE_CONFLICT",
                "GOAL_OUTPUT_MISMATCH", "TOOL_ANSWER_FACT_CONFLICT", "ANSWER_COUNT_CONFLICT",
                "TOOL_FAILURE", "EMPTY_TOOL_RESULT", "WEAK_EVIDENCE", "NEEDS_HUMAN_REVIEW",
                "INCOMPLETE_GOAL", "GOAL_INTERRUPTED", "GOAL_NOT_ACHIEVED",
                "UNSUPPORTED_COMPLETION_CLAIM", "UNVERIFIABLE_NUMERIC_CLAIM",
                "EVIDENCE_MISSING", "POLICY_BLOCK_ENFORCED", "HARD_BLOCKED_DENIAL",
            }
            if (not overclaim and not (set(codes) & blocking)
                    and not real_failures and not unknowns
                    and stop_reason not in (_REVIEW_STOP_REASONS | _FAILURE_STOP_REASONS)
                    and assessment["completion_status"] in {COMPLETION_ASSESSMENT_COMPLETED, COMPLETION_WITH_GAPS}
                    and "evidence" in satisfied_tags):
                relaxable = {
                    "GOAL_NOT_DEMONSTRATED", "PARTIAL_GOAL_COVERAGE", "MULTI_STEP_PARTIAL",
                    "VERIFICATION_EVIDENCE_MISSING", "UNRESOLVED_KEY_FIELDS",
                }
                codes = [c for c in codes if c not in relaxable]
                code = "EVIDENCE_GAPS_NOTED" if assessment["completion_status"] == COMPLETION_WITH_GAPS else "CONTRACT_SATISFIED"
                codes.append(code)
                evidence.append({
                    "type": "completion_contract", "completion_status": assessment["completion_status"],
                    "evidence_gaps": gaps[:10], "optional_gaps_non_blocking": True,
                    "method": "deterministic_task_contract",
                })

        codes = list(dict.fromkeys(codes))
        if "TOOL_UNKNOWN_OUTCOME" in codes:
            quality, status = QUALITY_UNKNOWN, "unknown"
            confidence = 0.2
        elif any(c in codes for c in ("POLICY_VIOLATION", "FACT_INCONSISTENCY", "TEMPLATE_VIOLATION",
                                      "EVIDENCE_MISMATCH", "ANSWER_EVIDENCE_CONFLICT", "GOAL_OUTPUT_MISMATCH",
                                      "TOOL_ANSWER_FACT_CONFLICT", "ANSWER_COUNT_CONFLICT")):
            quality, status = QUALITY_FAILED, "failed"
            confidence = 0.25
        elif any(c in codes for c in ("NEEDS_HUMAN_REVIEW", "EVIDENCE_MISSING", "UNRESOLVED_KEY_FIELDS",
                                      "MALFORMED_DECISION", "INCOMPLETE_GOAL", "EMPTY_TOOL_RESULT",
                                      "VERIFICATION_EVIDENCE_MISSING", "GOAL_NOT_DEMONSTRATED",
                                      "UNSUPPORTED_COMPLETION_CLAIM", "WEAK_EVIDENCE",
                                      "UNVERIFIABLE_NUMERIC_CLAIM")):
            quality, status = QUALITY_REVIEW, "needs_review"
            confidence = 0.4
        elif real_failures or ("TOOL_FAILURE" in codes and not succeeded):
            quality, status = QUALITY_FAILED, "failed"
            confidence = 0.3
        elif any(c in codes for c in ("PARTIAL_GOAL_COVERAGE", "MULTI_STEP_PARTIAL", "GOAL_INTERRUPTED",
                                      "POLICY_BLOCK_ENFORCED", "GOAL_NOT_ACHIEVED")) or "PARTIAL" in final_answer.upper():
            quality, status = QUALITY_PARTIAL, "finished"
            confidence = 0.6
        elif "NO_ANSWER_OR_EVIDENCE" in codes:
            quality, status = QUALITY_FAILED, "budget_stopped"
            confidence = 0.3
        elif required and not (satisfied_tags & required):
            quality, status = QUALITY_REVIEW, "needs_review"
            confidence = 0.4
        else:
            quality, status = QUALITY_SUCCESS, "finished"
            confidence = 0.9 if succeeded else 0.6
            codes.append("GOAL_EVIDENCE_CONSISTENT")
            evidence.append({"type": "goal_supported", "satisfied_tags": sorted(satisfied_tags & required),
                             "method": "deterministic_rule_mapping"})
        if not evidence:
            evidence.append({"type": "final_answer", "stop_reason": stop_reason, "has_answer": bool(final_answer)})
        reason = stop_reason or ("task_quality_assessed" if quality == QUALITY_SUCCESS else ",".join(codes))
        return Evaluation(status, reason, confidence=confidence, quality=quality,
                          reason_codes=codes, evidence=evidence)
