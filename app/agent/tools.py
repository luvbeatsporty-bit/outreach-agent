"""Stage 2D ToolRegistry, typed tool specs, permission tiers and schema validation."""
from __future__ import annotations

import copy
import json
import os
import signal
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable

from ..errors import PermissionDeniedError, ToolExecutionError, ValidationError


class ToolPermission(str, Enum):
    READ_ONLY = "READ_ONLY"
    LOCAL_WRITE = "LOCAL_WRITE"
    EXTERNAL_SIDE_EFFECT = "EXTERNAL_SIDE_EFFECT"
    SENSITIVE_OPERATION = "SENSITIVE_OPERATION"


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    permission: ToolPermission
    parameters: dict[str, Any]
    handler: Callable[..., Any]
    timeout_seconds: float = 15.0
    cost_units: float = 0.0
    version: str = "1.0"
    side_effect_level: str = ""
    requires_approval: bool = False
    execution_mode: str = "thread"  # "thread" (in-process, not hard-killable) | "subprocess" (killable)
    command: list[str] | None = None  # required when execution_mode == "subprocess"
    # Stage 3.9 P2-03: in-process threads cannot be force-terminated; tools with
    # external/sensitive side effects must explicitly declare this capability.
    allow_uninterruptible_thread: bool = False

    def __post_init__(self) -> None:
        if not self.side_effect_level:
            object.__setattr__(self, "side_effect_level", self.permission.value)
        if self.execution_mode not in {"thread", "subprocess"}:
            raise ValidationError(f"Invalid execution_mode: {self.execution_mode}")
        if self.execution_mode == "subprocess" and not self.command:
            raise ValidationError(f"Subprocess tool {self.name} requires a command")
        if (self.execution_mode == "subprocess" and self.command is not None
                and (not isinstance(self.command, list) or not self.command
                     or not all(isinstance(x, str) and x for x in self.command))):
            raise ValidationError(f"Subprocess tool {self.name} requires a non-empty command list")


@dataclass
class ToolResult:
    ok: bool
    tool_name: str
    output: Any = None
    error_code: str | None = None
    error_message: str | None = None
    duration_ms: int = 0
    permission: str = ""
    outcome_status: str = "OK"  # OK | FAILED | UNKNOWN | TERMINATED | CANCELLED
    terminated: bool = False
    cleanup_error: str | None = None  # Stage 3.7-B evidence when process-group cleanup could not be confirmed
    pid: int | None = None
    trace_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])

    def to_observation(self) -> dict[str, Any]:
        return {
            "ok": self.ok, "tool_name": self.tool_name, "output": self.output,
            "error_code": self.error_code, "error": self.error_message, "duration_ms": self.duration_ms,
            "outcome_status": self.outcome_status, "terminated": self.terminated,
            "cleanup_error": self.cleanup_error, "pid": self.pid,
        }


def validate_arguments(schema: dict[str, Any], arguments: dict[str, Any], *, path: str = "$") -> dict[str, Any]:
    """Minimal, deterministic JSON Schema subset validator for tool arguments."""
    if not isinstance(arguments, dict):
        raise ValidationError(f"{path} arguments must be an object", details={"path": path})
    if schema.get("additionalProperties") is False:
        unknown = sorted(set(arguments) - set(schema.get("properties", {})))
        if unknown:
            raise ValidationError(f"{path} unknown argument(s): {', '.join(unknown)}", details={"path": path, "unknown": unknown})
    for required in schema.get("required", []):
        if required not in arguments:
            raise ValidationError(f"{path}.{required} is required", details={"path": f"{path}.{required}"})
    props = schema.get("properties", {})
    for key, value in arguments.items():
        child = props.get(key)
        if child is None:
            continue
        _validate_value(child, value, f"{path}.{key}")
    return arguments


