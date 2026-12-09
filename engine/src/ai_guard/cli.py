"""CLI entrypoint for ai-guard."""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from ai_guard import __version__
from ai_guard.core.policy import Policy, PolicyError, load_policy
from ai_guard.core.version import satisfies

if TYPE_CHECKING:
    import argparse

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_USAGE = 2
EXIT_CONFIG = 3
EXIT_INTERNAL = 4

UNGATED_COMMANDS = frozenset({"doctor", "hook"})

_SAFE_RECORD_TOKEN_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_PRE_EVENT_KEYS = frozenset(
    {
        "preedit",
        "preshell",
        "pre-edit",
        "pre-shell",
        "pre-tool",
        "pretooluse",
        "before-tool",
        "beforetool",
        "before-shell",
        "beforeshellexecution",
        "tool.execute.before",
    }
)


class CompatibilityError(ValueError):
    """Raised when the running engine version is outside policy.engine_range."""


def _install_tag_for_policy(policy: Policy) -> str:
    clause = next(
        (c for c in policy.engine_range if c.op in (">=", "==")),
        policy.engine_range[0],
    )
    return f"engine-v{clause.version[0]}.{clause.version[1]}"


def install_command_for_policy(policy: Policy) -> str:
    """Return the uv tool install command for policy's target engine tag."""
    source = (
        policy.engine_source
        if policy.engine_source.startswith("git+")
        else f"git+{policy.engine_source}"
    )
    tag = _install_tag_for_policy(policy)
    return f'uv tool install --force "{source}@{tag}#subdirectory=engine"'


def format_incompatibility_message(engine_version: str, policy: Policy) -> str:
    """Format the compatibility-gate failure message with install hint."""
    return (
        f'ai-guard {engine_version} does not satisfy engine range "{policy.engine}" in .blueprint.json.\n'
        f"Install: {install_command_for_policy(policy)}"
    )


def check_compatibility(
    cwd: Path | None = None,
    *,
    engine_version: str | None = None,
) -> tuple[Path, Policy]:
    """Discover repo root, load policy, and verify engine version compatibility."""
    from ai_guard.core.gitutil import find_repo_root

    repo_root = find_repo_root(cwd)
    policy = load_policy(repo_root)
    ver = __version__ if engine_version is None else engine_version
    if not satisfies(ver, policy.engine_range):
        raise CompatibilityError(format_incompatibility_message(ver, policy))
    return repo_root, policy


def build_parser() -> argparse.ArgumentParser:
    """Build the ai-guard CLI argument parser."""
    import argparse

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
    check_mode.add_argument("--pre-push", action="store_true")
    check.add_argument("pre_push_args", nargs="*", metavar="REMOTE_ARGS")

    subparsers.add_parser("lock")
    subparsers.add_parser("unlock")
    subparsers.add_parser("status")

    verify = subparsers.add_parser("verify")
    verify.add_argument("--fast", action="store_true")
    verify.add_argument("--runtime", action="store_true")
    verify.add_argument("--no-report", action="store_true")

    ci = subparsers.add_parser("ci")
    ci.add_argument("--base", required=True, metavar="REF")
    ci.add_argument("--head-ref", metavar="BRANCH")

    task = subparsers.add_parser("task")
    task_sub = task.add_subparsers(dest="task_command", required=True)
    task_start = task_sub.add_parser("start")
    task_start.add_argument("spec", nargs="?")
    task_start.add_argument("--micro", action="store_true")
    task_start.add_argument("--executor", metavar="VENDOR/MODEL")
    task_start.add_argument("--worktree", action="store_true")
    task_sub.add_parser("review")
    task_sub.add_parser("resume")
    task_done = task_sub.add_parser("done")
    task_done.add_argument("--abort", action="store_true")
    task_done.add_argument("--worktree", metavar="TARGET")
    task_sub.add_parser("status")

    hook = subparsers.add_parser("hook")
    hook.add_argument("harness")
    hook.add_argument("event")

    adapters = subparsers.add_parser("adapters")
    adapters_sub = adapters.add_subparsers(dest="adapters_command", required=True)
    adapters_sync = adapters_sub.add_parser("sync")
    adapters_sync.add_argument("--check", action="store_true")

    auto = subparsers.add_parser("auto")
    auto_sub = auto.add_subparsers(dest="auto_command", required=True)
    auto_start_parser = auto_sub.add_parser("start")
    auto_start_parser.add_argument("--executor", metavar="VENDOR/MODEL")
    auto_sub.add_parser("next")
    auto_sub.add_parser("review")
    auto_sub.add_parser("ship")
    auto_sub.add_parser("status")
    auto_stop_parser = auto_sub.add_parser("stop")
    auto_stop_parser.add_argument("--reason", metavar="TEXT")
    auto_resume_parser = auto_sub.add_parser("resume")
    auto_resume_parser.add_argument("--spec", metavar="PATH")
    auto_ci_review_parser = auto_sub.add_parser("ci-review")
    auto_ci_review_parser.add_argument("--base", required=True, metavar="REF")
    auto_ci_review_parser.add_argument("--head-ref", required=True, metavar="BRANCH")
    auto_ci_review_parser.add_argument("--pr", metavar="NUMBER")
    auto_ci_review_parser.add_argument("--comment", action="store_true")

    return parser


