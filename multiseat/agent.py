"""Privileged helper: validate, plan and apply a multiseat layout.

This module is the only place that needs root. It is invoked as
``multiseat-agent <verb> --stdin`` by :mod:`multiseat.escalate`.
"""

from __future__ import annotations

import argparse
import json
import os
import pwd
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from . import handoff
from .desktops import DESKTOPS, desktop_key
from .backend import AppliedState, Executor, render_commands
from .host import PACKAGES, PACKAGE_MANAGER_KEYS, detect
from .model import Layout, LayoutError, system_layout_path
from .planner import DLM_UNIT_PREFIX, build_plan, filter_plan, state_from_plan, teardown_plan
from .protocol import encode_result

UNIT_PATH = Path("/etc/systemd/system/multiseat.service")
UNIT_TEMPLATE = """[Unit]
Description=Multiseat seats
After=systemd-user-sessions.service
Conflicts=getty@tty1.service

[Service]
Type=oneshot
RemainAfterExit=yes
Environment=PYTHONPATH={root}
ExecStart={python} -m multiseat.agent boot
ExecStop={python} -m multiseat.agent teardown

[Install]
WantedBy=multi-user.target
"""


def load_payload_layout(payload: dict[str, Any]) -> Layout:
    data = payload.get("layout")
    if isinstance(data, dict):
        return Layout.from_dict(data)
    path = payload.get("layout_path")
    if path:
        return Layout.load(path)
    raise LayoutError("No layout was provided.")


def _result(ok: bool, log: list[str] | None = None, errors: list[str] | None = None,
            state: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "ok": ok,
        "log": log or [],
        "errors": errors or [],
        "state": state,
    }
    payload.update(extra)
    return payload


def _running(unit):
    return subprocess.run(["systemctl", "is-active", "--quiet", unit],
                          timeout=4, check=False).returncode == 0


def _has_card(pid, node):
    if not pid.isdigit() or pid == "0":
        return False
    for fd in Path(f"/proc/{pid}/fd").glob("*"):
        try:
            if os.readlink(fd) == node:
                return True
        except OSError:
            continue  # The compositor may have closed this fd since glob().
    return False


def _desktop_pid(account, compositor, node, proc=Path("/proc")):
    """KWin and GNOME Shell can run under systemd --user, outside the launcher unit."""
    try:
        uid = pwd.getpwnam(account).pw_uid
    except KeyError:
        return ""
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if entry.stat().st_uid != uid or (entry / "comm").read_text().strip() != DESKTOPS[compositor][2]:
                continue
            if _has_card(entry.name, node):
                return entry.name
        except OSError:
            continue  # the process may have exited
    return ""


def _plasma_ready(account, proc=Path("/proc")):
    """Native guests have their own account. KWin alone can show a stalled splash."""
    try:
        uid = pwd.getpwnam(account).pw_uid
    except KeyError:
        return False
    names = set()
    for entry in proc.iterdir():
        try:
            if entry.name.isdigit() and entry.stat().st_uid == uid:
                names.add((entry / "comm").read_text().strip())
        except OSError:
            continue
    return "plasmashell" in names and "ksplashqml" not in names


