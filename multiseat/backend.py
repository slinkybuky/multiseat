"""Execute a :class:`~multiseat.planner.Plan` on the local system.

All privileged work happens here. The executor is idempotent: files are only
rewritten when their content changes, units are only restarted when their seat
signature changed, and device attachment is a live logind operation.
"""

from __future__ import annotations

import json
import os
import pwd
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from .host import Host
from .model import cached_state_path, system_state_path
from .planner import Action, Plan, state_from_plan

@dataclass
class Result:
    ok: bool = True
    log: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    state: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "log": self.log, "errors": self.errors, "state": self.state}

    def add(self, message: str) -> None:
        self.log.append(message)

    def fail(self, message: str) -> None:
        self.ok = False
        self.errors.append(message)
        self.log.append(f"ERROR: {message}")


def _shell_quote(parts: Sequence[str]) -> str:
    import shlex

    return shlex.join(parts)


def _sudo_prefix(host: Host) -> str:
    if host.is_root:
        return ""
    return f"{host.escalation or 'sudo'} "


def _systemd_run(data: dict[str, Any]) -> list[str]:
    argv = ["systemd-run", f"--unit={data['unit']}", "--collect", "--quiet"]
    user = str(data.get("user") or "root")
    if user != "root":
        argv.append(f"--uid={user}")
        if not data.get("seat_app"):
            argv.append("--property=PAMName=login")
            if data.get("env", {}).get("XDG_SEAT") == "seat0":
                # logind requires a VT for a graphical session on the main
                # seat. Read it at launch, after the display manager stopped.
                tty = Path("/sys/class/tty/tty0/active").read_text().strip()
                number = tty.removeprefix("tty")
                if not tty.startswith("tty") or not number.isdigit() or not 1 <= int(number) <= 63:
                    raise RuntimeError("Cannot identify the active virtual terminal for seat0")
                argv.extend([f"--property=TTYPath=/dev/{tty}", f"--setenv=XDG_VTNR={number}"])
    if data.get("shared_display") or data.get("native_display"):
        # Do not report success until the host compositor presents a frame.
        argv.extend(["--property=Type=notify", "--property=TimeoutStartSec=12s",
                     "--property=TimeoutStopSec=2s", "--property=NoNewPrivileges=yes"])
    if data.get("lease_sockets"):
        # systemd owns the directory lifetime. Separate cards must not remove
        # each other's sockets when one of the managers stops.
        runtime = Path(data["env"]["DLM_RUNTIME_PATH"])
        for base in ("/run", "/var/run"):
            if runtime.is_relative_to(base):
                argv.append(f"--property=RuntimeDirectory={runtime.relative_to(base)}")
                break
        argv.extend(["--property=Type=exec", "--property=UMask=0077"])
    restart = data.get("restart")
    if restart:
        argv.append(f"--property=Restart={restart}")
    argv.append("--property=RestartSec=1")
    def service_name(name: str) -> str:
        return name if name.endswith(".service") else f"{name}.service"

    for key, prop in (("after", "After"), ("part_of", "PartOf")):
        if data.get(key):
            dependency = service_name(data[key])
            if dependency != service_name(data["unit"]):
                argv.append(f"--property={prop}={dependency}")
    argv.append(f"--description=multiseat: {data['unit']}")
    for key, value in (data.get("env") or {}).items():
        argv.append(f"--setenv={key}={value}")
    if data.get("activate_session") or data.get("seat_app"):
        argv.extend(["--expand-environment=no", f"--property=SyslogIdentifier={data['unit']}"])
    argv.append("--")
    command = [str(part) for part in data.get("argv") or []]
    if command and os.path.isfile(f"/opt/multiseat/stack/bin/{command[0]}"):
        command[0] = f"/opt/multiseat/stack/bin/{command[0]}"  # the patched build
    if data.get("activate_session"):
        from .handoff import ACTIVATE
        argv.extend(["/bin/sh", "-c", ACTIVATE, "multiseat-session"])
    elif data.get("seat_app"):
        from .handoff import WAIT_FOR_DISPLAY
        argv.extend(["/bin/sh", "-c", WAIT_FOR_DISPLAY, "multiseat-app"])
    argv.extend(command)
    return argv


