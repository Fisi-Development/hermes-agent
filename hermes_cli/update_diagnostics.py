"""Print update evidence as JSON with python -m hermes_cli.update_diagnostics."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from hermes_cli.config_read_scope import read_only_config


@read_only_config()
def effective_update_policy() -> dict:
    """Resolve the setting as the non-interactive updater does, without creating a home."""
    from hermes_cli import config, managed_scope

    key = "non_interactive_local_changes"
    missing = object()
    effective = config.cfg_get(
        config.load_config_readonly(), "updates", key, default=missing,
    )
    source = "default"
    if effective is not missing:
        managed_dir = managed_scope.get_managed_dir()
        managed = config.cfg_get(managed_scope.load_managed_config(), "updates", key, default=missing)
        if managed_dir is not None and managed is not missing:
            source = str((managed_dir / "config.yaml").absolute())
        elif (not config.get_active_config_parse_failure()
              and config.cfg_get(config.read_raw_config_readonly(), "updates", key, default=missing) is not missing):
            source = str(config.get_config_path().absolute())

    return {
        "key": f"updates.{key}",
        "value": "discard" if str(effective).lower() == "discard" else "stash",
        "source": source,
        "from_default": source == "default",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("policy", help="Report effective non-interactive update policy and its config source")
    audit = commands.add_parser("windows-desktop", help="Audit a Windows Desktop update attempt")
    audit.add_argument("--checkout", type=Path, default=Path(__file__).resolve().parent.parent)
    audit.add_argument("--temp-dir", type=Path, default=os.environ.get("TEMP") or os.environ.get("TMP"))
    audit.add_argument("--receipt", type=Path, help="Override the receipt file under HERMES_HOME")
    audit.add_argument("--desktop-exe", type=Path, help="Override the expected packaged Hermes.exe path")
    audit.add_argument("--started-at", help="ISO 8601 attempt start with an offset, required for older handoff receipts")
    args = parser.parse_args(argv)
    if args.command == "policy":
        print(json.dumps(effective_update_policy(), indent=2))
        return 0

    if os.name != "nt":
        audit.error("Windows process inventory requires a Windows host")
    if args.temp_dir is None:
        audit.error("provide --temp-dir when TEMP and TMP are unset")

    from hermes_constants import get_hermes_home
    from hermes_cli.windows_desktop_update_audit import audit_windows_desktop_update

    result = audit_windows_desktop_update(
        home=get_hermes_home(), checkout=args.checkout, temp_dir=args.temp_dir,
        receipt_path=args.receipt, desktop_exe=args.desktop_exe, started_at=args.started_at,
    )
    print(json.dumps(result, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
