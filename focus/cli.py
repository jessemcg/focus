from __future__ import annotations

# Bounded maintenance dispatch precedes GUI/backend and ordinary CLI imports.
import sys as _model_sys
if _model_sys.argv[1:2] == ["model-settings"]:
    from .model_settings import main as _model_settings_main
    raise SystemExit(_model_settings_main())

import argparse
import sys
from pathlib import Path


def _cmd_app(args: argparse.Namespace) -> int:
    from .paths import uses_mcglaw_selection

    directory = args.directory
    if directory is None and uses_mcglaw_selection():
        from . import current_case
        try:
            directory = current_case.selected_bundle(current_case.parse_args([]))
        except (current_case.CurrentCaseFocusError, OSError) as exc:
            print(exc, file=sys.stderr)
            return 1
    from .app import run
    return run(input_dir=directory)


def _cmd_refresh_current_case(args: argparse.Namespace) -> int:
    from .current_case import main as current_case_main

    argv: list[str] = []
    if args.current_case_file is not None:
        argv.extend(["--current-case-file", str(args.current_case_file)])
    if args.open_root is not None:
        argv.extend(["--open-root", str(args.open_root)])
    if args.closed_root is not None:
        argv.extend(["--closed-root", str(args.closed_root)])
    if args.config is not None:
        argv.extend(["--config", str(args.config)])
    if args.quiet:
        argv.append("--quiet")
    return current_case_main(argv)


def _cmd_setup_pi(args: argparse.Namespace) -> int:
    from .setup_pi import setup
    from .pi_runtime import PiRuntimeError
    import subprocess
    try:
        return setup(args)
    except (PiRuntimeError, OSError, ValueError, subprocess.SubprocessError, KeyboardInterrupt) as exc:
        print(f"[FAIL] Pi setup incomplete: {exc}", file=sys.stderr)
        return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="focus")
    subparsers = parser.add_subparsers(dest="command")
    app_parser = subparsers.add_parser("app", help="launch the GTK app")
    app_parser.add_argument("directory", nargs="?", type=Path)
    app_parser.set_defaults(func=_cmd_app)

    refresh_parser = subparsers.add_parser(
        "refresh-current-case",
        help="print the locally selected case bundle (or export to an explicit --config)",
    )
    refresh_parser.add_argument("--current-case-file", type=Path, default=None)
    refresh_parser.add_argument("--open-root", type=Path, default=None)
    refresh_parser.add_argument("--closed-root", type=Path, default=None)
    refresh_parser.add_argument("--config", type=Path, default=None)
    refresh_parser.add_argument("--quiet", action="store_true")
    refresh_parser.set_defaults(func=_cmd_refresh_current_case)
    doctor_parser = subparsers.add_parser("doctor", help="read-only installation diagnostics")
    doctor_parser.add_argument("--json", action="store_true")
    doctor_parser.set_defaults(func=lambda args: __import__("focus.setup_pi", fromlist=["doctor"]).doctor(args.json))
    setup_parser = subparsers.add_parser("setup-pi", help="authenticate, select and verify Pi")
    setup_parser.add_argument("--executable")
    setup_parser.add_argument("--login", action="store_true")
    setup_parser.add_argument("--provider")
    setup_parser.add_argument("--model")
    setup_parser.add_argument("--thinking")
    setup_parser.add_argument("--approve-verification", action="store_true",
                              help="explicit consent to one potentially billable synthetic run")
    setup_parser.set_defaults(func=_cmd_setup_pi)
    return parser


def main(argv: list[str] | None = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    if args_list and args_list[0] == "profiles":
        print("Focus practice profiles are retired. New questions use the fixed neutral research method; private profiles and saved answers are unchanged.", file=sys.stderr)
        return 2
    if not args_list or args_list[0] not in {"app", "refresh-current-case", "doctor", "setup-pi", "-h", "--help"}:
        args_list.insert(0, "app")
    parser = build_parser()
    args = parser.parse_args(args_list)
    return int(args.func(args))