def action_commands(action: Action, host: Host) -> list[list[str]]:
    """Translate a typed action into the commands it runs (used by previews)."""
    data = action.data
    kind = action.kind
    if kind == "reload_udev":
        return [
            ["udevadm", "control", "--reload-rules"],
            ["udevadm", "trigger", "--subsystem-match=input", "--action=change"],
        ]
    if kind == "attach":
        return [["loginctl", "attach", str(data["seat"]), str(data["path"])]]
    if kind == "ensure_user":
        user, home = str(data["user"]), str(data.get("home") or "")
        return [
            ["useradd", "--no-create-home", "--shell", "/bin/bash", "--home-dir", home, user],
            ["install", "-d", "-m", "0700", home],
            ["chown", "-R", f"{user}:", home],
        ]
    if kind == "reset_home":
        home = str(data["home"])
        return [
            ["find", home, "-mindepth", "1", "-maxdepth", "1", "-exec", "rm", "-rf", "{}", "+"],
            ["chown", "-R", f"{data['user']}:", home],
        ]
    if kind == "grant_lease":
        # Connecting to a Unix socket requires write access. Replace any stale
        # ACL from the previous account when the manager is kept running.
        return [["setfacl", "--set", f"u::rw-,u:{data['user']}:rw-,g::---,o::---", data["path"]]]
    if kind == "start_unit":
        return [_systemd_run(data)]
    if kind == "stop_unit":
        unit = str(data["unit"])
        return [["systemctl", "stop", unit], ["systemctl", "reset-failed", unit]]
    if kind == "stop_units":
        chunks = [["systemctl", "stop", *data.get("units", [])]]
        chunks.append(["systemctl", "reset-failed", f"{data.get('prefix', 'multiseat')}-*"])
        return [chunk for chunk in chunks if len(chunk) > 2]
    if kind == "reset_failed":
        return [["systemctl", "reset-failed", f"{data.get('prefix', 'multiseat')}-*"]]
    return []


def render_commands(plan: Plan, host: Host) -> list[str]:
    """Render a plan as copy-pasteable shell, grouped per action."""
    lines: list[str] = []
    prefix = _sudo_prefix(host)
    for action in plan.actions:
        if action.kind == "write_file":
            data = action.data
            lines.append(f"# {action.summary}")
            lines.append(f"{prefix}mkdir -p {Path(str(data['path'])).parent}")
            mode = int(data.get("mode", 0o644))
            lines.append(f"{prefix}tee {data['path']} >/dev/null <<'MULTISEAT_EOF'")
            lines.append(str(data["content"]).rstrip("\n"))
            lines.append("MULTISEAT_EOF")
            lines.append(f"{prefix}chmod {mode:04o} {data['path']}")
            continue
        if action.kind == "wait_path":
            lines.append(f"# {action.summary} (up to {data_timeout(action)}s)")
            continue
        commands = action_commands(action, host)
        if not commands:
            lines.append(f"# {action.summary}")
            continue
        lines.append(f"# {action.summary}")
        for argv in commands:
            prefix = _sudo_prefix(host) if action.privileged else ""
            lines.append(f"{prefix}{_shell_quote(argv)}")
    return lines


def data_timeout(action: Action) -> int:
    try:
        return int(float(action.data.get("timeout", 15)))
    except (TypeError, ValueError):
        return 15