def _command_label(args: argparse.Namespace) -> str:
    if args.command == "task":
        return f"task {args.task_command}"
    if args.command == "adapters":
        return f"adapters {args.adapters_command}"
    if args.command == "auto":
        return f"auto {args.auto_command}"
    return str(args.command)


def _is_pre_event(event_or_kind: str) -> bool:
    return event_or_kind.strip().lower() in _PRE_EVENT_KEYS


def _read_hook_stdin_utf8() -> str:
    buffer = getattr(sys.stdin, "buffer", None)
    if buffer is not None:
        return buffer.read().decode("utf-8")
    return sys.stdin.read()


def _emit_hook_stdout(rendered: str) -> None:
    if not rendered:
        return
    sys.stdout.write(rendered + "\n")
    sys.stdout.flush()


def _record_hook_payload(harness: str, event: str, raw_text: str) -> None:
    record_dir = os.environ.get("AI_GUARD_HOOK_RECORD", "").strip()
    if not record_dir:
        return
    from datetime import datetime, timezone

    safe_harness = _SAFE_RECORD_TOKEN_RE.sub("_", harness.strip()) or "unknown"
    safe_event = _SAFE_RECORD_TOKEN_RE.sub("_", event.strip()) or "unknown"
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    base_dir = Path(record_dir)
    target = base_dir / f"{safe_harness}-{safe_event}-{timestamp}.json"
    counter = 1
    while target.exists():
        target = base_dir / f"{safe_harness}-{safe_event}-{timestamp}-{counter}.json"
        counter += 1
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(raw_text, encoding="utf-8")
    except OSError as exc:
        print(
            f"ai-guard hook: failed to record payload to {target}: {exc}",
            file=sys.stderr,
        )


def _candidate_hook_cwd(payload: dict[str, object]) -> Path:
    from ai_guard.adapters.base import resolve_repo_root

    return Path(resolve_repo_root(payload, workspace_fallback=True))


def _fast_find_repo_root(candidate_cwd: Path) -> Path | None:
    if "GIT_DIR" in os.environ or "GIT_WORK_TREE" in os.environ:
        from ai_guard.core.gitutil import find_repo_root

        return find_repo_root(candidate_cwd)
    cur = candidate_cwd.resolve()
    if ".git" in cur.parts:
        from ai_guard.core.gitutil import find_repo_root

        return find_repo_root(candidate_cwd)
    for parent in (cur, *cur.parents):
        if (parent / ".git").exists():
            return parent
    return None