def _check_displays(plan, started, since=None):
    """Wait for the actual compositor, not just systemd-run's exit status."""
    from .seats import drm_owner
    targets = [s for s in plan.seats.values() if s.managed and
               (s.unit in started or s.mode in ("per_card", "shared", "native"))]
    if not targets:
        return []
    since = time.time() if since is None else since
    stable = {}
    managers = {f"{DLM_UNIT_PREFIX}-{s.card}" for s in targets if s.mode == "lease"}
    full_desktop = any(getattr(s, "compositor", "") in DESKTOPS for s in targets)
    deadline = time.monotonic() + (22 if full_desktop else 8)
    while True:
        errors = []
        for unit in managers:
            if not _running(unit):
                return [f"{unit} stopped while starting displays. See journalctl -b -u {unit}"]
        for seat in targets:
            flag = "-t" if seat.mode == "per_card" and seat.seat_id != "seat0" else "-u"
            hint = f"See journalctl -b {flag} {seat.unit}"
            if not _running(seat.unit):
                stable.pop(seat.unit, None)
                errors.append(f"{seat.name} is not running. {hint}")
                continue
            if seat.mode == "native" and not _running(f"{seat.unit}-display"):
                return [f"{seat.name}: Plasma lease ended. See journalctl -b -u {seat.unit}-display"]
            if seat.mode == "shared":
                if not _running(f"{seat.unit}-display"):
                    return [f"{seat.name}: shared display disconnected. See journalctl -b -u {seat.unit}-display"]
                continue
            # Leased displays share the manager's card, not its logind seat.
            if seat.mode == "per_card":
                owner = drm_owner(seat.card)
                if owner != seat.seat_id:
                    errors.append(f"{seat.card} belongs to {owner}, expected {seat.seat_id}.")
                    continue
            node = f"/dev/dri/{seat.card}"
            if getattr(seat, "compositor", "") in DESKTOPS:
                pid = _desktop_pid(seat.account, seat.compositor, node)
            else:
                pid = subprocess.check_output(["systemctl", "show", seat.unit, "-p", "MainPID",
                                               "--value"], text=True, timeout=3).strip()
                if not _has_card(pid, node):
                    pid = ""
            if not pid:
                errors.append(f"{seat.name} has not opened {node}. {hint}")
                stable.pop(seat.unit, None)
                continue
            if seat.mode == "native" and seat.unit in started and not _plasma_ready(seat.account):
                errors.append(f"{seat.name} is waiting for Plasma Workspace to finish startup. {hint}")
                stable.pop(seat.unit, None)
                continue
            for connector in seat.connectors:
                enabled = Path("/sys/class/drm") / Path(connector).name / "enabled"
                if enabled.is_file() and enabled.read_text().strip() == "disabled":
                    errors.append(f"{connector} is disabled. {hint}")
            # A previous framebuffer can still be enabled during a crash loop.
            if seat.unit in started:
                now = time.monotonic()
                if stable.get(seat.unit, (None,))[0] != pid:
                    stable[seat.unit] = (pid, now)
                if now - stable[seat.unit][1] < 2:
                    errors.append(f"{seat.name} did not stay running on {node}. {hint}")
        if not errors:
            return []
        if time.monotonic() >= deadline:
            for seat in targets:
                if seat.unit in started and any(e.startswith(seat.name + " ") for e in errors):
                    detail = handoff.failure(seat, since)
                    if detail:
                        errors.insert(0, f"{seat.name}: {detail}")
            return errors
        time.sleep(0.4)


