#!/usr/bin/env python3
"""Legacy entry point — kept for backward compatibility.

    .venv/bin/python short.py --send

Routes through the stable launcher so the update-before-start gate
applies to legacy cron/systemd jobs too. New code should use the
`shortforge` command.
"""

from __future__ import annotations

import sys
from pathlib import Path

# Ensure the project root is importable when run from anywhere.
ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def main() -> int:
    argv = sys.argv[1:]

    # Legacy alias: bare `--send` means "process due slots once".
    if argv and argv[0] == "--send":
        argv = ["run", "--send"]
    elif argv and argv[0] == "--status":
        argv = ["status"]
    elif argv and argv[0] == "--help":
        argv = ["--help"]

    # Hand off to the stable launcher (update gate + process lock).
    launcher = ROOT / "shortforge_launcher.py"
    if launcher.exists():
        # Execute in-process to preserve exit codes and stdio.
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "shortforge_launcher", launcher,
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return int(module.main(argv))

    # Fallback: run the CLI directly (launcher missing).
    from shortforge.cli import main as cli_main

    return int(cli_main(argv))


if __name__ == "__main__":
    sys.exit(main())