def run_hook(
    harness: str,
    event: str,
    *,
    engine_version: str | None = None,
) -> int:
    """Execute a harness hook event from UTF-8 stdin and always exit 0."""
    from ai_guard.adapters import get_adapter
    from ai_guard.core.events import Decision, Event

    adapter = None
    parsed: Event | None = None
    try:
        try:
            raw_text = _read_hook_stdin_utf8()
        except UnicodeDecodeError as exc:
            try:
                adapter = get_adapter(harness)
            except KeyError:
                print(
                    f"ai-guard hook: unknown harness {harness!r} (run 'ai-guard doctor' to check the installation)",
                    file=sys.stderr,
                )
                return EXIT_OK
            if _is_pre_event(event):
                _emit_hook_stdout(
                    adapter.render(
                        event,
                        Decision(
                            "deny",
                            f"ai-guard internal error: invalid UTF-8 stdin: {exc} "
                            "(run 'ai-guard doctor' to check the installation)",
                        ),
                    )
                )
            else:
                print(f"ai-guard hook: invalid UTF-8 stdin: {exc}", file=sys.stderr)
                _emit_hook_stdout(adapter.render(event, Decision("neutral")))
            return EXIT_OK

        _record_hook_payload(harness, event, raw_text)

        try:
            adapter = get_adapter(harness)
        except KeyError:
            print(
                f"ai-guard hook: unknown harness {harness!r} (run 'ai-guard doctor' to check the installation)",
                file=sys.stderr,
            )
            return EXIT_OK

        try:
            payload = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            detail = f"line {exc.lineno} column {exc.colno}: {exc.msg}"
            if _is_pre_event(event):
                _emit_hook_stdout(
                    adapter.render(
                        event,
                        Decision(
                            "deny",
                            f"ai-guard internal error: invalid hook JSON payload ({detail}) "
                            "(run 'ai-guard doctor' to check the installation)",
                        ),
                    )
                )
            else:
                print(
                    f"ai-guard hook: invalid hook JSON payload ({detail})",
                    file=sys.stderr,
                )
                _emit_hook_stdout(adapter.render(event, Decision("neutral")))
            return EXIT_OK

        if not isinstance(payload, dict):
            if _is_pre_event(event):
                _emit_hook_stdout(
                    adapter.render(
                        event,
                        Decision(
                            "deny",
                            "ai-guard internal error: hook payload must be a JSON object "
                            "(run 'ai-guard doctor' to check the installation)",
                        ),
                    )
                )
            else:
                print(
                    "ai-guard hook: hook payload must be a JSON object",
                    file=sys.stderr,
                )
                _emit_hook_stdout(adapter.render(event, Decision("neutral")))
            return EXIT_OK

        candidate_cwd = _candidate_hook_cwd(payload)
        if not candidate_cwd.is_dir():
            parsed = adapter.parse(event, payload)
            kind = parsed.kind if parsed is not None else event
            print(
                f"ai-guard hook: repo_root {str(candidate_cwd)!r} is not a directory; returning neutral",
                file=sys.stderr,
            )
            _emit_hook_stdout(adapter.render(kind, Decision("neutral")))
            return EXIT_OK

        try:
            actual_repo_root = _fast_find_repo_root(candidate_cwd)
        except RuntimeError as exc:
            from ai_guard.core.gitutil import GitError

            if not isinstance(exc, GitError):
                raise
            import shutil

            parsed = adapter.parse(event, payload)
            kind = parsed.kind if parsed is not None else event
            if shutil.which("git") is None:
                if _is_pre_event(kind):
                    _emit_hook_stdout(
                        adapter.render(
                            kind,
                            Decision(
                                "deny",
                                f"ai-guard internal error: {exc} (run 'ai-guard doctor' to check the installation)",
                            ),
                        )
                    )
                else:
                    print(f"ai-guard hook: {exc}", file=sys.stderr)
                    _emit_hook_stdout(adapter.render(kind, Decision("neutral")))
                return EXIT_OK
            print(f"ai-guard hook: {exc}; returning neutral", file=sys.stderr)
            _emit_hook_stdout(adapter.render(kind, Decision("neutral")))
            return EXIT_OK

        if actual_repo_root is None:
            parsed = adapter.parse(event, payload)
            kind = parsed.kind if parsed is not None else event
            print(
                f"ai-guard hook: Not a git repository ({candidate_cwd}); returning neutral",
                file=sys.stderr,
            )
            _emit_hook_stdout(adapter.render(kind, Decision("neutral")))
            return EXIT_OK

        parse_payload = dict(payload)
        parse_payload["cwd"] = str(actual_repo_root)
        parsed = adapter.parse(event, parse_payload)
        if parsed is None:
            _emit_hook_stdout(adapter.render(event, Decision("neutral")))
            return EXIT_OK

        try:
            policy = load_policy(actual_repo_root)
            ver = __version__ if engine_version is None else engine_version
            if not satisfies(ver, policy.engine_range):
                raise CompatibilityError(format_incompatibility_message(ver, policy))
        except (CompatibilityError, PolicyError) as exc:
            if parsed.kind in ("PreEdit", "PreShell"):
                reason = (
                    str(exc)
                    if isinstance(exc, CompatibilityError)
                    else f"{exc} (run 'ai-guard doctor' to check the configuration)"
                )
                _emit_hook_stdout(
                    adapter.render(parsed.kind, Decision("deny", reason))
                )
            else:
                print(f"ai-guard hook: {exc}", file=sys.stderr)
                _emit_hook_stdout(adapter.render(parsed.kind, Decision("neutral")))
            return EXIT_OK

        from ai_guard.core.rules import evaluate_event

        decision = evaluate_event(parsed, policy)
        _emit_hook_stdout(adapter.render(parsed.kind, decision))
        return EXIT_OK
    except Exception as exc:
        active_kind = parsed.kind if parsed is not None else event
        if adapter is not None and _is_pre_event(active_kind):
            _emit_hook_stdout(
                adapter.render(
                    active_kind,
                    Decision(
                        "deny",
                        f"ai-guard internal error: {exc} (run 'ai-guard doctor' to check the installation)",
                    ),
                )
            )
        else:
            print(
                f"ai-guard hook: internal error ({active_kind}): {exc}",
                file=sys.stderr,
            )
            if adapter is not None:
                _emit_hook_stdout(adapter.render(active_kind, Decision("neutral")))
        return EXIT_OK