def execute(verb: str, payload: dict[str, Any], *, dry_run: bool = False) -> dict[str, Any]:
    """Run one agent verb and return a JSON-serialisable result."""
    host = detect()

    if verb in ("install-units", "uninstall-units"):
        return _install_units(verb)
    if verb == "install-packages":
        return _install_packages(payload, host)

    if verb == "save-layout":
        if os.geteuid() != 0:
            return _result(False, errors=["Must run as root."])
        try:
            layout = load_payload_layout(payload)
        except (LayoutError, ValueError) as error:
            return _result(False, errors=[str(error)])
        target = system_layout_path()
        try:
            layout.desktop_hint = desktop_key(host.desktop) or layout.desktop_hint
            layout.save(target)
        except OSError as error:
            return _result(False, errors=[f"could not write {target}: {error}"])
        return _result(True, log=[f"wrote {target}"])

    if verb == "boot":
        layout_path = system_layout_path()
        try:
            layout = Layout.load(layout_path)
        except LayoutError as error:
            return _result(False, errors=[f"{error} (save a layout to {layout_path} first)"])
        payload = {"layout": layout.to_dict()}
    else:
        try:
            layout = load_payload_layout(payload)
        except (LayoutError, ValueError) as error:
            # Teardown must still work when the layout file is gone.
            if verb != "teardown":
                return _result(False, errors=[str(error)])
            layout = Layout.new(os.environ.get("USER") or "root")

    if verb == "teardown":
        plan = teardown_plan(layout, host)
    else:
        plan = build_plan(layout, host)

    if verb == "preview" or dry_run:
        filtered = filter_plan(plan, AppliedState.load().to_dict())
        from . import seats
        filtered.actions = [x for x in filtered.actions if x.kind not in ("attach", "reload_udev")]
        commands = render_commands(filtered, host)
        commands += ["# runtime udev rules:", seats.rules_text(seats.assignments(layout))]
        return _result(plan.ok, log=commands, errors=[str(issue) for issue in plan.errors],
                       mode=plan.mode, summary=plan.summary(), plan=filtered.to_dict())

    if os.geteuid() != 0:
        return _result(False, errors=["The agent must run as root to change the system."])

    state = AppliedState.load().to_dict()
    # A cached signature is not evidence that the compositor is still alive.
    if verb == "apply":
        for sid in list(state["seats"]):
            seat = plan.seats.get(sid)
            if seat and seat.managed:
                if not _running(seat.unit):
                    del state["seats"][sid]
                elif seat.mode == "native" and not _running(f"{seat.unit}-display"):
                    del state["seats"][sid]
                elif seat.mode == "shared" and not _running(f"{seat.unit}-display"):
                    state["seats"][sid]["connectors"] = []
    filtered = plan if verb in ("boot", "teardown") else filter_plan(plan, state)
    executor = Executor(host, dry_run=False)
    from . import session
    if verb not in ("boot", "teardown"):
        filtered = session.keep_running(plan, filtered)
    filtered.actions = [x for x in filtered.actions if x.kind not in ("attach", "reload_udev")]
    moved = []
    if filtered.ok:  # assign devices before compositors start
        from . import seats
        if verb == "teardown":
            layout.devices = []
        try:
            # Probe as the desktop user before moving input or stopping
            # anything. The helper checks protocol support without mapping.
            for action in filtered.actions:
                if action.data.get("native_display"):
                    helper, _, *args = action.data["argv"]
                    probe = subprocess.run([helper, "--probe", *args], capture_output=True, text=True, timeout=8)
                    if probe.returncode:
                        return _result(False, errors=[probe.stderr.strip() or "Log in to Plasma (Multiseat) first."])
                if action.data.get("shared_display"):
                    helper, main, guest, reserved, connector = action.data["argv"]
                    probe = subprocess.run([helper, "--probe", main, reserved, connector],
                                           capture_output=True, text=True, timeout=10)
                    if probe.returncode:
                        return _result(False, errors=[probe.stderr.strip() or f"Cannot present on {connector}"])
            executor.release_units(filtered)
            moved = seats.sync(layout)
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            return _result(False, errors=[f"Device switch failed: {error}"])
    since = time.time()
    result = executor.apply(filtered, persist=False)
    if result.ok and verb != "teardown":
        started = {a.data["unit"] for a in filtered.actions if a.kind == "start_unit"}
        try:
            for error in _check_displays(plan, started, since):
                result.fail(error)
        except (OSError, subprocess.SubprocessError) as error:
            result.fail(f"Could not verify the display switch: {error}")
    if not result.ok and filtered.ok:
        # Failed starts may still have Restart=always pending. Do not allow
        # these units to reclaim a GPU when rollback reassigns it.
        if filtered.units():
            try:
                subprocess.run(["systemctl", "stop", *reversed(filtered.units())],
                               check=False, timeout=10)
            except (OSError, subprocess.SubprocessError) as error:
                result.fail(f"Could not stop failed units: {error}")
    if result.ok and verb == "teardown":
        AppliedState().save()
        moved += session.audio(layout) + session.remove_guests()
    elif result.ok:
        state = AppliedState.from_dict(state_from_plan(plan))  # all units, not just restarted ones
        state.save()
        result.state = state.to_dict()
        moved += session.audio(layout, plan)
        moved += session.remove_guests({p.account for p in plan.seats.values()})
    log = [f"[{plan.mode}] {plan.summary()}"] + moved + result.log
    return _result(result.ok, log=log, errors=result.errors, state=result.state,
                   mode=plan.mode, summary=plan.summary(), skipped=filtered.skipped_seats)


