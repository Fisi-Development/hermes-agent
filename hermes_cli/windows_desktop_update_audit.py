"""Read-only Windows Desktop update audit using on-disk and live process evidence."""

from __future__ import annotations

import json
import os
import re
import subprocess
from datetime import datetime
from pathlib import Path, PureWindowsPath
from stat import S_ISDIR
from typing import Iterable, TypedDict

from hermes_cli.config_read_scope import read_only_config


_HEALTH_CHECKS = ("critical_imports", "critical_syntax", "dependencies", "node_dependencies")
_BUILD_SCRIPTS = {"build.mjs", "run-electron-builder.mjs", "electron-builder.js"}
_UI_PREFIX = "hermes-update-ui-"
_LEGACY_RECEIPT = ".hermes-update-receipt.json"


class ProcessRow(TypedDict):
    pid: int
    name: str | None
    exe: str | None
    cmdline: list[str] | None
    cwd: str | None
    create_time: float | None


def windows_process_rows() -> Iterable[ProcessRow]:
    """Collect process metadata without invoking a shell or changing processes."""
    import psutil

    for process in psutil.process_iter(list(ProcessRow.__annotations__)):
        yield process.info


def _object(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _read_object(path: Path) -> dict:
    try:
        return _object(json.loads(path.read_text(encoding="utf-8-sig")))
    except (OSError, ValueError):
        return {}


def _timestamp(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return stamp.timestamp() if stamp.tzinfo is not None else None
    except (ValueError, OverflowError, OSError):
        return None


def _legacy_receipt_time(receipt: dict) -> float | None:
    # The Desktop handoff records Unix seconds rather than an ISO timestamp.
    stamp = receipt.get("timestamp")
    if type(stamp) in (int, float) and 0 < stamp < float("inf"):
        return stamp
    return None


def _latest_receipt(home: Path) -> tuple[Path, dict]:
    legacy_path = home / _LEGACY_RECEIPT
    modern_path = home / "logs/update_receipts/latest.json"
    legacy = _read_object(legacy_path)
    modern = _read_object(modern_path)
    legacy_time = _legacy_receipt_time(legacy)
    modern_time = _timestamp(modern.get("finished_at")) or _timestamp(modern.get("started_at"))
    if legacy_time is not None and (modern_time is None or legacy_time >= modern_time):
        return legacy_path, legacy
    if legacy and not modern:
        return legacy_path, legacy
    return modern_path, modern


def _commit(value: object) -> str | None:
    if isinstance(value, str) and re.fullmatch("[0-9a-fA-F]{40}", value) and value != "0" * 40:
        return value.lower()
    return None


def _ref_branch(ref: str) -> str:
    if ref.startswith("refs/remotes/"):
        return ref.split("/", 3)[-1]
    return ref.removeprefix("refs/heads/")


def _desktop_build(row: ProcessRow, argv: list[str], name: str, checkout: Path) -> bool:
    if name not in {"node.exe", "bun.exe", "hermes.exe", "python.exe", "pythonw.exe"}:
        return False
    paths = [PureWindowsPath(arg) for arg in argv[1:]]
    root = PureWindowsPath(checkout)
    desktop = root / "apps" / "desktop"
    cwd = PureWindowsPath(row["cwd"] or ".")
    if name in {"node.exe", "bun.exe"}:
        for path in paths:
            path = cwd / path
            if path.is_relative_to(desktop) and (
                path.name in _BUILD_SCRIPTS
                or path.name == "cli.js" and "electron-builder" in path.parts
            ):
                return True
        return (cwd.is_relative_to(desktop) and len(argv) >= 4
                and paths[0].name == "npm-cli.js" and argv[2] == "run"
                and argv[3] in {"build", "pack", "builder"})
    if "--build-only" not in argv and "--force-build" not in argv:
        return False
    from hermes_cli.update_cmd_windows import _hermes_holder_subcommand

    return cwd.is_relative_to(root) and _hermes_holder_subcommand(subprocess.list2cmdline(argv)) == "desktop"


def _classify_processes(
    rows: Iterable[ProcessRow], checkout: Path, desktop_exe: Path, gateway: dict, started: float | None,
) -> dict[str, list[int]]:
    from gateway.status import looks_like_gateway_runtime_command_line

    found: dict[str, list[int]] = {"desktop": [], "gateway": [], "desktop_build": [], "updater_ui": []}
    for row in rows:
        argv = row["cmdline"] or []
        name = PureWindowsPath(row["exe"] or row["name"] or ".").name.lower()
        pid = row["pid"]
        if _desktop_build(row, argv, name, checkout):
            found["desktop_build"].append(pid)
        if name == "msedge.exe" and any(
            arg.startswith("--user-data-dir=")
            and PureWindowsPath(arg.partition("=")[2]).name.lower().startswith(_UI_PREFIX)
            for arg in argv[1:]
        ):
            found["updater_ui"].append(pid)
        if (row["exe"] and PureWindowsPath(row["exe"]) == PureWindowsPath(desktop_exe)
                and started is not None and row["create_time"] is not None
                and row["create_time"] >= started and argv
                and not any(arg.startswith("--type=") for arg in argv[1:])):
            found["desktop"].append(pid)
        if pid == gateway.get("pid") and (
            name in {"hermes.exe", "hermes-gateway.exe"} or re.fullmatch(r"python[\d.]*w?\.exe", name)
        ):
            # Windows gateway records store psutil's creation time in centiseconds.
            fingerprint = gateway.get("start_time")
            created = row["create_time"]
            if started is None or created is None or created < started:
                continue
            if fingerprint is not None and round(created * 100) != fingerprint:
                continue
            if looks_like_gateway_runtime_command_line(subprocess.list2cmdline(argv)):
                found["gateway"].append(pid)
    return found


def _attempt_directories(temp_dir: Path, started: float | None) -> list[str] | None:
    if started is None:
        return None
    try:
        matches = []
        for entry in temp_dir.iterdir():
            if not entry.name.lower().startswith(_UI_PREFIX):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            # Python <3.12 exposes Windows creation time through st_ctime.
            created = getattr(info, "st_birthtime", info.st_ctime if os.name == "nt" else info.st_mtime)
            if S_ISDIR(info.st_mode) and created >= started:
                matches.append(str(entry))
        return sorted(matches)
    except OSError:
        return None


@read_only_config()
def audit_windows_desktop_update(
    *,
    home: Path,
    checkout: Path,
    temp_dir: Path,
    process_rows: Iterable[ProcessRow] | None = None,
    receipt_path: Path | None = None,
    desktop_exe: Path | None = None,
    started_at: str | None = None,
) -> dict:
    """Read one Windows Desktop update attempt and return the evidence and verdict.

    Older handoff receipts record a receipt timestamp, so callers supply the
    attempt start from the handoff log when the receipt has no started_at.
    """
    checkout = checkout.resolve()
    if receipt_path is None:
        receipt_path, receipt = _latest_receipt(home)
    else:
        receipt = _read_object(receipt_path)
    if desktop_exe is None:
        desktop_exe = checkout / "apps/desktop/release/win-unpacked/Hermes.exe"
    else:
        desktop_exe = desktop_exe.resolve()

    stamp_path = checkout / "apps/desktop/build/install-stamp.json"
    stamp = _read_object(stamp_path)
    gateway_path = home / "gateway_state.json"
    gateway = _read_object(gateway_path)

    legacy = "health" in receipt or receipt_path.name == _LEGACY_RECEIPT
    receipt_start = _timestamp(receipt.get("started_at"))
    recorded_start = started_at if started_at is not None else receipt.get("started_at")
    start = _timestamp(started_at) if started_at is not None else receipt_start
    if legacy:
        finished = _legacy_receipt_time(receipt)
        raw_health = _object(receipt.get("health"))
        health = {name: raw_health.get(name) is True for name in _HEALTH_CHECKS}
        commit = _commit(receipt.get("target_sha"))
        receipt_succeeded = (
            receipt.get("success") is True and all(health.values())
            and ("resulting_head" not in receipt or _commit(receipt["resulting_head"]) == commit)
        )
    else:
        health = None
        commit = _commit(_object(receipt.get("post_update")).get("sha"))
        finished = _timestamp(receipt.get("finished_at"))
        receipt_succeeded = (
            receipt.get("outcome") == "success" and start is not None and receipt_start is not None
            and finished is not None and start <= receipt_start <= finished
        )
    target_ref = receipt.get("target_ref")
    built = _timestamp(stamp.get("builtAt"))
    process_inventory_ok = True
    try:
        processes = _classify_processes(
            windows_process_rows() if process_rows is None else process_rows,
            checkout, desktop_exe, gateway, start,
        )
    except OSError:
        processes = {}
        process_inventory_ok = False
    artifacts = _attempt_directories(temp_dir, start)

    raw_platforms = gateway.get("platforms")
    platforms = {name: _object(value).get("state") for name, value in _object(raw_platforms).items()}
    ref_matches = not isinstance(target_ref, str) or not stamp.get("branch") or (
        _ref_branch(target_ref) == stamp.get("branch")
    )
    gateway_sha = gateway.get("code_sha")
    gateway_code_matches = gateway_sha is None or (commit is not None and _commit(gateway_sha) == commit)
    checks = {
        "receipt": (
            start is not None and finished is not None and finished >= start
            and commit is not None and receipt_succeeded
        ),
        "desktop_build": bool(
            commit and _commit(stamp.get("commit")) == commit and ref_matches
            and built is not None and start is not None and built >= start
            and process_inventory_ok and not processes["desktop_build"]
        ),
        "relaunch": bool(
            gateway.get("gateway_state") == "running" and isinstance(raw_platforms, dict)
            and gateway_code_matches
            and all(state in ("connected", "disabled") for state in platforms.values())
            and processes.get("gateway") and processes.get("desktop")
        ),
        "cleanup": artifacts == [] and process_inventory_ok and not processes["updater_ui"],
    }
    return {
        "ok": all(checks.values()),
        "checks": checks,
        "receipt_path": str(receipt_path),
        "health": health,
        "started_at": recorded_start,
        "target_commit": commit,
        "target_ref": target_ref,
        "stamp_path": str(stamp_path),
        "stamp_commit": stamp.get("commit"),
        "stamp_branch": stamp.get("branch"),
        "stamp_built_at": stamp.get("builtAt"),
        "gateway_path": str(gateway_path),
        "gateway_state": gateway.get("gateway_state"),
        "platforms": platforms,
        "process_inventory_ok": process_inventory_ok,
        "processes": processes,
        "current_attempt_directories": artifacts,
    }
