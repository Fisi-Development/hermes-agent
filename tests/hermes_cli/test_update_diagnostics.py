"""Behavior checks for the read-only update diagnostics."""

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from hermes_cli.update_diagnostics import main
from hermes_cli.windows_desktop_update_audit import audit_windows_desktop_update


_COMMIT = "a" * 40
_HEALTH = {"critical_imports": True, "critical_syntax": True, "dependencies": True, "node_dependencies": True}


@pytest.fixture
def policy_home(tmp_path, monkeypatch):
    home = tmp_path / "profile"
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_MANAGED_DIR", raising=False)
    return home


@pytest.mark.parametrize(("user_value", "override"), [("discard", "stash"), ("stash", "discard")])
def test_policy_reports_the_managed_override(policy_home, tmp_path, monkeypatch, capsys, user_value, override):
    policy_home.mkdir()
    (policy_home / "config.yaml").write_text(f"updates:\n  non_interactive_local_changes: {user_value}\n")
    managed = tmp_path / "managed"
    managed.mkdir()
    path = managed / "config.yaml"
    path.write_text(f"updates:\n  non_interactive_local_changes: {override}\n")
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))

    assert main(["policy"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "key": "updates.non_interactive_local_changes",
        "value": override,
        "source": str(path),
        "from_default": False,
    }
    assert list(policy_home.iterdir()) == [policy_home / "config.yaml"]


@pytest.mark.parametrize("stray_file", [False, True])
def test_policy_defaults_to_stash_without_initializing_home(policy_home, tmp_path, monkeypatch, capsys, stray_file):
    if stray_file:
        checkout = tmp_path / "checkout"
        checkout.mkdir()
        (checkout / "config.yaml").write_text("updates:\n  non_interactive_local_changes: discard\n")
        monkeypatch.chdir(checkout)

    assert main(["policy"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "key": "updates.non_interactive_local_changes",
        "value": "stash",
        "source": "default",
        "from_default": True,
    }
    assert not policy_home.exists()


def test_policy_reports_the_profile_file_for_explicit_stash(policy_home, capsys):
    policy_home.mkdir()
    path = policy_home / "config.yaml"
    path.write_text("updates:\n  non_interactive_local_changes: stash\n")

    assert main(["policy"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["value"] == "stash"
    assert report["source"] == str(path)
    assert report["from_default"] is False


def _write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


def _process(pid, name, *args, exe=None, cwd=None, created=None):
    return {
        "pid": pid, "name": name, "exe": str(exe) if exe else None,
        "cmdline": [str(exe or name), *args], "cwd": str(cwd) if cwd else None, "create_time": created,
    }


@pytest.fixture
def attempt(tmp_path):
    home, checkout, temp_dir = (tmp_path / name for name in ("home", "checkout", "temp"))
    temp_dir.mkdir()
    desktop_dir = checkout / "apps/desktop"
    desktop = desktop_dir / "release/win-unpacked/Hermes.exe"
    receipt_path = home / ".hermes-update-receipt.json"
    stamp_path = desktop_dir / "build/install-stamp.json"
    gateway_path = home / "gateway_state.json"

    def run(*, extra_rows=(), start=1_780_000_000, failed_health=None, stamp_commit=_COMMIT,
            gateway_state="running", platform_state="connected", desktop_running=True,
            gateway_running=True, modern_receipt=False, legacy_start=True, override_start=None,
            gateway_pid_reused=False, receipt_offset=0, gateway_offset=11, gateway_commit=None,
            desktop_offset=20):
        receipt_start = start + receipt_offset
        health = dict(_HEALTH)
        if failed_health:
            health[failed_health] = False
        if modern_receipt:
            _write_json(home / "logs/update_receipts/latest.json", {
                "started_at": _iso(receipt_start), "finished_at": _iso(receipt_start + 2),
                "outcome": "success", "post_update": {"sha": _COMMIT},
            })
        else:
            _write_json(receipt_path, {
                "started_at": _iso(receipt_start) if legacy_start else None,
                "timestamp": receipt_start + 2, "success": True, "health": health,
                "target_sha": _COMMIT, "target_ref": "refs/remotes/fork/fork-integration",
                "resulting_head": _COMMIT,
            })
        _write_json(stamp_path, {"commit": stamp_commit, "branch": "fork-integration", "builtAt": _iso(start + 10)})
        _write_json(gateway_path, {
            "pid": 420, "start_time": round((start + gateway_offset) * 100),
            "code_sha": gateway_commit,
            "gateway_state": gateway_state, "platforms": {"telegram": {"state": platform_state}},
        })
        rows = list(extra_rows)
        if gateway_running:
            rows.append(_process(
                420, "python.exe", "-m", "hermes_cli.main", "gateway", "run",
                created=start + gateway_offset + int(gateway_pid_reused),
            ))
        if desktop_running:
            rows.append(_process(421, "Hermes.exe", exe=desktop, created=start + desktop_offset))
        return audit_windows_desktop_update(
            home=home, checkout=checkout, temp_dir=temp_dir, process_rows=rows, started_at=override_start,
        )

    return run, desktop_dir, temp_dir


@pytest.mark.parametrize(("active", "mismatched"), [(True, False), (False, True)])
def test_success_receipt_requires_finished_matching_build(attempt, active, mismatched):
    run, desktop_dir, _ = attempt
    rows = [_process(422, "node.exe", "scripts/run-electron-builder.mjs", cwd=desktop_dir)] if active else []

    report = run(extra_rows=rows, stamp_commit="b" * 40 if mismatched else _COMMIT)
    assert report["checks"]["receipt"] is True
    assert report["processes"]["desktop_build"] == ([422] if active else [])
    assert report["checks"]["desktop_build"] is False
    assert report["ok"] is False


def test_shell_audit_arguments_do_not_count_as_edge_or_packaging(attempt):
    run, desktop_dir, temp_dir = attempt
    rows = [_process(423, "powershell.exe", "-Command", "Get-CimInstance Win32_Process",
                     f"--user-data-dir={temp_dir / 'hermes-update-ui-123'}",
                     "scripts/run-electron-builder.mjs", cwd=desktop_dir)]

    report = run(extra_rows=rows)
    assert report["processes"]["updater_ui"] == []
    assert report["processes"]["desktop_build"] == []
    assert report["ok"] is True


@pytest.mark.parametrize("current", [False, True])
def test_only_current_attempt_directories_fail_cleanup(attempt, current):
    run, _, temp_dir = attempt
    profile = temp_dir / "hermes-update-ui-123"
    profile.mkdir()
    stat = profile.stat()
    created = getattr(stat, "st_birthtime", stat.st_ctime if os.name == "nt" else stat.st_mtime)

    report = run(start=created - 1 if current else created + 1)
    assert report["current_attempt_directories"] == ([str(profile)] if current else [])
    assert report["ok"] is not current
    assert profile.is_dir()


def test_live_edge_updater_profile_fails_cleanup(attempt):
    run, _, temp_dir = attempt
    profile_arg = f"--user-data-dir={temp_dir / 'hermes-update-ui-123'}"

    report = run(extra_rows=[_process(423, "msedge.exe", "--app=http://127.0.0.1:8080/", profile_arg)])
    assert report["processes"]["updater_ui"] == [423]
    assert report["checks"]["cleanup"] is False
    assert report["ok"] is False


def test_healthy_receipt_matching_build_live_services_and_cleanup_pass(attempt):
    run, _, _ = attempt

    report = run(gateway_commit=_COMMIT)
    assert report["ok"] is True
    assert report["health"] == _HEALTH
    assert report["checks"] == dict.fromkeys(("receipt", "desktop_build", "relaunch", "cleanup"), True)
    assert report["platforms"] == {"telegram": "connected"}
    assert report["processes"]["gateway"] == [420]
    assert report["processes"]["desktop"] == [421]


@pytest.mark.parametrize("values", [
    {"failed_health": "node_dependencies"},
    {"gateway_state": "stopped"},
    {"platform_state": "retrying"},
    {"desktop_running": False},
    {"gateway_running": False},
    {"gateway_pid_reused": True},
    {"legacy_start": False},
])
def test_incomplete_attempt_does_not_pass(attempt, values):
    run, _, _ = attempt
    assert run(**values)["ok"] is False


def test_main_branch_structured_receipt_is_supported(attempt):
    run, _, _ = attempt

    report = run(modern_receipt=True)
    assert report["ok"] is True
    assert report["receipt_path"].endswith("latest.json")
    assert report["target_commit"] == _COMMIT


def test_legacy_receipt_can_use_handoff_attempt_start(attempt):
    run, _, _ = attempt
    started_at = _iso(1_780_000_000)

    report = run(legacy_start=False, override_start=started_at)
    assert report["started_at"] == started_at
    assert report["ok"] is True


@pytest.mark.parametrize(("modern", "offset"), [(False, -10), (True, -1)], ids=["legacy", "modern"])
def test_same_commit_receipt_from_earlier_attempt_fails(attempt, modern, offset):
    run, _, _ = attempt
    started_at = _iso(1_780_000_000)

    report = run(modern_receipt=modern, legacy_start=False, receipt_offset=offset, override_start=started_at)
    assert report["checks"] == {
        "receipt": False, "desktop_build": True, "relaunch": True, "cleanup": True,
    }
    assert report["ok"] is False


@pytest.mark.parametrize("modern_is_newer", [True, False])
def test_default_receipt_path_prefers_newer_receipt(attempt, modern_is_newer):
    run, _, _ = attempt
    run(modern_receipt=not modern_is_newer, start=1_779_999_900)

    report = run(modern_receipt=modern_is_newer)
    expected = "latest.json" if modern_is_newer else ".hermes-update-receipt.json"
    assert Path(report["receipt_path"]).name == expected
    assert report["ok"] is True


@pytest.mark.parametrize(
    ("gateway_offset", "gateway_commit"), [(-1, _COMMIT), (11, "b" * 40)],
    ids=["unrestarted", "wrong-code"],
)
def test_gateway_must_restart_on_target_commit(attempt, gateway_offset, gateway_commit):
    run, _, _ = attempt

    report = run(gateway_offset=gateway_offset, gateway_commit=gateway_commit)
    assert report["checks"] == {
        "receipt": True, "desktop_build": True, "relaunch": False, "cleanup": True,
    }
    assert report["ok"] is False


def test_old_desktop_and_new_renderer_do_not_count_as_relaunched(attempt):
    run, desktop_dir, _ = attempt
    renderer = _process(
        424, "Hermes.exe", "--type=renderer",
        exe=desktop_dir / "release/win-unpacked/Hermes.exe", created=1_780_000_020,
    )

    report = run(desktop_offset=-1, extra_rows=[renderer])
    assert report["processes"]["desktop"] == []
    assert report["checks"] == {
        "receipt": True, "desktop_build": True, "relaunch": False, "cleanup": True,
    }
    assert report["ok"] is False


@pytest.mark.parametrize("corrupt", [False, True])
def test_policy_in_fresh_process_leaves_home_untouched(policy_home, corrupt):
    if corrupt:
        policy_home.mkdir()
        path = policy_home / "config.yaml"
        path.write_text("updates: [\n")

    result = subprocess.run(
        [sys.executable, "-m", "hermes_cli.update_diagnostics", "policy"],
        capture_output=True, text=True, check=True,
    )
    assert json.loads(result.stdout)["value"] == "stash"
    if corrupt:
        assert list(policy_home.iterdir()) == [path]
        assert path.read_text() == "updates: [\n"
    else:
        assert not policy_home.exists()
