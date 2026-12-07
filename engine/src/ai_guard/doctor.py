"""Environment, configuration, and enforcement-layer diagnostics (`ai-guard doctor`)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ai_guard import __version__
from ai_guard.adapters import DRIFT_FIX_HINT, check_adapter_drift, desired_adapter_files
from ai_guard.cli import install_command_for_policy
from ai_guard.core.gitutil import GitError, find_repo_root, get_git_config, is_ancestor
from ai_guard.core.guardrails import (
    expand_protected_files,
    get_adapter_protected_paths,
    get_protected_patterns,
)
from ai_guard.core.lock import (
    ROOT_PERMISSION_WARNING,
    WSL_METADATA_WARNING,
    detect_environment_warnings,
    is_file_writable,
)
from ai_guard.core.policy import POLICY_FILENAME, Policy, PolicyError, load_policy
from ai_guard.core.state import StateError, TaskState, load_state
from ai_guard.core.version import satisfies

DoctorStatus = Literal["ok", "warn", "fail"]

_HOOK_CONFIG_SPECS: dict[str, tuple[str, str]] = {
    "claude": (".claude/settings.json", "hooks"),
    "antigravity": (".agents/hooks.json", "ai-guard"),
    "gemini_cli": (".gemini/settings.json", "hooks"),
    "codex": (".codex/hooks.json", "hooks"),
    "cursor": (".cursor/hooks.json", "hooks"),
}

_OPENCODE_PLUGIN_PATH = ".opencode/plugins/ai-guard.js"
_OPENCODE_PLUGIN_MARKER = "ai-guard hook opencode"

_HARNESS_POLICY_WARNINGS: tuple[tuple[str, str, str, str], ...] = (
    (
        "antigravity",
        "antigravity-policy",
        "user-level Antigravity terminal policy (L3) cannot be checked automatically",
        "Verify in Antigravity settings that read-only/verify commands are allowed and mutating commands (unlock, commit, push) require approval.",
    ),
    (
        "gemini_cli",
        "gemini-cli-policy",
        "Gemini CLI folder trust and approval mode (L3) cannot be checked automatically",
        "Trust this workspace folder in Gemini CLI and avoid bypassing confirmation for mutating commands (for example --yolo).",
    ),
    (
        "codex",
        "codex-policy",
        "Codex CLI project trust, hook approval, and sandbox policy (L3) cannot be checked automatically",
        "Trust this project directory in Codex, approve .codex/hooks.json in Codex trust prompts, and review your Codex sandbox/approval policy.",
    ),
    (
        "cursor",
        "cursor-policy",
        "user-level Cursor Auto-Run / Allowlist settings (L3) cannot be checked automatically",
        "Review Cursor Auto-Run / Allowlist settings so mutating commands require confirmation.",
    ),
    (
        "opencode",
        "opencode-policy",
        "OpenCode opencode.json permission settings (L3) and PATH cannot be checked automatically",
        "Review opencode.json permission settings (L3) and ensure 'ai-guard' is on PATH for OpenCode.",
    ),
)

_PREVIEW_LIMIT = 5


@dataclass(frozen=True, slots=True)
class DoctorCheck:
    """Single diagnostic check item emitted by `ai-guard doctor`."""

    name: str
    status: DoctorStatus
    detail: str
    fix: str | None = None

    def __post_init__(self) -> None:
        if self.status in ("warn", "fail") and (not self.fix or not self.fix.strip()):
            raise ValueError(
                f"DoctorCheck {self.name!r} with status {self.status!r} requires a non-empty fix"
            )


@dataclass(frozen=True, slots=True)
class DoctorResult:
    """Aggregated outcome of `ai-guard doctor`."""

    ci: bool
    checks: tuple[DoctorCheck, ...]

    @property
    def passed(self) -> bool:
        """Return True when no check has status 'fail'."""
        return not any(check.status == "fail" for check in self.checks)


@dataclass(frozen=True, slots=True)
class DoctorProbes:
    """Injectable environment probes for testing `doctor` deterministically."""

    which: Callable[[str], str | None] | None = None
    is_windows: bool | None = None
    proc_version_path: Path = Path("/proc/version")
    proc_mounts_path: Path = Path("/proc/mounts")
    euid: int | None = None
    env_repo_path: Path | None = None
    find_repo_root: Callable[[Path], Path] | None = None
    get_git_config: Callable[[Path, str], str | None] | None = None
    is_ancestor: Callable[[Path, str, str], bool] | None = None
    run_command: Callable[[Sequence[str], Path], tuple[int, str]] | None = None


def _preview_items(items: Sequence[str], *, limit: int = _PREVIEW_LIMIT) -> str:
    shown = list(items[:limit])
    if len(items) > limit:
        return f"{', '.join(shown)} (+{len(items) - limit} more)"
    return ", ".join(shown)


def _check_tools(probes: DoctorProbes) -> tuple[str | None, DoctorCheck, DoctorCheck]:
    which_fn = shutil.which if probes.which is None else probes.which
    git_bin = which_fn("git")
    git_check = (
        DoctorCheck("git", "ok", git_bin)
        if git_bin is not None
        else DoctorCheck(
            "git",
            "fail",
            "git not found on PATH",
            fix="Install Git and ensure 'git' is on PATH.",
        )
    )
    uv_bin = which_fn("uv")
    uv_check = (
        DoctorCheck("uv", "ok", uv_bin)
        if uv_bin is not None
        else DoctorCheck(
            "uv",
            "fail",
            "uv not found on PATH",
            fix="Install uv (https://docs.astral.sh/uv/getting-started/installation/) and ensure 'uv' is on PATH.",
        )
    )
    return git_bin, git_check, uv_check


def _check_typescript_stack(
    repo_root: Path,
    probes: DoctorProbes,
    *,
    ci: bool,
) -> tuple[DoctorCheck, ...]:
    which_fn = shutil.which if probes.which is None else probes.which
    node_bin = which_fn("node")
    node_check = (
        DoctorCheck("node", "ok", node_bin)
        if node_bin is not None
        else DoctorCheck(
            "node",
            "fail",
            "node not found on PATH",
            fix="Install Node.js 20+ LTS (https://nodejs.org/) and ensure 'node' is on PATH.",
        )
    )
    npm_bin = which_fn("npm")
    npm_check = (
        DoctorCheck("npm", "ok", npm_bin)
        if npm_bin is not None
        else DoctorCheck(
            "npm",
            "fail",
            "npm not found on PATH",
            fix="Install Node.js 20+ LTS (includes npm) and ensure 'npm' is on PATH.",
        )
    )
    if ci:
        return (node_check, npm_check)

    if not (repo_root / "package.json").is_file():
        modules_check = DoctorCheck(
            "node-modules",
            "fail",
            "package.json missing",
            fix="Create package.json (or re-generate the typescript stack) and run 'npm install'.",
        )
    elif not (repo_root / "node_modules").is_dir():
        modules_check = DoctorCheck(
            "node-modules",
            "fail",
            "node_modules/ missing",
            fix="Run 'npm install' from the repository root to install TypeScript dependencies.",
        )
    else:
        modules_check = DoctorCheck(
            "node-modules",
            "ok",
            "package.json and node_modules/ present",
        )
    return (node_check, npm_check, modules_check)


def _default_run_command(argv: Sequence[str], cwd: Path) -> tuple[int, str]:
    cmd = list(argv)
    if cmd:
        resolved = shutil.which(cmd[0])
        if resolved is None:
            return (1, f"{cmd[0]} not found on PATH")
        cmd[0] = resolved
    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError as exc:
        return (1, str(exc))
    return (proc.returncode, proc.stdout)


def _check_csharp_sdk(
    repo_root: Path,
    dotnet_bin: str | None,
    probes: DoctorProbes,
) -> DoctorCheck:
    sdk_fix = (
        "Install .NET 10 SDK matching global.json "
        "(https://dotnet.microsoft.com/download/dotnet/10.0) "
        "or run 'ai-guard unlock' to update global.json."
    )
    global_json_path = repo_root / "global.json"
    if not global_json_path.is_file():
        return DoctorCheck("dotnet-sdk", "fail", "global.json missing", fix=sdk_fix)

    try:
        parsed = json.loads(global_json_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return DoctorCheck(
            "dotnet-sdk",
            "fail",
            "global.json is unreadable or invalid JSON",
            fix=sdk_fix,
        )

    sdk_section = parsed.get("sdk") if isinstance(parsed, dict) else None
    raw_version = sdk_section.get("version") if isinstance(sdk_section, dict) else None
    if not isinstance(raw_version, str) or not raw_version.strip():
        return DoctorCheck(
            "dotnet-sdk",
            "fail",
            "global.json is missing a valid sdk.version",
            fix=sdk_fix,
        )
    sdk_ver = raw_version.strip()

    if dotnet_bin is None:
        return DoctorCheck(
            "dotnet-sdk",
            "fail",
            f"dotnet not found on PATH (cannot verify SDK for global.json {sdk_ver})",
            fix=sdk_fix,
        )

    run_cmd = _default_run_command if probes.run_command is None else probes.run_command
    rc, output = run_cmd(["dotnet", "--version"], repo_root)
    first_line = next((line.strip() for line in output.splitlines() if line.strip()), "")
    if rc == 0:
        detail = (
            f"SDK {first_line} (global.json {sdk_ver})"
            if first_line
            else f"dotnet --version ok (global.json {sdk_ver})"
        )
        return DoctorCheck("dotnet-sdk", "ok", detail)

    detail = (
        f"dotnet --version failed for global.json {sdk_ver}: {first_line}"
        if first_line
        else f"dotnet --version failed for global.json {sdk_ver} (exit {rc})"
    )
    return DoctorCheck("dotnet-sdk", "fail", detail, fix=sdk_fix)


def _check_csharp_restore(repo_root: Path) -> DoctorCheck:
    restore_fix = "Run 'dotnet restore' from the repository root to restore NuGet packages."
    solutions = sorted(
        p.name
        for p in repo_root.iterdir()
        if p.is_file() and not p.is_symlink() and p.suffix in (".slnx", ".sln")
    )
    if not solutions:
        return DoctorCheck(
            "dotnet-restore",
            "fail",
            "no root .slnx/.sln file found",
            fix=restore_fix,
        )

    csprojs: list[Path] = []
    for folder_name in ("src", "tests"):
        folder = repo_root / folder_name
        if not folder.is_dir() or folder.is_symlink():
            continue
        for dirpath, dirnames, filenames in os.walk(
            folder, topdown=True, followlinks=False
        ):
            current_dir = Path(dirpath)
            dirnames[:] = [
                d
                for d in dirnames
                if d not in ("bin", "obj") and not (current_dir / d).is_symlink()
            ]
            for filename in filenames:
                if not filename.endswith(".csproj"):
                    continue
                full = current_dir / filename
                if full.is_file() and not full.is_symlink():
                    csprojs.append(full)

    csprojs.sort(key=lambda p: p.relative_to(repo_root).as_posix())
    if not csprojs:
        return DoctorCheck(
            "dotnet-restore",
            "fail",
            "no .csproj files found under src/ or tests/",
            fix=restore_fix,
        )

    missing = [
        csproj.relative_to(repo_root).as_posix()
        for csproj in csprojs
        if not (csproj.parent / "obj" / "project.assets.json").is_file()
    ]
    if missing:
        return DoctorCheck(
            "dotnet-restore",
            "fail",
            f"missing obj/project.assets.json for {len(missing)} project(s): {_preview_items(missing)}",
            fix=restore_fix,
        )
    return DoctorCheck(
        "dotnet-restore",
        "ok",
        f"{solutions[0]} and {len(csprojs)} restored project(s)",
    )


def _check_csharp_stack(
    repo_root: Path,
    probes: DoctorProbes,
    *,
    ci: bool,
) -> tuple[DoctorCheck, ...]:
    which_fn = shutil.which if probes.which is None else probes.which
    dotnet_bin = which_fn("dotnet")
    dotnet_check = (
        DoctorCheck("dotnet", "ok", dotnet_bin)
        if dotnet_bin is not None
        else DoctorCheck(
            "dotnet",
            "fail",
            "dotnet not found on PATH",
            fix="Install .NET 10 SDK (https://dotnet.microsoft.com/download/dotnet/10.0) and ensure 'dotnet' is on PATH.",
        )
    )
    sdk_check = _check_csharp_sdk(repo_root, dotnet_bin, probes)
    if ci:
        return (dotnet_check, sdk_check)
    return (dotnet_check, sdk_check, _check_csharp_restore(repo_root))


def _check_media_stack(probes: DoctorProbes) -> tuple[DoctorCheck, ...]:
    which_fn = shutil.which if probes.which is None else probes.which
    ffprobe_bin = which_fn("ffprobe")
    ffprobe_check = (
        DoctorCheck("ffprobe", "ok", ffprobe_bin)
        if ffprobe_bin is not None
        else DoctorCheck(
            "ffprobe",
            "fail",
            "ffprobe not found on PATH",
            fix="Install FFmpeg (https://ffmpeg.org/download.html) and ensure 'ffprobe' is on PATH.",
        )
    )
    ffmpeg_bin = which_fn("ffmpeg")
    ffmpeg_check = (
        DoctorCheck("ffmpeg", "ok", ffmpeg_bin)
        if ffmpeg_bin is not None
        else DoctorCheck(
            "ffmpeg",
            "fail",
            "ffmpeg not found on PATH",
            fix="Install FFmpeg (https://ffmpeg.org/download.html) and ensure 'ffmpeg' is on PATH.",
        )
    )
    return (ffprobe_check, ffmpeg_check)


def _policy_fix_hint(repo_root: Path, exc: PolicyError) -> str:
    if not (repo_root / POLICY_FILENAME).exists():
        return (
            "Create '.blueprint.json' at the repository root "
            "(for example via 'copier copy') and re-run 'ai-guard doctor'."
        )
    if "unsupported schema_version" in str(exc):
        return (
            "Upgrade ai-guard to a version supporting this schema_version, "
            "or update 'schema_version' in .blueprint.json after running 'ai-guard unlock'."
        )
    return (
        "Fix the error in '.blueprint.json' "
        "(run 'ai-guard unlock' first if locked) and re-run 'ai-guard doctor'."
    )


def _check_engine(repo_root: Path, engine_version: str) -> tuple[DoctorCheck, Policy | None]:
    try:
        policy = load_policy(repo_root)
    except PolicyError as exc:
        return (
            DoctorCheck("engine", "fail", str(exc), fix=_policy_fix_hint(repo_root, exc)),
            None,
        )

    if satisfies(engine_version, policy.engine_range):
        return (
            DoctorCheck(
                "engine",
                "ok",
                f'ai-guard {engine_version} satisfies "{policy.engine}" (schema_version {policy.schema_version})',
            ),
            policy,
        )
    return (
        DoctorCheck(
            "engine",
            "fail",
            f'ai-guard {engine_version} does not satisfy engine range "{policy.engine}" in .blueprint.json',
            fix=f"Run '{install_command_for_policy(policy)}'.",
        ),
        policy,
    )


def _check_hooks_path(repo_root: Path, probes: DoctorProbes) -> DoctorCheck:
    git_config_fn = get_git_config if probes.get_git_config is None else probes.get_git_config
    try:
        actual = git_config_fn(repo_root, "core.hooksPath")
    except GitError as exc:
        return DoctorCheck(
            "hooks-path",
            "fail",
            str(exc),
            fix="Check git config and run 'git config core.hooksPath .githooks' from the repository root.",
        )
    if actual == ".githooks":
        return DoctorCheck("hooks-path", "ok", "core.hooksPath is '.githooks'")
    detail = (
        "core.hooksPath is not set (expected '.githooks')"
        if actual is None
        else f"core.hooksPath is {actual!r} (expected '.githooks')"
    )
    return DoctorCheck(
        "hooks-path",
        "fail",
        detail,
        fix="Run 'git config core.hooksPath .githooks' from the repository root.",
    )


def _check_protected_files(
    repo_root: Path,
    policy: Policy,
    state: TaskState | None,
    probes: DoctorProbes,
) -> DoctorCheck:
    matched, _unmatched = expand_protected_files(
        repo_root,
        get_protected_patterns(policy),
        extra_files=get_adapter_protected_paths(policy),
    )
    is_unlocked = state.unlocked if state is not None else False
    writable: list[str] = []
    readonly: list[str] = []
    for rel in matched:
        if is_file_writable(repo_root / rel, is_windows=probes.is_windows):
            writable.append(rel)
        else:
            readonly.append(rel)

    if not is_unlocked:
        if writable:
            return DoctorCheck(
                "protected-files",
                "fail",
                f"{len(writable)} of {len(matched)} protected file(s) writable while locked: {_preview_items(writable)}",
                fix="Run 'ai-guard lock' to re-apply read-only permissions to protected files.",
            )
        return DoctorCheck(
            "protected-files",
            "ok",
            f"{len(matched)} protected file(s) locked (read-only)",
        )

    if readonly:
        return DoctorCheck(
            "protected-files",
            "warn",
            f"repository is unlocked, but {len(readonly)} protected file(s) are still read-only: {_preview_items(readonly)}",
            fix="Run 'ai-guard unlock' to unlock all protected files, or 'ai-guard lock' after committing protected-file edits.",
        )
    return DoctorCheck(
        "protected-files",
        "warn",
        f"repository is currently unlocked ({len(matched)} protected file(s) writable)",
        fix="Run 'ai-guard lock' after finishing and committing protected-file edits.",
    )


def _check_filesystem(repo_root: Path, probes: DoctorProbes) -> tuple[DoctorCheck, ...]:
    warnings = detect_environment_warnings(
        probes.env_repo_path or repo_root,
        proc_version_path=probes.proc_version_path,
        proc_mounts_path=probes.proc_mounts_path,
        euid=probes.euid,
    )
    if not warnings:
        return (
            DoctorCheck(
                "filesystem",
                "ok",
                "permissions honored (non-root, no WSL drvfs metadata issue)",
            ),
        )

    checks: list[DoctorCheck] = []
    if WSL_METADATA_WARNING in warnings:
        checks.append(
            DoctorCheck(
                "filesystem",
                "warn",
                "WSL /mnt/ mount lacks 'metadata' option; chmod read-only locks may be ignored",
                fix='Add [automount] -> options = "metadata" to /etc/wsl.conf, then run \'wsl --shutdown\' (or move the repo to WSL ext4).',
            )
        )
    if ROOT_PERMISSION_WARNING in warnings:
        checks.append(
            DoctorCheck(
                "filesystem",
                "warn",
                "running as root (euid=0); root ignores OS read-only permissions",
                fix="Run development sessions as a non-root user so OS read-only locks take effect (pre-commit and CI floor still applies).",
            )
        )
    return tuple(checks)


def _check_adapter_drift(repo_root: Path, policy: Policy) -> DoctorCheck:
    drift = check_adapter_drift(repo_root, policy)
    if not drift:
        count = len(desired_adapter_files(policy))
        return DoctorCheck(
            "adapter-drift",
            "ok",
            f"generated adapter files in sync ({count} file(s))",
        )
    preview = _preview_items([f"{finding.path} ({finding.message})" for finding in drift])
    return DoctorCheck(
        "adapter-drift",
        "fail",
        f"{len(drift)} file(s) out of sync: {preview}",
        fix=DRIFT_FIX_HINT,
    )


def _check_harnesses(repo_root: Path, policy: Policy) -> tuple[DoctorCheck, ...]:
    harnesses: list[str] = []
    seen: set[str] = set()
    for name in policy.harnesses:
        if name not in seen:
            harnesses.append(name)
            seen.add(name)
    if not harnesses:
        harnesses.append("generic")

    checks: list[DoctorCheck] = []
    for name in harnesses:
        if name == "generic":
            checks.append(
                DoctorCheck(
                    "harness:generic",
                    "ok",
                    "floor only, no hook config required (active layers: L0, L1, L4-L6)",
                )
            )
            continue

        if name == "opencode":
            plugin_path = repo_root / _OPENCODE_PLUGIN_PATH
            fix_hint = f"Run 'ai-guard unlock && ai-guard adapters sync && ai-guard lock' to regenerate {_OPENCODE_PLUGIN_PATH}."
            if not plugin_path.is_file():
                checks.append(
                    DoctorCheck(
                        "harness:opencode",
                        "fail",
                        f"{_OPENCODE_PLUGIN_PATH} missing (active layers: L0, L1, L4-L6; L2 hooks inactive)",
                        fix=fix_hint,
                    )
                )
                continue
            try:
                content = plugin_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                content = None
            if content is not None and _OPENCODE_PLUGIN_MARKER in content:
                checks.append(
                    DoctorCheck(
                        "harness:opencode",
                        "ok",
                        f"{_OPENCODE_PLUGIN_PATH} present (active layers: L0-L6)",
                    )
                )
            else:
                checks.append(
                    DoctorCheck(
                        "harness:opencode",
                        "fail",
                        f"{_OPENCODE_PLUGIN_PATH} is unreadable or missing '{_OPENCODE_PLUGIN_MARKER}' delegation (L2 hooks inactive)",
                        fix=fix_hint,
                    )
                )
            continue

        spec = _HOOK_CONFIG_SPECS.get(name)
        if spec is None:  # pragma: no cover
            checks.append(
                DoctorCheck(
                    f"harness:{name}",
                    "ok",
                    "registered harness (active layers: L0, L1, L4-L6)",
                )
            )
            continue

        rel_cfg, required_key = spec
        cfg_path = repo_root / rel_cfg
        if not cfg_path.is_file():
            checks.append(
                DoctorCheck(
                    f"harness:{name}",
                    "fail",
                    f"{rel_cfg} missing (active layers: L0, L1, L4-L6; L2 hooks inactive)",
                    fix=f"Run 'ai-guard unlock && ai-guard adapters sync && ai-guard lock' to generate {rel_cfg}.",
                )
            )
            continue

        try:
            parsed = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            parsed = None

        if isinstance(parsed, dict) and required_key in parsed:
            if name == "cursor":
                version = parsed.get("version")
                if not (type(version) is int and version == 1):
                    checks.append(
                        DoctorCheck(
                            f"harness:{name}",
                            "fail",
                            f"{rel_cfg} is missing required 'version': 1 (L2 hooks inactive)",
                            fix=f"Run 'ai-guard unlock && ai-guard adapters sync && ai-guard lock' to regenerate {rel_cfg}.",
                        )
                    )
                    continue
            checks.append(
                DoctorCheck(
                    f"harness:{name}",
                    "ok",
                    f"{rel_cfg} present (active layers: L0-L6)",
                )
            )
        else:
            checks.append(
                DoctorCheck(
                    f"harness:{name}",
                    "fail",
                    f"{rel_cfg} is invalid JSON or missing {required_key!r} (L2 hooks inactive)",
                    fix=f"Run 'ai-guard unlock && ai-guard adapters sync && ai-guard lock' to regenerate {rel_cfg}.",
                )
            )

    for harness, check_name, detail, fix in _HARNESS_POLICY_WARNINGS:
        if harness in seen:
            checks.append(DoctorCheck(check_name, "warn", detail, fix=fix))
    return tuple(checks)


def _check_task_state(
    repo_root: Path,
    state: TaskState | None,
    state_error: StateError | None,
    probes: DoctorProbes,
) -> DoctorCheck:
    if state_error is not None:
        return DoctorCheck(
            "task-state",
            "fail",
            str(state_error),
            fix="Run 'ai-guard task done --abort' to reset corrupt task state to idle.",
        )

    assert state is not None
    if state.phase == "idle":
        return DoctorCheck("task-state", "ok", "readable (phase=idle)")

    if not state.base:
        return DoctorCheck(
            "task-state",
            "warn",
            f"active task ({state.task_id}, phase={state.phase}) has no base commit recorded",
            fix="Run 'ai-guard task done --abort' and restart the task with 'ai-guard task start'.",
        )

    is_ancestor_fn = is_ancestor if probes.is_ancestor is None else probes.is_ancestor
    try:
        descends = is_ancestor_fn(repo_root, state.base, "HEAD")
    except GitError as exc:
        return DoctorCheck(
            "task-state",
            "fail",
            f"unable to verify HEAD ancestry against base {state.base[:12]}: {exc}",
            fix="Ensure the repository has a valid HEAD commit, or run 'ai-guard task done --abort' to reset task state.",
        )

    if descends:
        return DoctorCheck(
            "task-state",
            "ok",
            f"phase={state.phase}, task={state.task_id}, HEAD descends from base {state.base[:12]}",
        )
    return DoctorCheck(
        "task-state",
        "warn",
        f"HEAD is not a descendant of task base {state.base[:12]} (phase={state.phase}, task={state.task_id})",
        fix=f"Switch back to a branch descending from {state.base[:12]}, or run 'ai-guard task done --abort' to reset task state.",
    )


def run_doctor(
    cwd: Path | None = None,
    *,
    ci: bool = False,
    engine_version: str | None = None,
    probes: DoctorProbes | None = None,
) -> DoctorResult:
    """Run local or CI environment and enforcement-layer diagnostics."""
    active_probes = DoctorProbes() if probes is None else probes
    start_dir = Path.cwd() if cwd is None else cwd
    ver = __version__ if engine_version is None else engine_version

    git_bin, git_check, uv_check = _check_tools(active_probes)
    if git_bin is None:
        return DoctorResult(ci=ci, checks=(git_check, uv_check))

    find_root_fn = find_repo_root if active_probes.find_repo_root is None else active_probes.find_repo_root
    try:
        repo_root = find_root_fn(start_dir)
    except GitError as exc:
        repo_check = DoctorCheck(
            "repo",
            "fail",
            str(exc),
            fix="Run 'ai-guard doctor' inside a git repository initialized with '.blueprint.json' (or run 'git init').",
        )
        return DoctorResult(ci=ci, checks=(repo_check, git_check, uv_check))

    engine_check, policy = _check_engine(repo_root, ver)
    checks: list[DoctorCheck] = [engine_check, git_check, uv_check]
    if policy is not None and "typescript" in policy.stacks:
        checks.extend(_check_typescript_stack(repo_root, active_probes, ci=ci))
    if policy is not None and "csharp" in policy.stacks:
        checks.extend(_check_csharp_stack(repo_root, active_probes, ci=ci))
    if policy is not None and "media" in policy.stacks and not ci:
        checks.extend(_check_media_stack(active_probes))

    if not ci:
        checks.append(_check_hooks_path(repo_root, active_probes))

        state: TaskState | None = None
        state_error: StateError | None = None
        try:
            state = load_state(repo_root)
        except StateError as exc:
            state_error = exc

        if policy is not None:
            checks.append(_check_protected_files(repo_root, policy, state, active_probes))
        checks.extend(_check_filesystem(repo_root, active_probes))

        if policy is not None:
            checks.append(_check_adapter_drift(repo_root, policy))
            checks.extend(_check_harnesses(repo_root, policy))

        checks.append(_check_task_state(repo_root, state, state_error, active_probes))
    elif policy is not None:
        checks.append(_check_adapter_drift(repo_root, policy))

    return DoctorResult(ci=ci, checks=tuple(checks))


def format_doctor_report(result: DoctorResult) -> str:
    """Format DoctorResult into `[ok|warn|fail]` lines with `fix:` hints and summary."""
    lines: list[str] = []
    ok_count = 0
    warn_count = 0
    fail_count = 0

    for check in result.checks:
        if check.status == "ok":
            ok_count += 1
        elif check.status == "warn":
            warn_count += 1
        else:
            fail_count += 1

        lines.append(f"[{check.status}] {check.name}: {check.detail}")
        if check.status in ("warn", "fail") and check.fix:
            lines.append(f"  fix: {check.fix}")

    lines.append(f"Summary: {ok_count} ok, {warn_count} warn, {fail_count} fail")
    return "\n".join(lines)