def _dispatch(
    args: argparse.Namespace,
    repo_root: Path | None,
    policy: Policy | None,
) -> int:
    if args.command == "hook":
        return run_hook(args.harness, args.event)

    if args.command == "doctor":
        from ai_guard.doctor import format_doctor_report, run_doctor

        doctor_res = run_doctor(
            Path.cwd(),
            ci=args.ci,
            engine_version=__version__,
        )
        print(format_doctor_report(doctor_res))
        return EXIT_OK if doctor_res.passed else EXIT_FAIL

    from ai_guard.core.backlog import BacklogError
    from ai_guard.core.review import ReviewError
    from ai_guard.core.spec_gate import SpecError
    from ai_guard.core.state import StateError
    from ai_guard.core.verify import ToolMissingError

    try:
        if args.command == "check":
            from ai_guard.core.guardrails import (
                DiffMode,
                check_pre_push,
                check_repo,
                format_findings,
                has_blocking_findings,
            )
            from ai_guard.core.verify import format_staged_result, run_staged_pipeline

            assert repo_root is not None and policy is not None
            if args.pre_push:
                stdin_text = sys.stdin.read()
                remote_name = (
                    args.pre_push_args[0] if len(args.pre_push_args) >= 1 else None
                )
                remote_url = (
                    args.pre_push_args[1] if len(args.pre_push_args) >= 2 else None
                )
                findings = check_pre_push(
                    repo_root,
                    policy,
                    stdin_text,
                    remote_name=remote_name,
                    remote_url=remote_url,
                )
                if findings:
                    print(format_findings(findings))
                return EXIT_FAIL if has_blocking_findings(findings) else EXIT_OK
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
            from ai_guard.core.verify import format_verify_result, run_verify

            assert repo_root is not None and policy is not None
            verify_res = run_verify(
                repo_root,
                policy,
                fast=args.fast,
                runtime=args.runtime,
                no_report=args.no_report,
                engine_version=__version__,
            )
            print(format_verify_result(verify_res))
            return EXIT_OK if verify_res.passed else EXIT_FAIL

        if args.command == "ci":
            from ai_guard.core.ci import format_ci_result, run_ci

            assert repo_root is not None and policy is not None
            raw_head = (
                args.head_ref
                if args.head_ref is not None
                else os.environ.get("GITHUB_HEAD_REF", "")
            )
            head_ref = raw_head.strip() or None
            ci_res = run_ci(repo_root, policy, base=args.base, head_ref=head_ref)
            print(format_ci_result(ci_res))
            return EXIT_OK if ci_res.passed else EXIT_FAIL

        if args.command == "lock":
            from ai_guard.core.lock import format_lock_result, lock_repo

            assert repo_root is not None and policy is not None
            lock_res = lock_repo(repo_root, policy)
            print(format_lock_result(lock_res))
            for warning in lock_res.warnings:
                print(warning, file=sys.stderr)
            return EXIT_OK

        if args.command == "unlock":
            from ai_guard.core.lock import format_unlock_result, unlock_repo

            assert repo_root is not None and policy is not None
            unlock_res = unlock_repo(repo_root, policy)
            print(format_unlock_result(unlock_res))
            return EXIT_OK

        if args.command == "status":
            from ai_guard.core.lock import format_status, get_lock_status

            assert repo_root is not None and policy is not None
            repo_status = get_lock_status(repo_root, policy)
            print(format_status(repo_status))
            for warning in repo_status.warnings:
                print(warning, file=sys.stderr)
            return EXIT_OK

        if args.command == "task":
            from ai_guard.core.task import (
                task_done,
                task_resume,
                task_review,
                task_start,
                task_status,
            )

            assert repo_root is not None and policy is not None
            if args.task_command == "start":
                task_res = task_start(
                    repo_root,
                    policy,
                    spec_path=args.spec,
                    micro=args.micro,
                    executor=args.executor,
                    worktree=args.worktree,
                    cwd=Path.cwd(),
                )
            elif args.task_command == "review":
                task_res = task_review(repo_root)
            elif args.task_command == "resume":
                task_res = task_resume(repo_root)
            elif args.task_command == "done":
                task_res = task_done(
                    repo_root,
                    abort=args.abort,
                    worktree_target=args.worktree,
                    policy=policy,
                    cwd=Path.cwd(),
                )
            elif args.task_command == "status":
                task_res = task_status(repo_root)
            else:  # pragma: no cover
                print(
                    f"ai-guard {_command_label(args)}: not implemented",
                    file=sys.stderr,
                )
                return EXIT_USAGE

            for warning in task_res.warnings:
                print(warning, file=sys.stderr)
            stream = sys.stdout if task_res.passed else sys.stderr
            print(task_res.message, file=stream)
            return EXIT_OK if task_res.passed else EXIT_FAIL

        if args.command == "adapters" and args.adapters_command == "sync":
            from ai_guard.adapters import (
                check_adapter_drift,
                desired_adapter_files,
                format_sync_result,
                sync_adapters,
            )
            from ai_guard.core.guardrails import format_findings, has_blocking_findings

            assert repo_root is not None and policy is not None
            if args.check:
                drift = check_adapter_drift(repo_root, policy)
                if has_blocking_findings(drift):
                    print(format_findings(drift))
                    return EXIT_FAIL
                count = len(desired_adapter_files(policy))
                print(f"Adapters in sync ({count} file(s)).")
                return EXIT_OK
            sync_res = sync_adapters(repo_root, policy)
            if sync_res.passed:
                print(format_sync_result(sync_res))
                return EXIT_OK
            print(format_sync_result(sync_res), file=sys.stderr)
            return EXIT_FAIL

        if args.command == "auto":
            if args.auto_command == "ci-review":
                from ai_guard.core.ci_review import auto_ci_review

                assert repo_root is not None and policy is not None
                ci_rev_res = auto_ci_review(
                    repo_root,
                    policy,
                    base=args.base,
                    head_ref=args.head_ref,
                    pr_number=args.pr,
                    comment=args.comment,
                )
                for warning in ci_rev_res.warnings:
                    print(warning, file=sys.stderr)
                stream = sys.stdout if ci_rev_res.passed else sys.stderr
                print(ci_rev_res.message, file=stream)
                return EXIT_OK if ci_rev_res.passed else EXIT_FAIL

            from ai_guard.core.autonomy import (
                auto_next,
                auto_resume,
                auto_review,
                auto_ship,
                auto_start,
                auto_status,
                auto_stop,
            )

            assert repo_root is not None and policy is not None
            if args.auto_command == "start":
                auto_res = auto_start(repo_root, policy, executor=args.executor)
            elif args.auto_command == "next":
                auto_res = auto_next(repo_root, policy)
            elif args.auto_command == "review":
                auto_res = auto_review(repo_root, policy)
            elif args.auto_command == "ship":
                auto_res = auto_ship(repo_root, policy, cwd=Path.cwd())
            elif args.auto_command == "status":
                auto_res = auto_status(repo_root, policy)
            elif args.auto_command == "stop":
                auto_res = auto_stop(repo_root, reason=args.reason)
            elif args.auto_command == "resume":
                auto_res = auto_resume(
                    repo_root,
                    policy,
                    spec=args.spec,
                    cwd=Path.cwd(),
                )
            else:  # pragma: no cover
                print(
                    f"ai-guard {_command_label(args)}: not implemented",
                    file=sys.stderr,
                )
                return EXIT_USAGE

            for warning in auto_res.warnings:
                print(warning, file=sys.stderr)
            stream = sys.stdout if auto_res.passed else sys.stderr
            print(auto_res.message, file=stream)
            return EXIT_OK if auto_res.passed else EXIT_FAIL
    except (BacklogError, ReviewError, SpecError, StateError, ToolMissingError) as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_CONFIG

    print(f"ai-guard {_command_label(args)}: not implemented", file=sys.stderr)
    return EXIT_USAGE


