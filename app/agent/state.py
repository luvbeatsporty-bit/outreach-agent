"""Stage 2D StateStore: persistent Agent task, plan, steps, tool calls and budget."""
from __future__ import annotations

import os
import socket
from datetime import UTC, datetime, timedelta
from typing import Any

from ..db import json_dumps, utc_now
from ..errors import LeaseLostError
from .budget import BudgetConfig, BudgetManager


def default_worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


class StateStore:
    def __init__(self, db, *, worker_id: str | None = None):
        self.db = db
        self.worker_id = worker_id or default_worker_id()
        # Stage 3.9 P2-02: execution identity owned by this store instance.
        # Every task-state write is fenced to the execution/worker that created
        # or acquired the task, inside the same database transaction.
        self._owned_executions: dict[str, tuple[str, str]] = {}

    def create_task(self, goal: str, *, campaign_id: str | None, planner: str, budget: BudgetManager,
                    worker_id: str | None = None) -> str:
        task_id = f"task-{__import__('uuid').uuid4().hex[:12]}"
        now = utc_now()
        execution_id = "exec-1"
        worker = worker_id or self.worker_id
        with self.db.transaction(immediate=True):
            from ..recovery import recovery_lease_until
            self.db.execute("INSERT INTO agent_tasks(id,campaign_id,goal,status,planner,plan_json,context_json,execution_id,lease_until,heartbeat_at,created_at,updated_at) VALUES(?,?,?,'running',?,?,?,?,?,?,?,?)",
                            (task_id, campaign_id, goal[:4000], planner, "[]", json_dumps({"campaign_id": campaign_id, "budget": budget.to_dict()}), execution_id, recovery_lease_until(), now, now, now))
            self.db.execute("INSERT INTO agent_executions(execution_id,task_id,status,started_at,heartbeat_at,lease_until,worker_id) VALUES(?,?,'running',?,?,?,?)",
                            (execution_id, task_id, now, now, recovery_lease_until(), worker))
            self.db.execute("INSERT INTO agent_budgets(task_id,max_steps,max_tool_calls,max_model_calls,used_steps,used_tool_calls,used_model_calls,input_tokens,output_tokens,estimated_cost,timeout_seconds,token_budget,cost_budget,started_at,deadline_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (task_id, budget.config.max_steps, budget.config.max_tool_calls, budget.config.max_model_calls,
                             budget.used_steps, budget.used_tool_calls, budget.used_model_calls, budget.input_tokens,
                             budget.output_tokens, budget.estimated_cost, budget.config.timeout_seconds,
                             budget.config.token_budget, budget.config.cost_budget, budget.started_at, budget.deadline.isoformat()))
            self.db.audit("Agent Task Created", campaign_id, "agent_task", task_id, {"goal": goal[:400], "planner": planner, "execution_id": execution_id})
        self._owned_executions[task_id] = (execution_id, worker)
        return task_id

    def current_execution_id(self, task_id: str) -> str:
        row = self.db.fetchone("SELECT execution_id FROM agent_tasks WHERE id=?", (task_id,))
        return (row["execution_id"] if row and row["execution_id"] else "exec-1")

    def rotate_execution_id(self, task_id: str, *, reason: str, worker_id: str | None = None) -> str:
        """Start a new execution context; old approvals are invalidated by the caller."""
        with self.db.transaction(immediate=True):
            row = self.db.fetchone("SELECT execution_id FROM agent_tasks WHERE id=?", (task_id,))
            current = (row["execution_id"] if row and row["execution_id"] else "exec-0")
            try:
                seq = int(str(current).rsplit("-", 1)[-1])
            except ValueError:
                seq = 0
            new_id = f"exec-{seq + 1}"
            now = utc_now()
            from ..recovery import recovery_lease_until
            lease = recovery_lease_until()
            self.db.execute("UPDATE agent_tasks SET execution_id=?,lease_until=?,heartbeat_at=?,updated_at=? WHERE id=?",
                            (new_id, lease, now, now, task_id))
            self.db.execute("UPDATE agent_executions SET status='superseded',finished_at=?,reason=? WHERE task_id=? AND status='running'",
                            (now, reason, task_id))
            self.db.execute("INSERT INTO agent_executions(execution_id,task_id,status,started_at,heartbeat_at,lease_until,worker_id) VALUES(?,?,'running',?,?,?,?)",
                            (new_id, task_id, now, now, lease, worker_id or self.worker_id))
            self.db.audit("Agent Execution Rotated", None, "agent_task", task_id,
                          {"from": current, "to": new_id, "reason": reason})
        self._owned_executions[task_id] = (new_id, worker_id or self.worker_id)
        return new_id

    def _fence(self, task_id: str, *, execution_id: str | None = None,
               worker_id: str | None = None,
               require_running_execution: bool = False) -> str:
        """Atomic execution/worker fencing called inside a write transaction.

        Validates the task's active execution_id, the worker identity and the
        execution row status before ANY task-state write. A stale worker whose
        execution was rotated or superseded cannot refresh leases or overwrite
        the new execution's state.
        """
        row = self.db.fetchone("SELECT status,execution_id FROM agent_tasks WHERE id=?", (task_id,))
        if not row or row["status"] not in {"running", "awaiting_approval", "finished", "cancelled",
                                            "failed", "budget_stopped", "awaiting_clarification"}:
            raise LeaseLostError(f"Task {task_id} is missing or has an unknown status")
        active = row["execution_id"] or "exec-1"
        owned = self._owned_executions.get(task_id)
        expected_exec = execution_id or (owned[0] if owned else None)
        if expected_exec and expected_exec != active:
            raise LeaseLostError("Execution was rotated; stale worker cannot write task state")
        expected_worker = worker_id or (owned[1] if owned else None) or self.worker_id
        ex = self.db.fetchone("SELECT status,worker_id FROM agent_executions WHERE execution_id=? AND task_id=?",
                              (active, task_id))
        if require_running_execution and ex and ex["status"] != "running":
            raise LeaseLostError(f"Execution {active} is not running; stale worker cannot write task state")
        if ex and ex["worker_id"] and ex["worker_id"] != expected_worker:
            raise LeaseLostError("Worker identity does not match active execution")
        return active

    def acquire_execution(self, task_id: str) -> str:
        """Bind this store instance to the task's current active execution (e.g. on resume)."""
        exec_id = self._fence(task_id)
        self._owned_executions[task_id] = (exec_id, self.worker_id)
        return exec_id

    def heartbeat(self, task_id: str, *, execution_id: str | None = None,
                  worker_id: str | None = None, now: str | None = None,
                  lease_until: str | None = None, grace_seconds: int = 10) -> bool:
        """Stage 3.7-C: refresh lease_until/heartbeat_at for the active execution.

        Fails closed with LeaseLostError when the task is terminal, the execution
        was rotated/abandoned, the worker identity differs, or the lease has been
        expired beyond a short grace window (transient DB lock vs real lease loss).
        """
        from ..recovery import recovery_lease_until
        now = now or utc_now()
        now_dt = datetime.fromisoformat(now)
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=UTC)
        worker = worker_id or self.worker_id
        with self.db.transaction(immediate=True):
            row = self.db.fetchone("SELECT status,execution_id,lease_until FROM agent_tasks WHERE id=?", (task_id,))
            if not row or row["status"] != "running":
                raise LeaseLostError(f"Task {task_id} is not active: {row['status'] if row else 'missing'}")
            exec_id = execution_id or row["execution_id"]
            if exec_id != row["execution_id"]:
                raise LeaseLostError("Execution was rotated; stale worker cannot refresh lease")
            ex = self.db.fetchone("SELECT status,worker_id FROM agent_executions WHERE execution_id=? AND task_id=?",
                                  (exec_id, task_id))
            if not ex or ex["status"] != "running":
                raise LeaseLostError(f"Execution {exec_id} is not running")
            if ex["worker_id"] and ex["worker_id"] != worker:
                raise LeaseLostError("Worker identity does not match active execution")
            lease_ts = row["lease_until"]
            if lease_ts:
                lease_dt = datetime.fromisoformat(lease_ts)
                if lease_dt.tzinfo is None:
                    lease_dt = lease_dt.replace(tzinfo=UTC)
                if (now_dt - lease_dt) > timedelta(seconds=grace_seconds):
                    raise LeaseLostError("Lease expired beyond grace window; recovery may have taken over")
            lease = lease_until or recovery_lease_until()
            self.db.execute("UPDATE agent_tasks SET lease_until=?,heartbeat_at=?,updated_at=? WHERE id=?",
                            (lease, now, now, task_id))
            self.db.execute("UPDATE agent_executions SET lease_until=?,heartbeat_at=? WHERE execution_id=? AND task_id=? AND status='running'",
                            (lease, now, exec_id, task_id))
        return True

    def load_task(self, task_id: str) -> dict[str, Any] | None:
        row = self.db.fetchone("SELECT * FROM agent_tasks WHERE id=?", (task_id,))
        if not row:
            return None
        return dict(row)

    def save_plan(self, task_id: str, plan: list[dict[str, Any]], *,
                  execution_id: str | None = None, worker_id: str | None = None) -> None:
        with self.db.transaction(immediate=True):
            self._fence(task_id, execution_id=execution_id, worker_id=worker_id)
            self.db.execute("UPDATE agent_tasks SET plan_json=?,updated_at=? WHERE id=?", (json_dumps(plan), utc_now(), task_id))

    def append_step(self, task_id: str, *, step_no: int, decision: dict[str, Any], tool_name: str | None = None,
                    arguments: dict[str, Any] | None = None, result: Any = None, status: str = "decided",
                    error_message: str | None = None,
                    execution_id: str | None = None, worker_id: str | None = None) -> None:
        step_id = f"step-{task_id}-{step_no}"
        with self.db.transaction(immediate=True):
            active = self._fence(task_id, execution_id=execution_id, worker_id=worker_id,
                                 require_running_execution=True)
            self.db.execute("INSERT OR REPLACE INTO agent_steps(id,task_id,step_no,decision_json,tool_name,tool_arguments_json,tool_result_json,status,error_message,created_at,finished_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                            (step_id, task_id, step_no, json_dumps(decision), tool_name,
                             json_dumps(arguments or {}), json_dumps(result) if result is not None else None,
                             status, error_message, utc_now(), utc_now() if status != "decided" else None))
            from ..recovery import recovery_lease_until
            now = utc_now()
            task = self.db.fetchone("SELECT status FROM agent_tasks WHERE id=?", (task_id,))
            if task and task["status"] == "running":
                lease = recovery_lease_until()
                self.db.execute("UPDATE agent_tasks SET updated_at=?,heartbeat_at=?,lease_until=? WHERE id=? AND status='running' AND execution_id=?",
                                (now, now, lease, task_id, active))
                self.db.execute("UPDATE agent_executions SET heartbeat_at=?,lease_until=? WHERE task_id=? AND execution_id=? AND status='running'",
                                (now, lease, task_id, active))
            else:
                self.db.execute("UPDATE agent_tasks SET updated_at=? WHERE id=? AND execution_id=?", (now, task_id, active))

    def record_tool_call(self, task_id: str, *, step_id: str | None, tool_name: str, arguments: dict[str, Any],
                         result: Any, status: str, duration_ms: int, error_code: str | None = None, error_message: str | None = None,
                         outcome_status: str = "OK", terminated: bool = False,
                         execution_id: str | None = None, worker_id: str | None = None) -> str:
        call_id = f"call-{__import__('uuid').uuid4().hex[:12]}"
        with self.db.transaction(immediate=True):
            active = self._fence(task_id, execution_id=execution_id, worker_id=worker_id,
                                 require_running_execution=True)
            self.db.execute(
                "INSERT INTO agent_tool_calls(id,task_id,step_id,tool_name,arguments_json,result_json,status,duration_ms,"
                "error_code,error_message,execution_id,outcome_status,terminated,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (call_id, task_id, step_id, tool_name, json_dumps(arguments), json_dumps(result) if result is not None else None,
                 status, duration_ms, error_code, error_message, active,
                 outcome_status, 1 if terminated else 0, utc_now()),
            )
        return call_id

    def update_task(self, task_id: str, *, status: str, result: dict[str, Any] | None = None,
                    error_code: str | None = None, error_message: str | None = None,
                    execution_id: str | None = None, worker_id: str | None = None) -> None:
        from ..recovery import recovery_lease_until
        terminal = status in {"finished", "cancelled", "failed", "budget_stopped", "awaiting_clarification", "awaiting_approval"}
        lease = None if terminal else recovery_lease_until()
        with self.db.transaction(immediate=True):
            active = self._fence(task_id, execution_id=execution_id, worker_id=worker_id)
            now = utc_now()
            cur = self.db.execute(
                "UPDATE agent_tasks SET status=?,result_json=?,error_code=?,error_message=?,lease_until=?,heartbeat_at=?,updated_at=? "
                "WHERE id=? AND execution_id=?",
                (status, json_dumps(result) if result is not None else None, error_code, error_message, lease, now, now, task_id, active),
            )
            if cur.rowcount != 1:
                raise LeaseLostError("Task state was rotated before write; stale worker cannot overwrite")
            if status in {"finished", "cancelled", "failed", "budget_stopped"}:
                self.db.execute("UPDATE agent_executions SET status='finished',finished_at=? WHERE task_id=? AND execution_id=? AND status='running'",
                                (now, task_id, active))
        self.db.audit("Agent Task Updated", None, "agent_task", task_id, {"status": status, "error_code": error_code, "execution_id": active})

    def get_steps(self, task_id: str) -> list[dict[str, Any]]:
        return [dict(row) for row in self.db.fetchall("SELECT * FROM agent_steps WHERE task_id=? ORDER BY step_no", (task_id,))]

    def get_tool_calls(self, task_id: str) -> list[dict[str, Any]]:
        return [dict(row) for row in self.db.fetchall("SELECT * FROM agent_tool_calls WHERE task_id=? ORDER BY created_at,id", (task_id,))]

    def get_budget(self, task_id: str) -> dict[str, Any] | None:
        row = self.db.fetchone("SELECT * FROM agent_budgets WHERE task_id=?", (task_id,))
        return dict(row) if row else None

    def update_budget(self, task_id: str, budget: BudgetManager, *,
                      execution_id: str | None = None, worker_id: str | None = None) -> None:
        with self.db.transaction(immediate=True):
            self._fence(task_id, execution_id=execution_id, worker_id=worker_id)
            self.db.execute("UPDATE agent_budgets SET used_steps=?,used_tool_calls=?,used_model_calls=?,input_tokens=?,output_tokens=?,estimated_cost=?,deadline_at=? WHERE task_id=?",
                            (budget.used_steps, budget.used_tool_calls, budget.used_model_calls, budget.input_tokens, budget.output_tokens, budget.estimated_cost, budget.deadline.isoformat(), task_id))

    def restore_budget(self, task_id: str, *, budget_config: BudgetConfig | None = None) -> BudgetManager:
        row = self.get_budget(task_id)
        if not row:
            raise ValueError(f"No budget record for task {task_id}")
        cfg = budget_config or BudgetConfig(
            max_steps=row["max_steps"], max_tool_calls=row["max_tool_calls"],
            max_model_calls=row["max_model_calls"], timeout_seconds=row["timeout_seconds"],
            token_budget=max(row["input_tokens"] + 1, int(row["token_budget"] or 40000)),
            cost_budget=max(row["estimated_cost"] + 0.01, float(row["cost_budget"] or 1.0)),
        )
        cfg.validate()
        if cfg.max_steps < row["used_steps"] or cfg.max_tool_calls < row["used_tool_calls"] or cfg.max_model_calls < row["used_model_calls"]:
            raise ValueError("Extended budget cannot be lower than already consumed usage")
        manager = BudgetManager(cfg, started_at=row["started_at"])
        manager.used_steps = row["used_steps"]
        manager.used_tool_calls = row["used_tool_calls"]
        manager.used_model_calls = row["used_model_calls"]
        manager.input_tokens = row["input_tokens"]
        manager.output_tokens = row["output_tokens"]
        manager.estimated_cost = row["estimated_cost"]
        if budget_config is not None:
            with self.db.transaction(immediate=True):
                self.db.execute(
                    "UPDATE agent_budgets SET max_steps=?,max_tool_calls=?,max_model_calls=?,timeout_seconds=?,token_budget=?,cost_budget=? WHERE task_id=?",
                    (cfg.max_steps, cfg.max_tool_calls, cfg.max_model_calls, cfg.timeout_seconds, cfg.token_budget, cfg.cost_budget, task_id),
                )
            self.db.audit("Agent Budget Extended", None, "agent_task", task_id, {"max_steps": cfg.max_steps, "max_tool_calls": cfg.max_tool_calls})
        return manager

    def get_approvals(self, task_id: str) -> list[dict[str, Any]]:
        return [dict(row) for row in self.db.fetchall("SELECT * FROM agent_approvals WHERE task_id=? ORDER BY created_at", (task_id,))]
