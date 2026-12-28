"""Run privileged multiseat operations, escalating when needed.

The GUI and the CLI never touch the system directly: they hand a layout to the
agent, either in-process (when already root) or through ``pkexec``/``sudo``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import socket
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .selfexe import command
from .protocol import decode_result, encode_result


class EscalationError(RuntimeError):
    """Raised when no escalation method could run the agent."""


@dataclass
class AgentResult:
    ok: bool = False
    log: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    state: dict[str, Any] | None = None
    used: str = "none"
    command: list[str] = field(default_factory=list)
    stderr: str = ""

    @classmethod
    def from_payload(cls, payload: dict[str, Any], *, used: str, command: list[str], stderr: str = "") -> "AgentResult":
        return cls(
            ok=bool(payload.get("ok")),
            log=[str(line) for line in payload.get("log") or []],
            errors=[str(line) for line in payload.get("errors") or []],
            state=payload.get("state") if isinstance(payload.get("state"), dict) else None,
            used=used,
            command=command,
            stderr=stderr,
        )


def package_root() -> Path:
    """Repo/install root that must be on PYTHONPATH for the agent."""
    return Path(__file__).resolve().parent.parent


def agent_commands(verb: str) -> list[list[str]]:
    """Candidate argv prefixes for running the agent with root privileges."""
    module = command("multiseat.agent", verb, "--stdin")
    candidates: list[list[str]] = []
    # env(1) keeps PYTHONPATH intact across polkit's environment scrubbing.
    env_prefix = ["/usr/bin/env", f"PYTHONPATH={package_root()}"]
    if shutil.which("pkexec"):
        candidates.append(["pkexec", *env_prefix, *module])
    if shutil.which("sudo"):
        candidates.append(["sudo", "--", *env_prefix, *module])
    return candidates


def manual_command(verb: str) -> str:
    return f"sudo env PYTHONPATH={package_root()} {' '.join(command('multiseat.agent', verb, '--stdin'))}"


def _connect(path, timeout):
    conn = socket.socket(socket.AF_UNIX)
    try:
        conn.settimeout(timeout)
        conn.connect(str(path))
        return conn
    except OSError:
        conn.close()
        raise


def _authorize(argv):
    result = subprocess.run(["/usr/bin/pkexec", *argv], text=True, capture_output=True,
                            timeout=90, check=False)
    if result.returncode:
        raise EscalationError(result.stderr.strip() or "Administrator authorization was cancelled.")


def _daemon_connection(timeout):
    from .daemon import SOCKET, allowed

    started = granted = False
    for attempt in range(32):
        try:
            return _connect(SOCKET, timeout)
        except (FileNotFoundError, ConnectionRefusedError):
            if not started:
                _authorize(["/usr/bin/systemctl", "start", "multiseatd.service"])
                started = True
            time.sleep(0.1)
        except PermissionError:
            uid = os.getuid()
            try:
                member = allowed(uid)
            except KeyError:
                member = False
            if not member:
                raise EscalationError("This account is not authorized. Run the Multiseat installer from your own account.")
            if granted or not SOCKET.is_socket() or SOCKET.stat().st_uid != 0:
                raise EscalationError("Access denied to the Multiseat socket. Check journalctl -b -u multiseatd.")
            # Older daemons may lack startup ACLs. Only grant the calling member
            # access to this root-owned socket. The daemon also checks SO_PEERCRED.
            _authorize(["/usr/bin/setfacl", "-m", f"u:{uid}:rw", str(SOCKET)])
            granted = True
    raise EscalationError("multiseatd did not become ready. Check journalctl -b -u multiseatd.")


def daemon_request(verb, payload, timeout):
    # Retry only connection setup. A lost reply must never replay an apply.
    try:
        with _daemon_connection(timeout) as conn:
            conn.sendall(json.dumps({"verb": verb, "payload": payload}).encode() + b"\n")
            with conn.makefile() as reader:
                reply = json.loads(reader.readline())
        return AgentResult.from_payload(reply, used="daemon", command=[])
    except (OSError, ValueError, subprocess.SubprocessError, EscalationError) as error:
        return AgentResult(errors=[f"Multiseat service: {error}"], used="daemon")


def run_agent(
    verb: str,
    payload: dict[str, Any] | None = None,
    *,
    dry_run: bool = False,
    timeout: int = 300,
) -> AgentResult:
    """Run one agent verb, escalating if this process is not root."""
    data = json.dumps(payload or {})
    from .daemon import SOCKET, VERBS

    guarded = (payload or {}).get("require_rollback") or verb in {"confirm", "revert", "takeover"}
    if verb in VERBS and not dry_run and (guarded or SOCKET.exists()):
        return daemon_request(verb, payload or {}, timeout)

    if os.geteuid() == 0:
        from . import agent as agent_module

        result = agent_module.execute(verb, payload or {}, dry_run=dry_run)
        return AgentResult.from_payload(result, used="root", command=[])

    stdin_payload = data
    last_error = ""
    attempts: list[tuple[str, list[str]]] = [
        ("pkexec" if candidate[0].endswith("pkexec") else "sudo", candidate)
        for candidate in agent_commands(verb)
    ]
    for used, argv in attempts:
        try:
            completed = subprocess.run(
                argv,
                input=stdin_payload,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as error:
            last_error = str(error)
            continue
        parsed = decode_result(completed.stdout or "")
        if parsed is not None:
            return AgentResult.from_payload(
                parsed, used=used, command=argv, stderr=(completed.stderr or "").strip()
            )
        # 126/127 = dismissed/not authorized or command missing: try the next one.
        last_error = (completed.stderr or "").strip() or f"exit code {completed.returncode}"
        if completed.returncode in (126, 127):
            continue
        break

    raise EscalationError(
        f"Could not run the privileged helper ({last_error or 'no escalation tool available'}).\n"
        f"You can run it manually:\n    {manual_command(verb)} < layout.json"
    )


__all__ = [
    "AgentResult",
    "EscalationError",
    "agent_commands",
    "encode_result",
    "manual_command",
    "package_root",
    "run_agent",
]