def _configure_stdio() -> None:
    """Configure stdout/stderr for UTF-8 with replacement to avoid cp1252 crashes on Windows."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, OSError, ValueError):
                pass


def main(argv: Sequence[str] | None = None) -> int:
    """Run the ai-guard CLI."""
    _configure_stdio()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if (
        len(raw_argv) == 3
        and raw_argv[0] == "hook"
        and not raw_argv[1].startswith("-")
        and not raw_argv[2].startswith("-")
    ):
        return run_hook(raw_argv[1], raw_argv[2])

    from ai_guard.core.gitutil import GitError

    parser = build_parser()
    try:
        args = parser.parse_args(raw_argv)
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

    if args.command == "check":
        if not args.pre_push and args.pre_push_args:
            print(
                "ai-guard check: positional remote args are only valid with --pre-push",
                file=sys.stderr,
            )
            return EXIT_USAGE
        if args.pre_push and len(args.pre_push_args) > 2:
            print(
                "ai-guard check --pre-push: accepts at most 2 positional args (REMOTE_NAME REMOTE_URL)",
                file=sys.stderr,
            )
            return EXIT_USAGE

    if args.command == "verify" and args.fast and args.runtime:
        print(
            "ai-guard verify: cannot combine --fast and --runtime",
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
    ) as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_CONFIG
    except Exception as exc:
        print(f"ai-guard: internal error: {exc}", file=sys.stderr)
        return EXIT_INTERNAL
