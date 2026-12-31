"""Stage 2D AgentRuntime: model-driven plan -> tool -> observation -> replan loop."""
from __future__ import annotations

import json
import threading
from typing import Any, Callable

from ..db import utc_now
from ..errors import LeaseLostError, to_error
from ..recovery import recovery_lease_seconds
from ..errors import BudgetExceededError, to_error
from ..models import CampaignConfig, InboundMessage, Lead
from ..states import CampaignState, can_transition
from .budget import BudgetConfig, BudgetManager, LoopDetector
from .contracts import assess_contract, build_contract, summarize_research_evidence
from .evaluator import (Evaluation, QUALITY_FAILED, QUALITY_PARTIAL, QUALITY_REVIEW,
                        QUALITY_UNKNOWN, ResultEvaluator)
from .executor import Executor
from .planner import DeterministicTestPlanner, Planner
from .policy import PolicyGuard
from .state import StateStore
from .tools import ToolPermission, ToolRegistry, ToolSpec


def _obj_schema(props: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required or list(props), "additionalProperties": False}


class AgentRuntime:
    def __init__(self, db, engine, *, planner: Planner | None = None, registry: ToolRegistry | None = None,
                 budget_config: BudgetConfig | None = None, policy: PolicyGuard | None = None,
                 allow_external: bool = False, allowed_tools: set[str] | None = None):
        self.db = db
        self.engine = engine
        self.state = StateStore(db)
        self.budget_config = budget_config or BudgetConfig()
        self.policy = policy or PolicyGuard(db, allowed_tools=allowed_tools, allow_external=allow_external)
        self.registry = registry or self.build_default_registry(engine)
        self.registry.bind_policy(self.policy)
        self.planner = planner or DeterministicTestPlanner()
        self.evaluator = ResultEvaluator()
        self.loop_detector = LoopDetector()
        self._heartbeat_stop = threading.Event()
        self._heartbeat_thread: threading.Thread | None = None
        self._heartbeat_error: str | None = None
        self._heartbeat_lock = threading.Lock()

    # ----- Stage 3.7-C execution lease heartbeat -----
    def _set_heartbeat_error(self, message: str) -> None:
        with self._heartbeat_lock:
            if self._heartbeat_error is None:
                self._heartbeat_error = message

    def _heartbeat_abort_check(self) -> bool:
        with self._heartbeat_lock:
            return self._heartbeat_error is not None

    def _start_heartbeat(self, task_id: str) -> None:
        if self._heartbeat_thread is not None and self._heartbeat_thread.is_alive():
            # Stage 3.9 P3-06: never spawn a second heartbeat thread while the
            # previous execution's thread is still alive; record the conflict.
            self._set_heartbeat_error("HEARTBEAT_THREAD_STILL_ALIVE: refused duplicate heartbeat thread")
            return
        self._heartbeat_stop.clear()
        with self._heartbeat_lock:
            self._heartbeat_error = None
        execution_id = self.state.current_execution_id(task_id)
        worker_id = self.state.worker_id
        interval = max(1.0, recovery_lease_seconds() / 3.0)

        def loop() -> None:
            while not self._heartbeat_stop.wait(interval):
                try:
                    self.state.heartbeat(task_id, execution_id=execution_id, worker_id=worker_id)
                except LeaseLostError as exc:
                    self._set_heartbeat_error(f"LEASE_LOST: {exc}")
                    return
                except Exception as exc:
                    # One immediate retry distinguishes a transient DB lock from a real failure.
                    try:
                        self.state.heartbeat(task_id, execution_id=execution_id, worker_id=worker_id)
                    except Exception as exc2:
                        self._set_heartbeat_error(f"{to_error(exc2).code}: {exc2}")
                        return

        thread = threading.Thread(target=loop, name=f"agent-heartbeat-{task_id}", daemon=True)
        with self._heartbeat_lock:
            self._heartbeat_thread = thread
        thread.start()

    def _stop_heartbeat(self) -> None:
        """Stage 3.9 P3-06: retain the thread reference if join times out."""
        self._heartbeat_stop.set()
        thread = self._heartbeat_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.0)
            if thread.is_alive():
                self._set_heartbeat_error("HEARTBEAT_STOP_TIMEOUT: heartbeat thread still alive")
                return
        with self._heartbeat_lock:
            if self._heartbeat_thread is thread:
                self._heartbeat_thread = None

    # ----- business tool registration (D6) -----
    @classmethod
    def build_default_registry(cls, engine) -> ToolRegistry:
        reg = ToolRegistry()
        cid = _obj_schema({"campaign_id": {"type": "string"}})

        def _company(campaign_id: str, company: str) -> dict[str, Any]:
            return engine.show_research(campaign_id, company)

        def _research_fields(campaign_id: str) -> list[str]:
            try:
                config = engine._config(campaign_id)
                return list(dict.fromkeys(config.research_fields + config.custom_research_fields))
            except Exception:
                return []

        def _company_info(campaign_id: str, company: str) -> dict[str, Any]:
            record = _company(campaign_id, company)
            summary = summarize_research_evidence(record, research_fields=_research_fields(campaign_id))
            facts = {row["field_name"]: row.get("value") for row in record["research"]}
            return {
                "company": record["company"],
                "facts": facts,
                "evidence_summary": summary,
                "completion_status": summary["completion_status"],
            }

        def _research_facts(campaign_id: str, company: str) -> dict[str, Any]:
            record = _company(campaign_id, company)
            summary = summarize_research_evidence(record, research_fields=_research_fields(campaign_id))
            facts = {row["field_name"]: row.get("value") for row in record["research"]}
            return {
                "company": record["company"]["company_name"],
                "research": facts,
                "evidence_summary": summary,
                "completion_status": summary["completion_status"],
            }

        reg.register(ToolSpec(
            name="get_campaign_status", description="Read campaign state, outbound counts and contact states",
            permission=ToolPermission.READ_ONLY, parameters=cid, handler=engine.status,
        ))
        reg.register(ToolSpec(
            name="get_company_info", description="Read campaign-scoped company profile and stored facts with evidence summary",
            permission=ToolPermission.READ_ONLY, parameters=_obj_schema({"campaign_id": {"type": "string"}, "company": {"type": "string"}}),
            handler=_company_info,
        ))
        reg.register(ToolSpec(
            name="get_research_facts", description="Read verified research facts and evidence gaps for one company",
            permission=ToolPermission.READ_ONLY, parameters=_obj_schema({"campaign_id": {"type": "string"}, "company": {"type": "string"}}),
            handler=_research_facts,
        ))
        reg.register(ToolSpec(
            name="get_drafts", description="Read generated email drafts",
            permission=ToolPermission.READ_ONLY, parameters=cid, handler=engine.preview,
        ))
        reg.register(ToolSpec(
            name="get_analytics", description="Read campaign engagement analytics",
            permission=ToolPermission.READ_ONLY, parameters=cid, handler=engine.analytics,
        ))
        reg.register(ToolSpec(
            name="classify_reply", description="Classify a confirmed human reply text without side effects",
            permission=ToolPermission.READ_ONLY, parameters=_obj_schema({"text": {"type": "string"}}),
            handler=engine.classifier.classify,
        ))

        def _check_icp(campaign_id: str, company: str) -> dict[str, Any]:
            item = engine._resolve_company(campaign_id, company)
            config = engine._config(campaign_id)
            description = item.get("description") or ""
            status, reason, confidence = engine._deterministic_icp(item["company_name"], description, item.get("customer_type") or "", config.to_dict())
            return {"company": item["company_name"], "qualified": status == "QUALIFIED", "status": status, "reason": reason, "confidence": confidence}

        reg.register(ToolSpec(
            name="check_icp", description="Deterministically check whether a company satisfies campaign ICP include/exclude rules",
            permission=ToolPermission.READ_ONLY, parameters=_obj_schema({"campaign_id": {"type": "string"}, "company": {"type": "string"}}),
            handler=_check_icp,
        ))

        def _research_company(campaign_id: str, company: str) -> dict[str, Any]:
            item = engine._resolve_company(campaign_id, company)
            config = engine._config(campaign_id)
            fields = list(dict.fromkeys(config.research_fields + config.custom_research_fields)) or ["Company Name", "Official Website", "Company Summary"]
            context = engine._campaign_context(config, fields)
            setter = getattr(engine.research, "set_campaign_context", None)
            if setter:
                setter(context)
            lead = Lead(item.get("external_id") or company, item["company_name"], item.get("website") or "",
                        item.get("country") or "", item.get("admin_level_1") or "", item.get("city") or "",
                        item.get("customer_type") or "", item.get("description") or "", json.loads(item.get("source_urls_json") or "[]"))
            engine._set_provider_scope(engine.research, campaign_id, item["id"])
            values = engine.research.research_company(lead, fields, json.dumps(context, default=str))
            sources_by_field = getattr(engine.research, "last_sources", {}) or {}
            evidence_count = 0
            for field, value in values.items():
                sources = sources_by_field.get(field) or []
                evidence_count += len(sources)
                if value not in (None, "", "Unknown") and not sources:
                    value = "Unknown"
                engine._persist_research_result(campaign_id, item["id"], field, value,
                                                confidence=0.9 if value not in (None, "", "Unknown") else 0.0,
                                                status="complete" if value not in (None, "", "Unknown") else "no_evidence",
                                                sources=sources, query=f"agent research: {lead.company_name}")
            return {"company": item["company_name"], "fields": list(values), "evidence_count": evidence_count}

        reg.register(ToolSpec(
            name="research_company", description="Research a company and persist only sourced facts",
            permission=ToolPermission.LOCAL_WRITE, parameters=_obj_schema({"campaign_id": {"type": "string"}, "company": {"type": "string"}}),
            handler=_research_company, timeout_seconds=60.0,
        ))
        reg.register(ToolSpec(
            name="discover_leads", description="Run campaign lead discovery and ICP qualification",
            permission=ToolPermission.LOCAL_WRITE, parameters=cid, handler=engine.discover, timeout_seconds=120.0,
        ))
        reg.register(ToolSpec(
            name="research_contacts", description="Run public contact research for qualified companies",
            permission=ToolPermission.LOCAL_WRITE, parameters=cid, handler=engine.research_contacts, timeout_seconds=120.0,
        ))
        reg.register(ToolSpec(
            name="generate_drafts", description="Generate email drafts for qualified companies with active contacts",
            permission=ToolPermission.LOCAL_WRITE, parameters=cid, handler=engine.generate, timeout_seconds=120.0,
        ))
        reg.register(ToolSpec(
            name="edit_draft", description="Edit the literal subject/body of an unsent draft",
            permission=ToolPermission.LOCAL_WRITE,
            parameters=_obj_schema({"campaign_id": {"type": "string"}, "message_id": {"type": "string"}, "subject": {"type": "string"}, "body": {"type": "string"}}),
            handler=lambda campaign_id, message_id, subject, body: engine.update_draft(campaign_id, message_id, subject=subject, body=body),
        ))
        reg.register(ToolSpec(
            name="create_campaign", description="Create a validated local campaign from a JSON config",
            permission=ToolPermission.LOCAL_WRITE, parameters=_obj_schema({"config": {"type": "object"}}),
            handler=lambda config: engine.create_campaign(CampaignConfig.from_dict(config)),
        ))
        reg.register(ToolSpec(
            name="process_inbound_reply", description="Process an inbound reply idempotently with the authoritative vendor gate",
            permission=ToolPermission.LOCAL_WRITE,
            parameters=_obj_schema({"campaign_id": {"type": "string"}, "message": {"type": "object"}}),
            handler=lambda campaign_id, message: engine.process_inbound(campaign_id, InboundMessage(**message)),
        ))
        reg.register(ToolSpec(
            name="send_test_email", description="Send constrained test emails to the configured test recipient (requires human approval)",
            permission=ToolPermission.EXTERNAL_SIDE_EFFECT, requires_approval=True,
            parameters=cid, handler=engine.send_test, timeout_seconds=60.0,
            allow_uninterruptible_thread=True,
        ))
        reg.register(ToolSpec(
            name="notify_feishu", description="Post a test-only Feishu notification (requires human approval)",
            permission=ToolPermission.EXTERNAL_SIDE_EFFECT, requires_approval=True,
            parameters=_obj_schema({"campaign_id": {"type": "string"}, "event_type": {"type": "string"}, "message": {"type": "string"}}),
            handler=lambda campaign_id, event_type, message: engine._notify(campaign_id, engine._config(campaign_id).test_notification_channel_id, event_type, {"campaign": campaign_id, "summary": message}),
            allow_uninterruptible_thread=True,
        ))
        reg.register(ToolSpec(
            name="send_customer_emails", description="HARD-BLOCKED: customer/lead outreach is never authorized automatically",
            permission=ToolPermission.SENSITIVE_OPERATION, requires_approval=True,
            parameters=cid, handler=engine.start,
        ))
        return reg

    # ----- runtime loop -----
    def run(self, goal: str, *, campaign_id: str | None = None, context: dict[str, Any] | None = None,
            cancel_check: Callable[[], bool] | None = None) -> dict[str, Any]:
        budget = BudgetManager(self.budget_config)
        task_id = self.state.create_task(goal, campaign_id=campaign_id, planner=self.planner.name, budget=budget)
        if campaign_id:
            current = self.engine.campaign(campaign_id)["status"]
            if can_transition(current, CampaignState.PLANNING.value):
                self.engine._set_campaign_state(campaign_id, CampaignState.PLANNING.value, {"agent_task": task_id})
        return self._loop(task_id, goal, campaign_id, budget, dict(context or {}), cancel_check)

    def _loop(self, task_id: str, goal: str, campaign_id: str | None, budget: BudgetManager,
              context: dict[str, Any], cancel_check: Callable[[], bool] | None) -> dict[str, Any]:
        steps = self.state.get_steps(task_id)
        history = [{"step": s["step_no"], "decision": json.loads(s["decision_json"]), "observation": json.loads(s["tool_result_json"]) if s["tool_result_json"] else None}
                   for s in steps if s["status"] in {"ok", "failed"} and s["tool_result_json"]]
        # Rebuild loop-detection state from persisted observations so resume
        # cannot reset progress detection.
        for item in history:
            self.loop_detector.record(item["decision"].get("tool_name") or "", item["decision"].get("arguments") or {}, item["observation"])
        tool_specs = self.registry.describe_for_planner()
        execution_id = self.state.current_execution_id(task_id)
        worker_id = self.state.worker_id
        self.state.acquire_execution(task_id)
        self.executor = Executor(self.registry, self.policy, budget, self.state,
                                 execution_id=execution_id, worker_id=worker_id)
        step_no = max((int(s["step_no"]) for s in steps), default=0)
        self._start_heartbeat(task_id)
        try:
            return self._loop_active(task_id, goal, campaign_id, budget, context, cancel_check, history, tool_specs, step_no,
                                     execution_id=execution_id, worker_id=worker_id)
        finally:
            self._stop_heartbeat()

    def _planner_context(self, campaign_id: str | None) -> dict[str, Any]:
        """Compact, read-only entity context for the Planner; never dumps business data."""
        if not campaign_id:
            return {}
        try:
            camp = self.engine.campaign(campaign_id)
            companies = [
                r["company_name"] for r in self.db.fetchall(
                    "SELECT c.company_name FROM companies c JOIN campaign_contacts cc ON cc.company_id=c.id "
                    "WHERE cc.campaign_id=? ORDER BY c.company_name LIMIT 10", (campaign_id,))
            ]
            drafts = self.db.fetchone(
                "SELECT COUNT(*) n FROM outbound_messages WHERE campaign_id=? AND status IN ('draft','DRAFT_INCOMPLETE')",
                (campaign_id,))["n"]
            return {
                "campaign_id": campaign_id,
                "campaign_status": camp.get("status") if isinstance(camp, dict) else None,
                "available_companies": companies,
                "existing_draft_count": drafts,
            }
        except Exception:
            return {}

    def _loop_active(self, task_id: str, goal: str, campaign_id: str | None, budget: BudgetManager,
                     context: dict[str, Any], cancel_check: Callable[[], bool] | None,
                     history: list[dict[str, Any]], tool_specs: list[dict[str, Any]], step_no: int,
                     execution_id: str | None = None, worker_id: str | None = None) -> dict[str, Any]:
        fence = {"execution_id": execution_id, "worker_id": worker_id}
        contract = build_contract(goal, campaign_id=campaign_id, context=context)
        contract_dict = contract.to_dict()
        while True:
            if cancel_check and cancel_check():
                return self._finalize(task_id, "cancelled", "Cancelled by user", budget,
                                      evaluation=Evaluation("cancelled", "Cancelled by user", quality=QUALITY_FAILED,
                                                            reason_codes=["CANCELLED"]), **fence)
            try:
                budget.consume_step()
            except BudgetExceededError as exc:
                return self._finalize(task_id, "budget_stopped", str(exc), budget,
                                      evaluation=self._stop_evaluation("budget_stopped", str(exc), budget), **fence)
            try:
                planner_context = dict(context)
                planner_context["runtime_context"] = self._planner_context(campaign_id)
                planner_context["completion_contract"] = contract_dict
                decision = self.planner.decide(goal=goal, campaign_id=campaign_id, context=planner_context,
                                               tools=tool_specs, history=history, budget=budget)
                usage = (decision.usage or {}).get("usage") or {}
                budget.consume_model_call(input_tokens=int(usage.get("input_tokens") or 0),
                                          output_tokens=int(usage.get("output_tokens") or 0),
                                          cost=float((decision.usage or {}).get("estimated_cost") or 0.0))
            except BudgetExceededError as exc:
                return self._finalize(task_id, "budget_stopped", str(exc), budget,
                                      evaluation=self._stop_evaluation("budget_stopped", str(exc), budget), **fence)
            except Exception as exc:
                err = to_error(exc)
                return self._finalize(task_id, "failed", f"{err.code}: {err}", budget, error_code=err.code,
                                      evaluation=Evaluation("failed", err.code, quality=QUALITY_FAILED,
                                                            reason_codes=["PLANNER_ERROR", err.code],
                                                            evidence=[{"type": "planner_error", "error_code": err.code}]),
                                      **fence)
            step_no += 1
            eval_context = {**context, "completion_contract": contract_dict,
                            "runtime_context": planner_context.get("runtime_context", {})}
            observations = [h["observation"] for h in history]
            evaluation = self.evaluator.evaluate(decision=decision, observations=observations,
                                                 budget=budget, goal=goal, context=eval_context)
            if evaluation.status != "continue":
                # Lifecycle status stays backward compatible; quality is an explicit
                # independent assessment of whether the goal was actually achieved.
                lifecycle_status = "finished" if evaluation.status in {"finished", "needs_review", "failed", "unknown"} else evaluation.status
                self.state.append_step(task_id, step_no=step_no, decision=decision.to_dict(), status=lifecycle_status, **fence)
                answer = decision.final_answer or decision.clarification_question or evaluation.reason
                assessment = assess_contract(
                    contract, goal=goal, observations=observations, context=eval_context,
                    final_answer=answer, stop_reason=decision.stop_reason,
                )
                return self._finalize(task_id, lifecycle_status, answer, budget,
                                      error_code=decision.stop_reason if lifecycle_status != "finished" else None,
                                      final_answer=answer, stop_reason=evaluation.reason, evaluation=evaluation,
                                      extra={"completion_contract": assessment}, **fence)
            if self._heartbeat_abort_check():
                return self._finalize(task_id, "failed", f"Heartbeat lost: {self._heartbeat_error}", budget,
                                      error_code="HEARTBEAT_LOST",
                                      evaluation=Evaluation("failed", "HEARTBEAT_LOST", quality=QUALITY_FAILED,
                                                            reason_codes=["HEARTBEAT_LOST"],
                                                            evidence=[{"type": "heartbeat_lost", "detail": self._heartbeat_error}]),
                                      **fence)
            result = self.executor.execute(task_id, tool_name=decision.tool_name, arguments=decision.arguments,
                                           step_id=f"step-{task_id}-{step_no}",
                                           cancel_check=cancel_check, abort_check=self._heartbeat_abort_check)
            if result.error_code == "HEARTBEAT_LOST" or self._heartbeat_abort_check():
                # Stage 3.9 P2-03: an in-flight thread handler may still be alive;
                # refuse to commit any new task state on a lost-lease execution.
                return self._finalize(task_id, "failed", f"Heartbeat lost: {self._heartbeat_error}", budget,
                                      error_code="HEARTBEAT_LOST",
                                      evaluation=Evaluation("failed", "HEARTBEAT_LOST", quality=QUALITY_UNKNOWN,
                                                            reason_codes=["HEARTBEAT_LOST", "SIDE_EFFECT_UNCONFIRMED"],
                                                            evidence=[{"type": "heartbeat_lost", "detail": self._heartbeat_error,
                                                                       "tool": decision.tool_name}]),
                                      **fence)
            obs = result.to_observation()
            self.state.append_step(task_id, step_no=step_no, decision=decision.to_dict(), tool_name=decision.tool_name,
                                   arguments=decision.arguments, result=obs,
                                   status="ok" if result.ok else "failed", error_message=result.error_message, **fence)
            history.append({"step": step_no, "decision": decision.to_dict(), "observation": obs})
            self.state.update_budget(task_id, budget, **fence)
            approval = getattr(result, "approval", None)
            if approval:
                return self._finalize(task_id, "awaiting_approval", "Human approval required before external side effect",
                                      budget, error_code="PERMISSION_DENIED", approval=approval,
                                      evaluation=Evaluation("awaiting_approval", "Human approval required",
                                                            quality=QUALITY_REVIEW, reason_codes=["HUMAN_APPROVAL_REQUIRED"],
                                                            evidence=[{"type": "approval", "approval_id": approval.get("approval_id")}]),
                                      **fence)
            if self.loop_detector.record(decision.tool_name, decision.arguments, obs):
                return self._finalize(task_id, "budget_stopped", "Loop detected: identical tool call with no new progress",
                                      budget, error_code="LOOP_DETECTED",
                                      evaluation=Evaluation("budget_stopped", "LOOP_DETECTED", quality=QUALITY_FAILED,
                                                            reason_codes=["LOOP_DETECTED"],
                                                            evidence=[{"type": "loop_detected", "tool": decision.tool_name}]),
                                      **fence)

    @staticmethod
    def _stop_evaluation(status: str, message: str, budget: BudgetManager) -> Evaluation:
        used = budget.to_dict()
        codes = ["BUDGET_EXCEEDED"]
        quality = QUALITY_PARTIAL if used.get("used_tool_calls") else QUALITY_FAILED
        return Evaluation(status, message, quality=quality, reason_codes=codes,
                          evidence=[{"type": "budget", "used_steps": used.get("used_steps"),
                                     "used_tool_calls": used.get("used_tool_calls")}])

    def _finalize(self, task_id: str, status: str, message: str, budget: BudgetManager, *,
                  error_code: str | None = None, final_answer: str | None = None,
                  stop_reason: str | None = None, approval: dict[str, Any] | None = None,
                  evaluation: Evaluation | None = None, extra: dict[str, Any] | None = None,
                  execution_id: str | None = None, worker_id: str | None = None) -> dict[str, Any]:
        fence = {"execution_id": execution_id, "worker_id": worker_id}
        self.state.update_budget(task_id, budget, **fence)
        if evaluation is None:
            if status == "awaiting_clarification":
                evaluation = Evaluation(status, message, quality=QUALITY_REVIEW,
                                        reason_codes=["CLARIFICATION_REQUIRED"])
            elif status == "finished":
                evaluation = Evaluation(status, message, quality=QUALITY_UNKNOWN,
                                        reason_codes=["NO_QUALITY_ASSESSMENT"])
            else:
                evaluation = Evaluation(status, message, quality=QUALITY_FAILED,
                                        reason_codes=[error_code or status.upper()])
        result = {
            "ok": status in {"finished", "awaiting_approval", "awaiting_clarification"},
            "task_id": task_id, "status": status, "answer": final_answer or message,
            "stop_reason": stop_reason or error_code or status, "error_code": error_code,
            "quality": evaluation.quality, "reason_codes": list(evaluation.reason_codes),
            "evidence": list(evaluation.evidence), "evaluation": evaluation.to_dict(),
            "budget": budget.to_dict(), "trace": {"steps": len(self.state.get_steps(task_id)),
                                                 "tool_calls": len(self.state.get_tool_calls(task_id))},
        }
        if approval:
            result["approval"] = approval
        if extra:
            result.update(extra)
        self.state.update_task(task_id, status=status, result=result, error_code=error_code,
                               error_message=None if status == "finished" else message, **fence)
        return result

    def resume(self, task_id: str, *, cancel_check: Callable[[], bool] | None = None,
               budget_config: BudgetConfig | None = None) -> dict[str, Any]:
        task = self.state.load_task(task_id)
        if not task:
            raise ValueError(f"Agent task not found: {task_id}")
        if task["status"] in {"running", "finished", "cancelled"}:
            raise ValueError(f"Task {task_id} cannot be resumed from status {task['status']}")
        self._stop_heartbeat()
        # Stage 3.9 P2-02: rotate to a fresh execution FIRST so the resumed worker
        # owns a valid fence before writing 'running'; stale workers are rejected.
        if task["status"] != "awaiting_approval":
            self.state.rotate_execution_id(task_id, reason=f"resume from {task['status']}",
                                           worker_id=self.state.worker_id)
            self.policy.revoke_task_approvals(task_id, reason="execution_rotated_on_resume")
        else:
            self.state.acquire_execution(task_id)
        self.state.update_task(task_id, status="running", execution_id=self.state.current_execution_id(task_id),
                               worker_id=self.state.worker_id)
        self.state.heartbeat(task_id)
        context = json.loads(task["context_json"] or "{}")
        budget = self.state.restore_budget(task_id, budget_config=budget_config)
        return self._loop(task_id, task["goal"], task["campaign_id"], budget, context, cancel_check)

    def approve(self, approval_id: str, *, approver: str) -> dict[str, Any]:
        return self.policy.approve(approval_id, approver=approver)

    def cancel(self, task_id: str, *, reason: str = "cancelled by user") -> dict[str, Any]:
        task = self.state.load_task(task_id)
        if not task:
            raise ValueError(f"Agent task not found: {task_id}")
        if task["status"] in {"finished", "cancelled"}:
            raise ValueError(f"Task {task_id} cannot be cancelled from status {task['status']}")
        self.policy.revoke_task_approvals(task_id, reason="task_cancelled")
        self._stop_heartbeat()
        active = self.state.current_execution_id(task_id)
        ex = self.db.fetchone("SELECT worker_id FROM agent_executions WHERE task_id=? AND execution_id=?",
                              (task_id, active))
        # Operator cancellation fences to the active execution identity (not a stale one).
        self.state.update_task(task_id, status="cancelled", result={"ok": False, "status": "cancelled", "reason": reason},
                               execution_id=active, worker_id=(ex["worker_id"] if ex and ex["worker_id"] else None))
        self.db.execute("UPDATE agent_executions SET status='cancelled',finished_at=?,reason=? WHERE task_id=? AND execution_id=? AND status='running'",
                        (utc_now(), reason, task_id, active))
        return {"task_id": task_id, "status": "cancelled", "reason": reason}

    def trace(self, task_id: str) -> dict[str, Any]:
        task = self.state.load_task(task_id)
        if not task:
            raise ValueError(f"Agent task not found: {task_id}")
        return {
            "task": {k: (json.loads(v) if k.endswith("_json") and v else v) for k, v in task.items()},
            "steps": [{**s, "decision_json": json.loads(s["decision_json"]),
                       "tool_arguments_json": json.loads(s["tool_arguments_json"] or "{}"),
                       "tool_result_json": json.loads(s["tool_result_json"]) if s["tool_result_json"] else None}
                      for s in self.state.get_steps(task_id)],
            "tool_calls": [{**c, "arguments_json": json.loads(c["arguments_json"] or "{}"),
                            "result_json": json.loads(c["result_json"]) if c["result_json"] else None}
                           for c in self.state.get_tool_calls(task_id)],
            "budget": self.state.get_budget(task_id),
            "approvals": self.state.get_approvals(task_id),
            "planner": self.planner.name,
        }