def _validate_value(schema: dict[str, Any], value: Any, path: str) -> None:
    expected = schema.get("type")
    if expected == "object":
        if not isinstance(value, dict):
            raise ValidationError(f"{path} must be an object", details={"path": path})
        validate_arguments(schema, value, path=path)
        return
    if expected == "array":
        if not isinstance(value, list):
            raise ValidationError(f"{path} must be an array", details={"path": path})
        if "minItems" in schema and len(value) < schema["minItems"]:
            raise ValidationError(f"{path} requires at least {schema['minItems']} item(s)", details={"path": path})
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            raise ValidationError(f"{path} allows at most {schema['maxItems']} item(s)", details={"path": path})
        if "items" in schema:
            for idx, item in enumerate(value):
                _validate_value(schema["items"], item, f"{path}[{idx}]")
        return
    checks = {
        "string": lambda x: isinstance(x, str),
        "integer": lambda x: isinstance(x, int) and not isinstance(x, bool),
        "number": lambda x: isinstance(x, (int, float)) and not isinstance(x, bool),
        "boolean": lambda x: isinstance(x, bool),
        "null": lambda x: x is None,
    }
    if expected in checks and not checks[expected](value):
        raise ValidationError(f"{path} must be {expected}", details={"path": path})
    if "enum" in schema and value not in schema["enum"]:
        raise ValidationError(f"{path} must be one of {schema['enum']}", details={"path": path})
    if expected in {"number", "integer"}:
        if "minimum" in schema and value < schema["minimum"]:
            raise ValidationError(f"{path} must be >= {schema['minimum']}", details={"path": path})
        if "maximum" in schema and value > schema["maximum"]:
            raise ValidationError(f"{path} must be <= {schema['maximum']}", details={"path": path})


