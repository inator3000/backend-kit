"""``python -m inator_backend_kit.installer render|check install.toml``.

``render`` prints the app's ``install.sh`` (or writes it with ``-o``, mode
755); ``check`` exits 1 and says what differs when the committed script, the
values or the Compose files disagree. Exit status 2: the arguments or
``install.toml`` cannot be used.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from inator_backend_kit.installer import (
    InstallerConfigError,
    check,
    load_config,
    render,
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m inator_backend_kit.installer",
        description="Make or check an app's install.sh from the kit's template.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    make = commands.add_parser("render", help="print the app's install.sh")
    make.add_argument("config", type=Path, help="the app's install.toml")
    make.add_argument(
        "-o", "--output", type=Path, help="write it here (mode 755) instead"
    )
    verify = commands.add_parser("check", help="fail when install.sh is out of date")
    verify.add_argument("config", type=Path, help="the app's install.toml")
    verify.add_argument(
        "--script",
        type=Path,
        help="the committed script (default: install.sh beside it)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    try:
        if arguments.command == "render":
            text = render(load_config(arguments.config))
            if arguments.output is None:
                sys.stdout.write(text)
            else:
                arguments.output.write_text(text, encoding="utf-8")
                arguments.output.chmod(0o755)
            return 0
        problems = check(arguments.config, arguments.script)
    except (InstallerConfigError, OSError) as error:
        print(f"installer: {error}", file=sys.stderr)
        return 2
    for problem in problems:
        print(f"installer: {problem}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