def _install_packages(payload: dict[str, Any], host) -> dict[str, Any]:
    logical_names = payload.get("packages")
    if not isinstance(logical_names, list) or not logical_names:
        return _result(False, errors=["No packages were requested."])
    if any(not isinstance(name, str) or name not in PACKAGES for name in logical_names):
        return _result(False, errors=["The package request contains an unsupported feature."])
    if len(set(logical_names)) != len(logical_names):
        return _result(False, errors=["The package request contains duplicate features."])
    manager_key = PACKAGE_MANAGER_KEYS.get(host.package_manager or "")
    if manager_key is None:
        return _result(False, errors=[
            f"No supported package manager was detected on {host.pretty_name or 'this system'}."
        ])
    missing = [name for name in logical_names if manager_key not in PACKAGES[name]]
    if missing:
        return _result(False, errors=[
            f"No {host.package_manager} package mapping for: {', '.join(missing)}."
        ])
    command = host.install_command(logical_names)
    if command is None:
        return _result(False, errors=[
            f"No package mapping is available for {host.package_manager or 'this system'}."
        ])
    if os.geteuid() != 0:
        return _result(False, errors=["The agent must run as root to install packages."])
    argv = shlex.split(command)
    if argv and argv[0] in ("pkexec", "sudo"):
        argv = argv[1:]
    try:
        completed = subprocess.run(argv, check=False)
    except OSError as error:
        return _result(False, errors=[f"could not run package manager: {error}"])
    if completed.returncode:
        return _result(False, errors=[f"package manager exited with status {completed.returncode}."])
    return _result(True, log=[f"installed: {', '.join(logical_names)}"])


def _install_units(verb: str) -> dict[str, Any]:
    if verb == "uninstall-units":
        if os.geteuid() != 0:
            return _result(False, errors=["Must run as root."])
        try:
            UNIT_PATH.unlink(missing_ok=True)
        except OSError as error:
            return _result(False, errors=[str(error)])
        return _result(True, log=[f"removed {UNIT_PATH}"])

    if os.geteuid() != 0:
        return _result(False, errors=["Must run as root."])
    root = Path(__file__).resolve().parent.parent
    content = UNIT_TEMPLATE.format(root=root, python=sys.executable or "/usr/bin/python3")
    if getattr(sys, "frozen", False):
        content = content.replace("-m multiseat.agent", "agent")
    try:
        UNIT_PATH.parent.mkdir(parents=True, exist_ok=True)
        UNIT_PATH.write_text(content)
    except OSError as error:
        return _result(False, errors=[str(error)])
    return _result(True, log=[
        f"wrote {UNIT_PATH}",
        "next: systemctl daemon-reload && systemctl enable --now multiseat.service",
    ])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="multiseat-agent",
                                     description="Privileged multiseat helper.")
    parser.add_argument("verb", choices=[
        "apply", "preview", "teardown", "boot", "save-layout",
        "install-units", "uninstall-units", "install-packages",
    ])
    parser.add_argument("--stdin", action="store_true", help="read a JSON payload from stdin")
    parser.add_argument("--layout", help="read the layout JSON from this path")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--quiet", action="store_true", help="do not mirror logs to stderr")
    args = parser.parse_args(argv)

    payload: dict[str, Any] = {}
    if args.stdin:
        raw = sys.stdin.read().strip()
        if raw:
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError as error:
                result = _result(False, errors=[f"invalid JSON payload: {error}"])
                print(encode_result(result))
                return 2
    if args.layout:
        payload["layout_path"] = args.layout

    try:
        result = execute(args.verb, payload, dry_run=args.dry_run)
    except Exception as error:  # never leave the caller without a parseable answer
        result = _result(False, errors=[f"{type(error).__name__}: {error}"])

    if not args.quiet:
        for line in result.get("log") or []:
            print(line, file=sys.stderr)
        for line in result.get("errors") or []:
            print(f"error: {line}", file=sys.stderr)
    print(encode_result(result))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
