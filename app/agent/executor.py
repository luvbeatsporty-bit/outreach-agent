"""Stage 3.5-D Executor: policy-checked, budgeted, hard-deadline, traced tool execution."""
from __future__ import annotations

import json
import threading
import time
from typing import Any, Callable

from ..errors import PermissionDeniedError, to_error
from .budget import BudgetManager
from .policy import PolicyGuard
from .state import StateStore
from .tools import ToolRegistry, ToolResult


class Executor:
    def __init__(self, registry: ToolRegistry, policy: PolicyGuard, budget: BudgetManager, state_store: StateStore,
                 *, execution_id: str | None = None, worker_id: str | None = None):
        self.registry = registry
        self.policy = policy
        self.registry.bind_policy(policy)
        self.budget = budget
        self.state = state_store
        self.execution_id = execution_id
        self.worker_id = worker_id

    def execute(self, task_id: str, *, tool_name: str, arguments: dict[str, Any], step_id: str | None = None,
                cancel_check: Callable[[], bool] | None = None,
                abort_check: Callable[[], bool] | None = None) -> ToolResult:
        if cancel_check and cancel_check():
            result = ToolResult(ok=False, tool_name=tool_name, error_code="CANCELLED",
                                error_message="Tool execution cancelled before start", outcome_status="CANCELLED")
            self._trace(task_id, step_id, tool_name, arguments, result)
            return result
        if abort_check and abort_check():
            result = ToolResult(ok=False, tool_name=tool_name, error_code="HEARTBEAT_LOST",
                                error_message="Execution lease/heartbeat lost; tool handler not started",
                                outcome_status="UNKNOWN", terminated=False)
            self._trace(task_id, step_id, tool_name, arguments, result)
            return result
        spec = self.registry.get(tool_name)
        if not spec:
            result = ToolResult(ok=False, tool_name=tool_name, error_code="TOOL_NOT_FOUND",
                                error_message=f"Unknown tool: {tool_name}", outcome_status="FAILED")
            self._trace(task_id, step_id, tool_name, arguments, result)
            return result
        token = None
        try:
            token = self.policy.authorize(spec, arguments, task_id=task_id)
            self.budget.consume_tool_call(spec.cost_units)
        except PermissionDeniedError as exc:
            approval = None
            if exc.details.get("approval_required") and not exc.details.get("hard_blocked"):
                approval = self.policy.pending_approval(task_id, tool_name, arguments) or self.policy.request_approval(task_id, tool_name, arguments)
            result = ToolResult(ok=False, tool_name=tool_name, error_code=exc.code, error_message=str(exc),
                                outcome_status="FAILED")
            self._trace(task_id, step_id, tool_name, arguments, result)
            result.approval = approval  # type: ignore[attr-defined]
            return result
        except Exception as exc:
            err = to_error(exc)
            result = ToolResult(ok=False, tool_name=tool_name, error_code=err.code, error_message=str(err),
                                outcome_status="FAILED")
            self._trace(task_id, step_id, tool_name, arguments, result)
            return result
        timeout = spec.timeout_seconds
        if spec.execution_mode == "subprocess":
            # Subprocess timeout kills the child process group; no thread wait.
            result = self.registry.invoke(tool_name, arguments, authorization=token,
                                          verifier=self.policy, timeout_seconds=timeout,
                                          task_id=task_id, execution_id=self.execution_id,
                                          abort_check=abort_check)
        else:
            result = self._execute_in_process(task_id, tool_name, arguments, token, timeout,
                                              cancel_check, abort_check)
        self._trace(task_id, step_id, tool_name, arguments, result)
        return result

    def _execute_in_process(self, task_id: str, tool_name: str, arguments: dict[str, Any], token: Any,
                            timeout: float, cancel_check: Callable[[], bool] | None,
                            abort_check: Callable[[], bool] | None = None) -> ToolResult:
        """Run an in-process handler on a daemon thread without blocking past the deadline.

        Python threads cannot be safely force-terminated. Stage 3.9 P2-03 binds a
        DB-level execution guard to this worker thread so that after a heartbeat
        loss the handler can no longer commit persistent task state, and a result
        returned after lease loss is discarded as OUTCOME_UNKNOWN. Non-DB side
        effects of arbitrary thread handlers remain a documented capability limit;
        isolation-required tools must use execution_mode="subprocess".
        """
        box: dict[str, Any] = {}
        started = time.monotonic()

        def worker() -> None:
            try:
                if self.execution_id:
                    self.state.db.bind_execution_guard(
                        task_id=task_id, execution_id=self.execution_id,
                        worker_id=self.worker_id, abort_check=abort_check)
                box["result"] = self.registry.invoke(
                    tool_name, arguments, authorization=token, verifier=self.policy,
                    task_id=task_id, execution_id=self.execution_id, abort_check=abort_check,
                )
            except BaseException as exc:  # pragma: no cover - defensive
                box["error"] = exc
            finally:
                self.state.db.clear_execution_guard()

        thread = threading.Thread(target=worker, name=f"tool-{tool_name}", daemon=True)
        thread.start()
        deadline = started + timeout
        while thread.is_alive():
            if abort_check and abort_check():
                return ToolResult(
                    ok=False, tool_name=tool_name, error_code="HEARTBEAT_LOST",
                    error_message="Execution lease/heartbeat lost while tool was running; handler cannot be safely terminated (DB writes fenced)",
                    duration_ms=int((time.monotonic() - started) * 1000), outcome_status="UNKNOWN", terminated=False,
                )
            if cancel_check and cancel_check():
                cancelled_result = ToolResult(
                    ok=False, tool_name=tool_name, error_code="CANCELLED",
                    error_message="Cancellation requested while tool was running; handler cannot be safely terminated",
                    duration_ms=int((time.monotonic() - started) * 1000), outcome_status="UNKNOWN", terminated=False,
                )
                return cancelled_result
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                unknown = ToolResult(
                    ok=False, tool_name=tool_name, error_code="OUTCOME_UNKNOWN",
                    error_message=f"Tool {tool_name} exceeded {timeout}s deadline; in-process handler may still be running (no safe termination, no automatic retry)",
                    duration_ms=int((time.monotonic() - started) * 1000), outcome_status="UNKNOWN", terminated=False,
                )
                return unknown
            thread.join(timeout=min(0.02, remaining))
        if abort_check and abort_check():
            return ToolResult(
                ok=False, tool_name=tool_name, error_code="HEARTBEAT_LOST",
                error_message="Execution lease/heartbeat lost before handler result could be accepted; side effects unconfirmed",
                duration_ms=int((time.monotonic() - started) * 1000), outcome_status="UNKNOWN", terminated=False,
            )
        if "error" in box:
            err = to_error(box["error"])
            if isinstance(err.code, str) and err.code == "LEASE_LOST":
                return ToolResult(ok=False, tool_name=tool_name, error_code="HEARTBEAT_LOST",
                                  error_message=str(err), duration_ms=int((time.monotonic() - started) * 1000),
                                  outcome_status="UNKNOWN", terminated=False)
            return ToolResult(ok=False, tool_name=tool_name, error_code=err.code, error_message=str(err),
                              duration_ms=int((time.monotonic() - started) * 1000), outcome_status="FAILED")
        result = box.get("result")
        if not isinstance(result, ToolResult):
            return ToolResult(ok=False, tool_name=tool_name, error_code="OUTCOME_UNKNOWN",
                              error_message="Tool worker returned no result", outcome_status="UNKNOWN")
        result.duration_ms = int((time.monotonic() - started) * 1000)
        return result

    def _trace(self, task_id: str, step_id: str | None, tool_name: str, arguments: dict[str, Any], result: ToolResult) -> None:
        self.state.record_tool_call(
            task_id, step_id=step_id, tool_name=tool_name, arguments=arguments,
            result=result.output if result.ok else {"error_code": result.error_code, "error": result.error_message},
            status="ok" if result.ok else ("unknown" if result.outcome_status == "UNKNOWN" else "failed"),
            duration_ms=result.duration_ms, error_code=result.error_code, error_message=result.error_message,
            outcome_status=result.outcome_status, terminated=result.terminated,
            execution_id=self.execution_id, worker_id=self.worker_id,
        )
        self.state.db.audit("Agent Tool Called", None, "agent_tool", tool_name,
            {"task_id": task_id, "ok": result.ok, "permission": result.permission,
             "error_code": result.error_code, "outcome_status": result.outcome_status,
             "terminated": result.terminated, "pid": result.pid, "cleanup_error": result.cleanup_error,
             "arguments": json.dumps(arguments, default=str)[:800]})