class ToolRegistry:
    def __init__(self, policy: Any = None) -> None:
        self._tools: dict[str, ToolSpec] = {}
        self.policy = policy

    def bind_policy(self, policy: Any) -> None:
        """Bind the authoritative policy so no invocation path can bypass it."""
        if policy is None:
            raise ValidationError("Tool policy cannot be None")
        self.policy = policy

    def _effective_policy(self) -> Any:
        if self.policy is None:
            from .policy import PolicyGuard
            self.policy = PolicyGuard(db=None, allow_external=False)
        return self.policy

    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._tools:
            raise ValidationError(f"Duplicate tool name: {spec.name}")
        if not isinstance(spec.parameters, dict) or spec.parameters.get("type") != "object":
            raise ValidationError(f"Tool {spec.name} parameters must be an object schema", details={"tool": spec.name})
        for key, child in spec.parameters.get("properties", {}).items():
            if not isinstance(child, dict) or "type" not in child:
                raise ValidationError(f"Tool {spec.name} parameter '{key}' must declare a type", details={"tool": spec.name, "path": key})
        self._tools[spec.name] = spec

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return sorted(self._tools)

    def describe_for_planner(self) -> list[dict[str, Any]]:
        return [
            {
                "name": spec.name, "description": spec.description, "permission": spec.permission.value,
                "side_effect_level": spec.side_effect_level, "requires_approval": spec.requires_approval,
                "parameters": spec.parameters, "version": spec.version,
            }
            for spec in self._tools.values()
        ]

    def invoke(self, name: str, arguments: dict[str, Any], *, authorization: Any = None,
               verifier: Any = None, timeout_seconds: float | None = None,
               task_id: str | None = None, execution_id: str | None = None,
               abort_check: Any = None) -> ToolResult:
        """Stage 3.9 P3-01: unified policy check on an immutable argument snapshot.

        The bound PolicyGuard is the sole authority; a caller-supplied verifier is
        accepted only when it is the exact bound policy object, never an override.
        """
        spec = self._tools.get(name)
        if not spec:
            raise ToolExecutionError(f"Unknown tool: {name}", details={"tool": name})
        started = time.monotonic()
        elapsed = lambda: int((time.monotonic() - started) * 1000)
        try:
            snapshot = copy.deepcopy(arguments)
            # Stage 3.9 P3-01: policy check and handler execution each receive
            # their own immutable snapshot derived from the original arguments.
            policy_snapshot = copy.deepcopy(snapshot)
            if abort_check and abort_check():
                return ToolResult(ok=False, tool_name=name, error_code="HEARTBEAT_LOST",
                                  error_message="Execution lease/heartbeat lost before handler started",
                                  duration_ms=elapsed(), permission=spec.permission.value, outcome_status="UNKNOWN")
            policy = self._effective_policy()
            if verifier is not None and verifier is not self.policy:
                raise PermissionDeniedError("Custom verifier override is forbidden; bound policy is authoritative",
                                            details={"code": "VERIFIER_OVERRIDE_FORBIDDEN"})
            validate_arguments(spec.parameters, policy_snapshot, path=f"{name}.arguments")
            if (spec.execution_mode == "thread" and not spec.allow_uninterruptible_thread
                    and spec.timeout_seconds > 15.0
                    and spec.permission in {ToolPermission.EXTERNAL_SIDE_EFFECT, ToolPermission.SENSITIVE_OPERATION}):
                raise PermissionDeniedError(
                    f"Long-running thread-mode tool {name} has uninterruptible external side effects; "
                    "use execution_mode='subprocess' or explicitly declare allow_uninterruptible_thread",
                    details={"code": "UNINTERRUPTIBLE_THREAD_SIDE_EFFECT"})
            policy.check_tool_access(spec, policy_snapshot, task_id=task_id, execution_id=execution_id)
            protected = spec.permission in {ToolPermission.EXTERNAL_SIDE_EFFECT, ToolPermission.SENSITIVE_OPERATION} or spec.requires_approval
            if protected and authorization is None:
                return ToolResult(ok=False, tool_name=name, error_code="PERMISSION_DENIED",
                                  error_message="Policy authorization required to invoke protected tool",
                                  duration_ms=elapsed(), permission=spec.permission.value)
            if not protected and verifier is None and authorization is not None:
                return ToolResult(ok=False, tool_name=name, error_code="AUTHORIZATION_REQUIRED",
                                  error_message="Authorization verifier is required",
                                  duration_ms=elapsed(), permission=spec.permission.value)
            if authorization is not None:
                policy.verify_authorization(authorization, tool_name=name, arguments=policy_snapshot)
            if abort_check and abort_check():
                return ToolResult(ok=False, tool_name=name, error_code="HEARTBEAT_LOST",
                                  error_message="Execution lease/heartbeat lost before handler started",
                                  duration_ms=elapsed(), permission=spec.permission.value, outcome_status="UNKNOWN")
            if spec.execution_mode == "subprocess":
                return self._invoke_subprocess(spec, snapshot, timeout=timeout_seconds or spec.timeout_seconds, started=started)
            output = spec.handler(**snapshot)
            if abort_check and abort_check():
                return ToolResult(ok=False, tool_name=name, error_code="HEARTBEAT_LOST",
                                  error_message="Execution lease/heartbeat lost before handler result was accepted; side effects unconfirmed",
                                  duration_ms=elapsed(), permission=spec.permission.value, outcome_status="UNKNOWN")
            return ToolResult(ok=True, tool_name=name, output=output, duration_ms=elapsed(),
                              permission=spec.permission.value, outcome_status="OK")
        except Exception as exc:
            from ..errors import to_error
            err = to_error(exc)
            return ToolResult(ok=False, tool_name=name, error_code=err.code, error_message=str(err),
                              duration_ms=elapsed(), permission=spec.permission.value,
                              outcome_status="UNKNOWN" if err.code == "LEASE_LOST" else "FAILED")

    @staticmethod
    def _process_table() -> dict[int, tuple[int, str]] | None:
        """Stage 3.9 P2-01: read OS process table as {pid: (ppid, stat)}.

        Uses libproc on macOS (works without spawning helper processes), /proc on
        Linux, and ps as a fallback. Returns None if unavailable (fail closed).
        """
        import sys as _sys
        if _sys.platform == "darwin":
            try:
                import ctypes
                import ctypes.util
                import struct
                lib = ctypes.CDLL(ctypes.util.find_library("proc"))
                buf = ctypes.create_string_buffer(1 << 17)
                n = lib.proc_listpids(1, 0, buf, len(buf))  # PROC_ALL_PIDS
                if n < 0:
                    return None
                info = ctypes.create_string_buffer(136)
                table: dict[int, tuple[int, str]] = {}
                status_char = {1: "I", 2: "R", 3: "S", 4: "Z", 5: "T"}
                for off in range(0, n, 4):
                    pid = struct.unpack_from("<I", buf, off)[0]
                    if not pid:
                        continue
                    if lib.proc_pidinfo(pid, 3, 0, info, len(info)) >= 16:  # PROC_PIDTBSDINFO
                        status = struct.unpack_from("<I", info, 4)[0]
                        ppid = struct.unpack_from("<I", info, 16)[0]
                        table[pid] = (ppid, status_char.get(status, "?"))
                    else:
                        table[pid] = (0, "?")
                return table
            except (OSError, ValueError, AttributeError):
                return None
        if _sys.platform.startswith("linux"):
            try:
                from pathlib import Path as _Path
                table = {}
                for entry in _Path("/proc").iterdir():
                    if not entry.name.isdigit():
                        continue
                    parts = (entry / "stat").read_text().rsplit(")", 1)[-1].split()
                    if len(parts) >= 3:
                        table[int(entry.name)] = (int(parts[1]), parts[0])
                return table
            except (OSError, ValueError):
                return None
        try:
            out = subprocess.run(["ps", "-eo", "pid=,ppid=,stat="], capture_output=True,
                                 text=True, timeout=3, check=False)
            if out.returncode != 0:
                return None
            table = {}
            for line in out.stdout.splitlines():
                parts = line.split()
                if len(parts) >= 3:
                    table[int(parts[0])] = (int(parts[1]), parts[2])
            return table
        except (OSError, ValueError, subprocess.SubprocessError):
            return None

    @classmethod
    def _snapshot_pids(cls) -> set[int] | None:
        """Stage 3.9 P2-01: read the OS process table; None means unavailable (fail closed)."""
        table = cls._process_table()
        return set(table) if table is not None else None

    @classmethod
    def _descendant_pids(cls, root_pid: int) -> list[int]:
        """Inspect ppid/pgid membership; setsid-escaped descendants are caught by PID snapshot."""
        table = cls._process_table()
        if table is None:
            return [-1]
        alive: list[int] = []
        for pid, (ppid, stat) in table.items():
            if "Z" in stat or pid == root_pid:
                continue
            same_group = False
            if ppid == root_pid:
                same_group = True
            else:
                try:
                    same_group = os.getpgid(pid) == root_pid
                except (ProcessLookupError, PermissionError, OSError):
                    pass
            if same_group:
                alive.append(pid)
        return alive

    @classmethod
    def _cleanup_process_group(cls, proc: subprocess.Popen, *, timeout: float = 5.0,
                               baseline_pids: set[int] | None = None) -> tuple[bool, str | None]:
        """Kill the process group and verify via the OS process table.

        Stage 3.9 P2-01: killpg alone cannot terminate a descendant that called
        setsid() and closed inherited stdio. We therefore compare the live PID
        set against a pre-spawn baseline and inspect ppid/pgid membership; any
        surviving new process makes termination UNCONFIRMED (caller -> UNKNOWN).
        """
        errors: list[str] = []
        group_confirmed = True
        pre_descendants = set(cls._descendant_pids(proc.pid))
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass  # process group already gone; reap below to confirm
        except (PermissionError, OSError) as exc:
            group_confirmed = False
            errors.append(f"killpg: {type(exc).__name__}: {exc}")
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            except (PermissionError, OSError) as exc2:
                errors.append(f"proc.kill: {type(exc2).__name__}: {exc2}")
        try:
            proc.communicate(timeout=timeout)
        except (subprocess.TimeoutExpired, OSError) as exc:
            group_confirmed = False
            errors.append(f"reap: {type(exc).__name__}: {exc}")
        reaped = proc.poll() is not None
        if not reaped:
            group_confirmed = False
            errors.append(f"process still alive: pid={proc.pid}")
        for stream in (proc.stdout, proc.stderr):
            try:
                if stream is not None and not stream.closed:
                    stream.close()
            except OSError:
                pass
        descendants = cls._descendant_pids(proc.pid)
        if descendants:
            group_confirmed = False
            errors.append(f"live_process_group_members={descendants[:10]}")
        table = cls._process_table()
        if table is None or baseline_pids is None:
            group_confirmed = False
            errors.append("process_table_snapshot_unavailable")
        else:
            after = set(table)
            # Surviving descendants identified BEFORE killpg (including setsid-escaped
            # grandchildren that are reparented to PID 1 after the parent dies).
            escaped = sorted(pid for pid in pre_descendants if pid in after and pid != proc.pid)
            if escaped:
                group_confirmed = False
                errors.append(f"surviving_descendants={escaped[:10]} (possible detached descendants)")
            # New processes spawned directly by our tool worker or child.
            direct_new = sorted(pid for pid in (after - baseline_pids - {proc.pid})
                                if pid in pre_descendants or table[pid][0] in {proc.pid, os.getpid()})
            if direct_new:
                group_confirmed = False
                errors.append(f"unconfirmed_new_process_pids={direct_new[:10]}")
        return (group_confirmed and reaped), ("; ".join(errors) if errors else None)

    @classmethod
    def _invoke_subprocess(cls, spec: ToolSpec, arguments: dict[str, Any], *, timeout: float, started: float) -> ToolResult:
        """Run a killable isolated subprocess with hard wall-clock termination.

        Stage 3.9 P2-01: termination is reported as TERMINATED only when the OS
        process table confirms no surviving process-group member, descendant or
        new detached process. Anything else is OUTCOME_UNKNOWN with diagnostics.
        """
        elapsed = lambda: int((time.monotonic() - started) * 1000)
        cmd = list(spec.command or [])
        env = dict(os.environ, OUTREACH_TOOL_ARGUMENTS=json.dumps(arguments, sort_keys=True, default=str))
        baseline = cls._snapshot_pids()
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                env=env, start_new_session=True)  # noqa: S603
        pid = proc.pid
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            confirmed, cleanup_error = cls._cleanup_process_group(proc, baseline_pids=baseline)
            if confirmed:
                return ToolResult(
                    ok=False, tool_name=spec.name, error_code="TOOL_TIMEOUT_TERMINATED",
                    error_message=f"Tool {spec.name} exceeded {timeout}s timeout; process tree confirmed terminated (pid={pid})",
                    duration_ms=elapsed(), permission=spec.permission.value, pid=pid,
                    outcome_status="TERMINATED", terminated=True,
                )
            return ToolResult(
                ok=False, tool_name=spec.name, error_code="OUTCOME_UNKNOWN",
                error_message=(f"Tool {spec.name} exceeded {timeout}s timeout; full process-tree termination "
                               f"could NOT be confirmed (pid={pid}); side effects possible, no automatic retry. "
                               f"Original: {type(exc).__name__}. Cleanup: {cleanup_error or 'unconfirmed'}"),
                duration_ms=elapsed(), permission=spec.permission.value, pid=pid,
                cleanup_error=cleanup_error, outcome_status="UNKNOWN", terminated=False,
            )
        except (OSError, ValueError) as exc:
            # communicate() itself failed before we know whether the child exited.
            confirmed, cleanup_error = cls._cleanup_process_group(proc, baseline_pids=baseline)
            return ToolResult(
                ok=False, tool_name=spec.name,
                error_code="TOOL_TIMEOUT_TERMINATED" if confirmed else "OUTCOME_UNKNOWN",
                error_message=(f"Tool {spec.name} communicate failed: {type(exc).__name__}: {exc}; "
                               f"process tree {'confirmed terminated' if confirmed else 'may still be running (pid=%s)' % pid}. "
                               f"Cleanup: {cleanup_error or 'none'}"),
                duration_ms=elapsed(), permission=spec.permission.value, pid=pid,
                cleanup_error=cleanup_error, outcome_status="TERMINATED" if confirmed else "UNKNOWN",
                terminated=confirmed,
            )
        if proc.returncode != 0:
            return ToolResult(ok=False, tool_name=spec.name, error_code="TOOL_SUBPROCESS_FAILED",
                              error_message=(stderr or stdout or f"exit={proc.returncode}").strip()[:500],
                              duration_ms=elapsed(), permission=spec.permission.value, pid=pid,
                              outcome_status="FAILED")
        table = cls._process_table()
        if table is None or baseline is None:
            stray = [-1]
        else:
            stray = sorted(p for p in (set(table) - baseline - {pid})
                           if table[p][0] in {pid, os.getpid()})
        if stray:
            return ToolResult(
                ok=False, tool_name=spec.name, error_code="OUTCOME_UNKNOWN",
                error_message=(f"Tool {spec.name} exited but left unconfirmed new process(es) {stray[:10]}; "
                               "descendant side effects possible, no automatic retry"),
                duration_ms=elapsed(), permission=spec.permission.value, pid=pid,
                cleanup_error=f"unconfirmed_new_process_pids={stray[:10]}", outcome_status="UNKNOWN",
            )
        raw = (stdout or "").strip()
        try:
            output = json.loads(raw) if raw else {"ok": True}
        except json.JSONDecodeError:
            output = {"stdout": raw[:2000]}
        return ToolResult(ok=True, tool_name=spec.name, output=output, duration_ms=elapsed(),
                          permission=spec.permission.value, pid=pid, outcome_status="OK")
