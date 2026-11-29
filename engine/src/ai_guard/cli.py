"""CLI entrypoint for ai-guard."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from ai_guard import __version__
from ai_guard.core.ci import format_ci_result, run_ci
from ai_guard.core.gitutil import GitError, find_repo_root
from ai_guard.core.guardrails import (
    DiffMode,
    check_repo,
    format_findings,
    has_blocking_findings,
)
from ai_guard.core.lock import (
    format_lock_result,
    format_status,
    format_unlock_result,
    get_lock_status,
    lock_repo,
    unlock_repo,
)
from ai_guard.core.policy import Policy, PolicyError, load_policy
from ai_guard.core.spec_gate import SpecError
from ai_guard.core.state import StateError
from ai_guard.core.task import (
    task_done,
    task_resume,
    task_review,
    task_start,
    task_status,
)
from ai_guard.core.verify import (
    ToolMissingError,
    format_staged_result,
    format_verify_result,
    run_staged_pipeline,
    run_verify,
)
from ai_guard.core.version import satisfies

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_USAGE = 2
EXIT_CONFIG = 3
EXIT_INTERNAL = 4

UNGATED_COMMANDS = frozenset({"doctor", "hook"})


class CompatibilityError(ValueError):
    """Raised when the running engine version is outside policy.engine_range."""


def _install_tag_for_policy(policy: Policy) -> str:
    clause = next(
        (c for c in policy.engine_range if c.op in (">=", "==")),
        policy.engine_range[0],
    )
    return f"engine-v{clause.version[0]}.{clause.version[1]}"


def format_incompatibility_message(engine_version: str, policy: Policy) -> str:
    """Format the compatibility-gate failure message with install hint."""
    source = (
        policy.engine_source
        if policy.engine_source.startswith("git+")
        else f"git+{policy.engine_source}"
    )
    tag = _install_tag_for_policy(policy)
    return (
        f'ai-guard {engine_version} does not satisfy engine range "{policy.engine}" in .blueprint.json.\n'
        f'Install: uv tool install --force "{source}@{tag}#subdirectory=engine"'
    )


def check_compatibility(
    cwd: Path | None = None,
    *,
    engine_version: str | None = None,
) -> tuple[Path, Policy]:
    """Discover repo root, load policy, and verify engine version compatibility."""
    repo_root = find_repo_root(cwd)
    policy = load_policy(repo_root)
    ver = __version__ if engine_version is None else engine_version
    if not satisfies(ver, policy.engine_range):
        raise CompatibilityError(format_incompatibility_message(ver, policy))
    return repo_root, policy


def build_parser() -> argparse.ArgumentParser:
    """Build the ai-guard CLI argument parser."""
    parser = argparse.ArgumentParser(prog="ai-guard")
    parser.add_argument(
        "--version",
        action="version",
        version=f"ai-guard {__version__}",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    doctor = subparsers.add_parser("doctor")
    doctor.add_argument("--ci", action="store_true")

    check = subparsers.add_parser("check")
    check_mode = check.add_mutually_exclusive_group(required=True)
    check_mode.add_argument("--working", action="store_true")
    check_mode.add_argument("--staged", action="store_true")
    check_mode.add_argument("--range", dest="diff_range", metavar="A...B")

    subparsers.add_parser("lock")
    subparsers.add_parser("unlock")
    subparsers.add_parser("status")

    verify = subparsers.add_parser("verify")
    verify.add_argument("--fast", action="store_true")
    verify.add_argument("--no-report", action="store_true")

    ci = subparsers.add_parser("ci")
    ci.add_argument("--base", required=True, metavar="REF")

    task = subparsers.add_parser("task")
    task_sub = task.add_subparsers(dest="task_command", required=True)
    task_start = task_sub.add_parser("start")
    task_start.add_argument("spec", nargs="?")
    task_start.add_argument("--micro", action="store_true")
    task_start.add_argument("--executor", metavar="VENDOR/MODEL")
    task_sub.add_parser("review")
    task_sub.add_parser("resume")
    task_done = task_sub.add_parser("done")
    task_done.add_argument("--abort", action="store_true")
    task_sub.add_parser("status")

    hook = subparsers.add_parser("hook")
    hook.add_argument("harness")
    hook.add_argument("event")

    adapters = subparsers.add_parser("adapters")
    adapters_sub = adapters.add_subparsers(dest="adapters_command", required=True)
    adapters_sync = adapters_sub.add_parser("sync")
    adapters_sync.add_argument("--check", action="store_true")

    return parser


def _command_label(args: argparse.Namespace) -> str:
    if args.command == "task":
        return f"task {args.task_command}"
    if args.command == "adapters":
        return f"adapters {args.adapters_command}"
    return str(args.command)


def _dispatch(
    args: argparse.Namespace,
    repo_root: Path | None,
    policy: Policy | None,
) -> int:
    if args.command == "check":
        assert repo_root is not None and policy is not None
        if args.staged:
            staged_res = run_staged_pipeline(repo_root, policy)
            print(format_staged_result(staged_res))
            return EXIT_OK if staged_res.passed else EXIT_FAIL
        mode: DiffMode = "working" if args.working else "range"
        findings = check_repo(
            repo_root,
            policy,
            mode=mode,
            diff_range=args.diff_range,
        )
        print(format_findings(findings))
        return EXIT_FAIL if has_blocking_findings(findings) else EXIT_OK

    if args.command == "verify":
        assert repo_root is not None and policy is not None
        verify_res = run_verify(
            repo_root,
            policy,
            fast=args.fast,
            no_report=args.no_report,
            engine_version=__version__,
        )
        print(format_verify_result(verify_res))
        return EXIT_OK if verify_res.passed else EXIT_FAIL

    if args.command == "ci":
        assert repo_root is not None and policy is not None
        ci_res = run_ci(repo_root, policy, base=args.base)
        print(format_ci_result(ci_res))
        return EXIT_OK if ci_res.passed else EXIT_FAIL

    if args.command == "lock":
        assert repo_root is not None and policy is not None
        lock_res = lock_repo(repo_root, policy)
        print(format_lock_result(lock_res))
        for warning in lock_res.warnings:
            print(warning, file=sys.stderr)
        return EXIT_OK

    if args.command == "unlock":
        assert repo_root is not None and policy is not None
        unlock_res = unlock_repo(repo_root, policy)
        print(format_unlock_result(unlock_res))
        return EXIT_OK

    if args.command == "status":
        assert repo_root is not None and policy is not None
        repo_status = get_lock_status(repo_root, policy)
        print(format_status(repo_status))
        for warning in repo_status.warnings:
            print(warning, file=sys.stderr)
        return EXIT_OK

    if args.command == "task":
        assert repo_root is not None and policy is not None
        if args.task_command == "start":
            task_res = task_start(
                repo_root,
                policy,
                spec_path=args.spec,
                micro=args.micro,
                executor=args.executor,
                cwd=Path.cwd(),
            )
        elif args.task_command == "review":
            task_res = task_review(repo_root)
        elif args.task_command == "resume":
            task_res = task_resume(repo_root)
        elif args.task_command == "done":
            task_res = task_done(repo_root, abort=args.abort)
        elif args.task_command == "status":
            task_res = task_status(repo_root)
        else:  # pragma: no cover
            print(f"ai-guard {_command_label(args)}: not implemented", file=sys.stderr)
            return EXIT_USAGE

        for warning in task_res.warnings:
            print(warning, file=sys.stderr)
        stream = sys.stdout if task_res.passed else sys.stderr
        print(task_res.message, file=stream)
        return EXIT_OK if task_res.passed else EXIT_FAIL

    print(f"ai-guard {_command_label(args)}: not implemented", file=sys.stderr)
    return EXIT_USAGE


def main(argv: Sequence[str] | None = None) -> int:
    """Run the ai-guard CLI."""
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        if isinstance(exc.code, int):
            return exc.code
        return EXIT_USAGE if exc.code else EXIT_OK

    if args.command == "task" and args.task_command == "start":
        if bool(args.spec) == bool(args.micro):
            print(
                "ai-guard task start: specify exactly one of SPEC or --micro",
                file=sys.stderr,
            )
            return EXIT_USAGE

    try:
        if args.command not in UNGATED_COMMANDS:
            repo_root, policy = check_compatibility(
                Path.cwd(),
                engine_version=__version__,
            )
        else:
            repo_root, policy = None, None
        return _dispatch(args, repo_root, policy)
    except (
        GitError,
        PolicyError,
        CompatibilityError,
        SpecError,
        StateError,
        ToolMissingError,
    ) as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_CONFIG
    except Exception as exc:
        print(f"ai-guard: internal error: {exc}", file=sys.stderr)
        return EXIT_INTERNAL