# ---------------------------------------------------------------- applied state
@dataclass
class AppliedState:
    mode: str | None = None
    seats: dict[str, dict[str, Any]] = field(default_factory=dict)
    units: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: Any) -> "AppliedState":
        if not isinstance(data, dict):
            return cls()
        return cls(
            mode=data.get("mode"),
            seats={str(key): dict(value) for key, value in (data.get("seats") or {}).items()
                   if isinstance(value, dict)},
            units=[str(unit) for unit in data.get("units") or []],
        )

    def to_dict(self) -> dict[str, Any]:
        return {"version": 1, "mode": self.mode, "seats": self.seats, "units": self.units}

    @classmethod
    def load(cls, path: Path | None = None) -> "AppliedState":
        path = path or system_state_path()
        try:
            return cls.from_dict(json.loads(path.read_text()))
        except (OSError, json.JSONDecodeError):
            return cls()

    @classmethod
    def load_cached(cls) -> "AppliedState":
        """Read the unprivileged cache written after the last GUI apply."""
        try:
            return cls.from_dict(json.loads(cached_state_path().read_text()))
        except (OSError, json.JSONDecodeError):
            return cls()

    def save(self, path: Path | None = None) -> None:
        path = path or system_state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n")
        temporary.replace(path)

    def save_cached(self) -> None:
        try:
            self.save(cached_state_path())
        except OSError:
            pass


# ------------------------------------------------------------------- executor
Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]


def compatible_command(argv: list[str]) -> list[str]:
    """Older systemd-run always expands dollars in the command arguments."""
    option = "--expand-environment=no"
    if not argv or argv[0] != "systemd-run" or option not in argv:
        return argv
    help_text = subprocess.check_output(["systemd-run", "--help"], text=True, timeout=5)
    if "--expand-environment" in help_text:
        return argv
    split = argv.index("--")
    return [arg for arg in argv[:split] if arg != option] + ["--"] + [
        arg.replace("$", "$$") for arg in argv[split + 1:]
    ]


def _default_runner(argv: list[str]) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(compatible_command(argv), capture_output=True, text=True, timeout=120, check=False)


class Executor:
    def __init__(
        self,
        host: Host,
        *,
        dry_run: bool = False,
        runner: Runner | None = None,
        state_path: Path | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.host = host
        self.dry_run = dry_run
        self.runner = runner or _default_runner
        self.state_path = state_path
        self.sleep = sleep
        self.result = Result()

    # ------------------------------------------------------------------ public
    def release_units(self, plan: Plan) -> None:
        """Release old GPU owners before changing device assignments."""
        stops = [action for action in plan.actions if action.kind in ("stop_unit", "stop_units")]
        for action in stops:
            self._run_action(action)
        plan.actions = [a for a in plan.actions if a.kind not in ("stop_unit", "stop_units")]

    def apply(self, plan: Plan, *, persist: bool = True) -> Result:
        if not plan.ok:
            for issue in plan.errors:
                self.result.fail(str(issue))
            return self.result
        if not self.dry_run and any(action.privileged for action in plan.actions) and os.geteuid() != 0:
            raise PermissionError("Applying a plan needs root; run it through the agent.")

        blocked_scopes: set[str] = set()
        for action in plan.actions:
            if action.scope in blocked_scopes:
                self.result.add(
                    f"skipped {action.summary}: prerequisite failed for {action.scope}"
                )
                continue
            try:
                succeeded = self._run_action(action)
                if action.kind == "wait_path" and not succeeded:
                    blocked_scopes.add(action.scope)
            except Exception as error:  # keep going, report everything
                self.result.fail(f"{action.summary}: {error}")
                if action.kind in ("wait_path", "ensure_user", "reset_home", "write_file"):
                    blocked_scopes.add(action.scope)
            # The daemon rolls back a failed apply. Don't spend a separate
            # timeout on each seat when a shared prerequisite has failed.
            if not self.result.ok and (action.data.get("lease_sockets") or action.data.get("shared_display")
                                       or action.data.get("native_display")
                                       or action.kind == "grant_lease"
                                       or (action.kind == "write_file" and action.scope == "host")):
                break
        if persist and self.result.ok and not self.dry_run:
            state = AppliedState.from_dict(state_from_plan(plan))
            self._save_state(state)
            self.result.state = state.to_dict()
        return self.result

    # ----------------------------------------------------------------- helpers
    def _save_state(self, state: AppliedState) -> None:
        try:
            state.save(self.state_path)
        except OSError as error:
            self.result.fail(f"Could not write state file: {error}")
        state.save_cached()

    def _run(self, argv: Iterable[str], *, tolerate: bool = False) -> bool:
        argv = [str(part) for part in argv]
        if self.dry_run:
            self.result.add(f"[dry-run] {_shell_quote(argv)}")
            return True
        try:
            completed = self.runner(argv)
        except (OSError, subprocess.SubprocessError) as error:
            if tolerate:
                self.result.add(f"skipped {_shell_quote(argv)}: {error}")
                return False
            self.result.fail(f"{_shell_quote(argv)}: {error}")
            return False
        code = getattr(completed, "returncode", 1)
        if code == 0:
            self.result.add(f"$ {_shell_quote(argv)}")
            return True
        message = (f"{_shell_quote(argv)} exited {code}: "
                   f"{(getattr(completed, 'stderr', '') or '').strip()[:400]}")
        if tolerate:
            self.result.add(f"skipped {message}")
            return False
        self.result.fail(message)
        return False

    def _write_file(self, path: str, content: str, mode: int = 0o644) -> None:
        target = Path(path)
        if self.dry_run:
            self.result.add(f"[dry-run] write {target} ({len(content)} bytes)")
            return
        if target.is_file():
            try:
                if target.read_text() == content:
                    return
            except OSError:
                pass
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(target.name + ".tmp")
        temporary.write_text(content)
        os.chmod(temporary, mode)
        temporary.replace(target)
        self.result.add(f"wrote {target}")

    def _user_exists(self, user: str) -> bool:
        if self.dry_run:
            return False
        try:
            pwd.getpwnam(user)
            return True
        except KeyError:
            return False

    # ---------------------------------------------------------------- actions
    def _run_action(self, action: Action) -> bool | None:
        kind = action.kind
        data = action.data
        if kind == "write_file":
            self._write_file(str(data["path"]), str(data["content"]), int(data.get("mode", 0o644)))
            return
        if kind == "reload_udev":
            for argv in action_commands(action, self.host):
                self._run(argv, tolerate=True)
            return
        if kind == "attach":
            if self._run(action_commands(action, self.host)[0], tolerate=True):
                return
            self.result.add(f"could not attach {data['path']} to {data['seat']} yet")
            return
        if kind == "ensure_user":
            self._ensure_user(action)
            return
        if kind == "reset_home":
            for argv in action_commands(action, self.host):
                if not self._run(argv):
                    raise RuntimeError("Could not prepare a clean guest home")
            return
        if kind == "grant_lease":
            if not self.dry_run and not Path(data["path"]).is_socket():
                raise RuntimeError(f"Missing DRM lease socket: {data['path']}")
            return self._run(action_commands(action, self.host)[0])
        if kind == "wait_path":
            return self._wait_path(Path(str(data["path"])), float(data.get("timeout", 15.0)))
        if kind == "start_unit":
            self._start_unit(action)
            return
        if kind == "stop_unit":
            for argv in action_commands(action, self.host):
                self._run(argv, tolerate=True)
            return
        if kind == "stop_units":
            for argv in action_commands(action, self.host):
                self._run(argv, tolerate=True)
            self._stop_stray_units(str(data.get("prefix", "multiseat")))
            return
        if kind == "reset_failed":
            for argv in action_commands(action, self.host):
                self._run(argv, tolerate=True)
            return
        self.result.add(f"skipped unknown action {kind} ({action.summary})")

    def _ensure_user(self, action: Action) -> None:
        user = str(action.data["user"])
        home = str(action.data.get("home") or "")
        if self._user_exists(user):
            if action.data.get("temporary"):
                account = pwd.getpwnam(user)
                if not account.pw_uid or account.pw_dir != home:
                    raise RuntimeError(f"Refusing to reuse non-guest account {user}")
                # A previous Plasma session may have services outside its unit.
                self._run(["loginctl", "terminate-user", user], tolerate=True)
            self.result.add(f"user {user} already exists")
            if home:
                self._run(["install", "-d", "-m", "0700", home], tolerate=True)
                self._run(["chown", "-R", f"{user}:", home], tolerate=True)
            return
        parent = str(Path(home).parent) if home else ""
        if parent and not self.dry_run:
            Path(parent).mkdir(parents=True, exist_ok=True)
        groups = []
        if user.startswith("multiseat-"):
            self._run(["groupadd", "-rf", "multiseat-guests"])
            groups = ["--groups", "multiseat-guests"]
        if not self._run([
            "useradd", "--no-create-home", "--shell", "/bin/bash", *groups,
            "--home-dir", home or f"/home/{user}", user,
        ]):
            raise RuntimeError(f"Could not create guest account {user}")
        if home:
            self._run(["install", "-d", "-m", "0700", home], tolerate=True)
            self._run(["chown", "-R", f"{user}:", home], tolerate=True)

    def _wait_path(self, path: Path, timeout: float) -> bool:
        if self.dry_run:
            self.result.add(f"[dry-run] wait for {path}")
            return True
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if path.exists():
                self.result.add(f"{path} is ready")
                return True
            self.sleep(0.2)
        self.result.fail(f"timed out waiting for {path}")
        return False

    def _start_unit(self, action: Action) -> None:
        unit = str(action.data["unit"])
        self._run(["systemctl", "stop", unit], tolerate=True)
        self._run(["systemctl", "reset-failed", unit], tolerate=True)
        argv = action_commands(action, self.host)[0]
        if not self._run(argv):
            self.result.add(f"hint: journalctl -u {unit} -b")
            if action.data.get("native_display"):
                raise RuntimeError(f"Plasma could not lease {action.data['argv'][-1]}. See journalctl -b -u {unit}.")
            if action.data.get("shared_display"):
                raise RuntimeError(f"Could not show the guest on {action.data['argv'][-1]}. "
                                   "Check that the output is enabled on the main Wayland desktop "
                                   f"and supports layer-shell. See journalctl -b -u {unit}.")
        elif action.data.get("lease_sockets") and not self.dry_run:
            self._wait_leases(unit, action.data["lease_sockets"])

    def _wait_leases(self, unit: str, paths: list[str], timeout: float = 5) -> None:
        """Wait once per card, without connecting and consuming a client's lease."""
        deadline = time.monotonic() + timeout
        while True:
            if self.runner(["systemctl", "is-active", "--quiet", unit]).returncode:
                raise RuntimeError(f"{unit} exited during startup. See journalctl -b -u {unit}")
            # A stale socket file, or a socket between bind() and listen(),
            # isn't ready. Linux exposes listening SOCK_SEQPACKET sockets here.
            listening = set()
            for line in Path("/proc/net/unix").read_text(errors="replace").splitlines()[1:]:
                fields = line.split(maxsplit=7)
                if len(fields) == 8 and fields[4] == "0005" and int(fields[3], 16) & 0x10000:
                    listening.add(fields[7])
            missing = [p for p in paths if p not in listening or not Path(p).is_socket()]
            if not missing:
                self.result.add(f"{unit} is listening on {', '.join(paths)}")
                return
            if time.monotonic() >= deadline:
                raise RuntimeError(f"{unit} did not open {', '.join(missing)}. See journalctl -b -u {unit}")
            self.sleep(0.1)

    def _stop_stray_units(self, prefix: str) -> None:
        try:
            completed = self.runner([
                "systemctl", "list-units", "--plain", "--no-legend", "--all", "--no-pager",
                f"{prefix}-*",
            ])
        except (OSError, subprocess.SubprocessError) as error:
            self.result.add(f"skipped stray-unit cleanup: {error}")
            return
        if getattr(completed, "returncode", 1) != 0:
            detail = (getattr(completed, "stderr", "") or "").strip()
            suffix = f": {detail}" if detail else ""
            self.result.add(f"skipped stray-unit cleanup (systemctl exited {completed.returncode}){suffix}")
            return
        for line in (completed.stdout or "").splitlines():
            unit = line.split(maxsplit=1)[0] if line.strip() else ""
            if unit.endswith(".service") and unit.startswith((f"{prefix}-seat", f"{prefix}-dlm-")):
                self._run(["systemctl", "stop", unit], tolerate=True)


def apply_plan(
    plan: Plan,
    host: Host,
    *,
    dry_run: bool = False,
    runner: Runner | None = None,
    state_path: Path | None = None,
) -> Result:
    return Executor(host, dry_run=dry_run, runner=runner, state_path=state_path).apply(plan)
