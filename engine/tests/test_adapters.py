"""Unit and live-fixture tests for ai_guard.adapters."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ai_guard.adapters import (
    ADAPTER_REGISTRY,
    DRIFT_FIX_HINT,
    KNOWN_HARNESSES,
    check_adapter_drift,
    enabled_owned_paths,
    get_adapter,
    sync_adapters,
)
from ai_guard.adapters.antigravity import AntigravityAdapter
from ai_guard.adapters.base import GENERATED_MARKER, relativize_repo_path, resolve_repo_root
from ai_guard.adapters.claude import ClaudeAdapter
from ai_guard.adapters.codex import CodexAdapter
from ai_guard.adapters.cursor import CursorAdapter
from ai_guard.adapters.gemini_cli import GeminiCliAdapter
from ai_guard.adapters.generic import GenericAdapter
from ai_guard.adapters.opencode import OpenCodeAdapter
from ai_guard.core.ci import format_ci_result, run_ci
from ai_guard.core.events import Decision, Event
from ai_guard.core.frontmatter import parse_frontmatter
from ai_guard.core.guardrails import check_repo, format_findings, has_blocking_findings
from ai_guard.core.lock import get_lock_status, is_file_writable, lock_repo, unlock_repo
from ai_guard.core.policy import Policy, load_policy, parse_policy
from ai_guard.core.rules import evaluate_event
from ai_guard.core.state import TaskState, save_state, set_unlocked
from ai_guard.core.verify import format_staged_result, run_staged_pipeline

_FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


def _load_fixture(harness: str, name: str) -> dict[str, object]:
    path = _FIXTURES_DIR / harness / name
    return json.loads(path.read_text(encoding="utf-8"))


def _policy(harnesses: list[str] | None = None) -> Policy:
    return parse_policy(
        {
            "schema_version": 1,
            "engine": ">=0.1,<0.2",
            "engine_source": "git+https://github.com/OWNER/ai-dev-blueprint",
            "stacks": ["python"],
            "harnesses": harnesses if harnesses is not None else ["claude", "antigravity"],
            "protected_files": ["pyproject.toml", ".githooks/*", "docs/prompts/*"],
        }
    )


def _make_tree_writable(root: Path) -> None:
    for path in root.rglob("*"):
        if path.is_file() and not path.is_symlink():
            try:
                os.chmod(path, 0o644)
            except OSError:
                pass


def _write_blueprint_file(root: Path, harnesses: list[str] | None = None) -> Policy:
    data = {
        "schema_version": 1,
        "engine": ">=0.1,<0.2",
        "engine_source": "git+https://github.com/OWNER/ai-dev-blueprint",
        "stacks": ["python"],
        "harnesses": harnesses if harnesses is not None else ["claude", "antigravity"],
        "protected_files": ["pyproject.toml", ".githooks/*", "docs/prompts/*"],
    }
    (root / ".blueprint.json").write_text(json.dumps(data), encoding="utf-8")
    return load_policy(root)


def _init_repo(root: Path, *, set_hooks: bool = False) -> Path:
    subprocess.run(["git", "init"], cwd=root, capture_output=True, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=root,
        capture_output=True,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=root,
        capture_output=True,
        check=True,
    )
    subprocess.run(
        ["git", "config", "commit.gpgsign", "false"],
        cwd=root,
        capture_output=True,
        check=True,
    )
    if set_hooks:
        subprocess.run(
            ["git", "config", "core.hooksPath", ".githooks"],
            cwd=root,
            capture_output=True,
            check=True,
        )
    (root / "src" / "demo").mkdir(parents=True, exist_ok=True)
    (root / "src" / "demo" / "app.py").write_text("def greet() -> str:\n    return 'a'\n", encoding="utf-8")
    (root / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")
    _write_blueprint_file(root)
    subprocess.run(["git", "add", "-A"], cwd=root, capture_output=True, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=root, capture_output=True, check=True)
    return root


class AdapterRegistryAndBaseTests(unittest.TestCase):
    def test_registry_and_helpers(self) -> None:
        self.assertEqual(
            KNOWN_HARNESSES,
            frozenset(
                {
                    "generic",
                    "claude",
                    "antigravity",
                    "gemini_cli",
                    "codex",
                    "cursor",
                    "opencode",
                }
            ),
        )
        self.assertIsInstance(get_adapter("generic"), GenericAdapter)
        self.assertIsInstance(get_adapter("claude"), ClaudeAdapter)
        self.assertIsInstance(get_adapter("antigravity"), AntigravityAdapter)
        self.assertIsInstance(get_adapter("gemini_cli"), GeminiCliAdapter)
        self.assertIsInstance(get_adapter("codex"), CodexAdapter)
        self.assertIsInstance(get_adapter("cursor"), CursorAdapter)
        self.assertIsInstance(get_adapter("opencode"), OpenCodeAdapter)
        self.assertEqual(
            set(ADAPTER_REGISTRY),
            {
                "generic",
                "claude",
                "antigravity",
                "gemini_cli",
                "codex",
                "cursor",
                "opencode",
            },
        )

        with self.assertRaises(KeyError):
            get_adapter("unknown")

        owned = enabled_owned_paths(
            [
                "generic",
                "claude",
                "antigravity",
                "gemini_cli",
                "codex",
                "cursor",
                "opencode",
            ]
        )
        self.assertIn("CLAUDE.md", owned)
        self.assertIn(".claude/settings.json", owned)
        self.assertIn(".agents/hooks.json", owned)
        self.assertIn("GEMINI.md", owned)
        self.assertIn(".gemini/settings.json", owned)
        self.assertIn(".codex/hooks.json", owned)
        self.assertIn(".cursor/hooks.json", owned)
        self.assertIn(".opencode/plugins/ai-guard.js", owned)
        self.assertEqual(len(owned), len(set(owned)))

    def test_resolve_repo_root_fallbacks(self) -> None:
        self.assertEqual(
            resolve_repo_root(
                {
                    "cwd": " /repo/cwd ",
                    "workspacePaths": ["/repo/ag"],
                    "workspace_roots": ["/repo/cursor"],
                    "worktree": "/repo/wt",
                    "directory": "/repo/dir",
                }
            ),
            "/repo/cwd",
        )
        self.assertEqual(
            resolve_repo_root(
                {
                    "cwd": "   ",
                    "workspacePaths": ["", "/repo/ag"],
                    "workspace_roots": ["/repo/cursor"],
                    "worktree": "/repo/wt",
                    "directory": "/repo/dir",
                }
            ),
            "/repo/ag",
        )
        self.assertEqual(
            resolve_repo_root(
                {
                    "workspacePaths": ["   "],
                    "workspace_roots": [" ", "/repo/cursor"],
                    "worktree": "/repo/wt",
                    "directory": "/repo/dir",
                }
            ),
            "/repo/cursor",
        )
        self.assertEqual(
            resolve_repo_root(
                {
                    "workspace_roots": [],
                    "worktree": " /repo/wt ",
                    "directory": "/repo/dir",
                }
            ),
            "/repo/wt",
        )
        self.assertEqual(
            resolve_repo_root(
                {
                    "worktree": "",
                    "directory": " /repo/dir ",
                }
            ),
            "/repo/dir",
        )
        with mock.patch("ai_guard.adapters.base.os.getcwd", return_value="/proc/cwd"):
            self.assertEqual(resolve_repo_root({}), str(Path("/proc/cwd")))
            self.assertEqual(
                resolve_repo_root(
                    {
                        "workspacePaths": ["/repo/ag"],
                        "workspace_roots": ["/repo/cursor"],
                        "worktree": "/repo/wt",
                        "directory": "/repo/dir",
                    },
                    workspace_fallback=False,
                ),
                str(Path("/proc/cwd")),
            )

    def test_generic_adapter(self) -> None:
        adapter = GenericAdapter()
        policy = _policy(["generic"])
        self.assertEqual(adapter.owned_paths(), ())
        self.assertEqual(adapter.files(policy), {})
        self.assertIsNone(adapter.parse("PreToolUse", {"cwd": "/repo"}))
        self.assertEqual(adapter.render("PreEdit", Decision("deny", "x")), "")

    def test_relativize_repo_path_cross_platform(self) -> None:
        self.assertEqual(
            relativize_repo_path(r"D:\work\demo", r"d:\work\demo\src\demo\app.py"),
            "src/demo/app.py",
        )
        self.assertEqual(
            relativize_repo_path(r"d:\work\demo", r"D:\work\demo\pyproject.toml"),
            "pyproject.toml",
        )
        self.assertIsNone(relativize_repo_path(r"D:\work\demo", r"D:\work\demo2\a.py"))
        self.assertIsNone(relativize_repo_path(r"D:\work\demo", r"E:\work\demo\a.py"))
        self.assertEqual(
            relativize_repo_path("/work/demo", "/work/demo/src/app.py"),
            "src/app.py",
        )
        self.assertIsNone(relativize_repo_path("/work/demo", "/work/demo2/a.py"))
        self.assertIsNone(relativize_repo_path("/work/demo", "../outside.py"))
        self.assertEqual(relativize_repo_path("/work/demo", r".\src\app.py"), "src/app.py")

    def test_relativize_repo_path_resolves_windows_short_paths(self) -> None:
        def fake_realpath(raw: str) -> str:
            return raw.replace("RUNNER~1", "runneradmin")

        with (
            mock.patch("ai_guard.adapters.base.os.name", "nt"),
            mock.patch("ai_guard.adapters.base.os.path.realpath", side_effect=fake_realpath),
        ):
            self.assertEqual(
                relativize_repo_path(
                    r"C:\Users\runneradmin\AppData\Local\Temp\repo",
                    r"C:\Users\RUNNER~1\AppData\Local\Temp\repo\pyproject.toml",
                ),
                "pyproject.toml",
            )
            self.assertEqual(
                relativize_repo_path(
                    r"C:\Users\runneradmin\AppData\Local\Temp\repo",
                    r"C:\Users\RUNNER~1\AppData\Local\Temp\repo\src\new_mod\new_file.py",
                ),
                "src/new_mod/new_file.py",
            )
            self.assertIsNone(
                relativize_repo_path(
                    r"C:\Users\runneradmin\AppData\Local\Temp\repo",
                    r"C:\Users\RUNNER~1\AppData\Local\Temp\other\pyproject.toml",
                )
            )

        if os.name == "nt" and Path(r"C:\PROGRA~1").exists():
            self.assertEqual(
                relativize_repo_path(
                    r"C:\Program Files",
                    r"C:\PROGRA~1\nonexistent_dir\pyproject.toml",
                ),
                "nonexistent_dir/pyproject.toml",
            )


class ClaudeAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.adapter = ClaudeAdapter()
        self.policy = _policy(["claude"])

    def test_generated_files_snapshot_and_determinism(self) -> None:
        files_first = self.adapter.files(self.policy)
        files_second = self.adapter.files(self.policy)
        self.assertEqual(files_first, files_second)
        self.assertEqual(tuple(files_first.keys()), self.adapter.owned_paths())

        claude_md = files_first["CLAUDE.md"]
        self.assertTrue(claude_md.startswith(GENERATED_MARKER))
        self.assertIn("@AGENTS.md", claude_md)

        settings = json.loads(files_first[".claude/settings.json"])
        self.assertEqual(
            settings,
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Edit|MultiEdit|Write|NotebookEdit",
                            "hooks": [{"type": "command", "command": "ai-guard hook claude pre-edit"}],
                        },
                        {
                            "matcher": "Bash",
                            "hooks": [{"type": "command", "command": "ai-guard hook claude pre-shell"}],
                        },
                    ],
                    "PostToolUse": [
                        {
                            "matcher": "Edit|MultiEdit|Write|NotebookEdit",
                            "hooks": [{"type": "command", "command": "ai-guard hook claude post-edit"}],
                        }
                    ],
                    "Stop": [
                        {
                            "hooks": [{"type": "command", "command": "ai-guard hook claude stop"}],
                        }
                    ],
                }
            },
        )

        for skill in ("ai-kickoff", "ai-interview", "ai-review"):
            key = f".claude/skills/{skill}/SKILL.md"
            content = files_first[key]
            data, body = parse_frontmatter(content)
            self.assertEqual(data["name"], skill)
            self.assertTrue(data["description"])
            self.assertTrue(body.startswith(GENERATED_MARKER))
            self.assertIn("docs/prompts/", body)

    def test_parse_and_render_against_all_claude_fixtures(self) -> None:
        ev_write = self.adapter.parse("pre-edit", _load_fixture("claude", "pre-edit-write.json"))
        self.assertEqual(
            ev_write,
            Event(kind="PreEdit", repo_root=r"D:\work\demo", paths=("src/demo/app.py",)),
        )

        ev_edit = self.adapter.parse("pre-edit", _load_fixture("claude", "pre-edit-edit.json"))
        self.assertEqual(
            ev_edit,
            Event(kind="PreEdit", repo_root=r"D:\work\demo", paths=("src/demo/app.py",)),
        )

        ev_pyproj = self.adapter.parse("pre-edit", _load_fixture("claude", "pre-edit-pyproject.json"))
        self.assertEqual(
            ev_pyproj,
            Event(kind="PreEdit", repo_root=r"D:\work\demo", paths=("pyproject.toml",)),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_repo(Path(tmp))
            dec_pyproj = evaluate_event(
                Event(kind="PreEdit", repo_root=str(root), paths=ev_pyproj.paths),  # type: ignore[union-attr]
                self.policy,
            )
            rendered = json.loads(self.adapter.render("PreEdit", dec_pyproj))
            self.assertEqual(rendered["hookSpecificOutput"]["hookEventName"], "PreToolUse")
            self.assertEqual(rendered["hookSpecificOutput"]["permissionDecision"], "deny")
            self.assertIn("ai-guard unlock", rendered["hookSpecificOutput"]["permissionDecisionReason"])

        ev_post = self.adapter.parse("post-edit", _load_fixture("claude", "post-edit.json"))
        self.assertEqual(
            ev_post,
            Event(kind="PostEdit", repo_root=r"D:\work\demo", paths=("src/demo/app.py",)),
        )
        self.assertEqual(self.adapter.render("PostEdit", Decision("neutral")), "")
        post_block = json.loads(self.adapter.render("PostEdit", Decision("deny", "found # noqa\n  fix: remove")))
        self.assertEqual(post_block, {"decision": "block", "reason": "found # noqa\n  fix: remove"})

        ev_bash = self.adapter.parse("pre-shell", _load_fixture("claude", "pre-shell-bash.json"))
        self.assertEqual(
            ev_bash,
            Event(kind="PreShell", repo_root=r"D:\work\demo", command="echo ok"),
        )
        self.assertEqual(self.adapter.render("PreShell", evaluate_event(ev_bash, self.policy)), "")  # type: ignore[arg-type]

        cat_dec = evaluate_event(
            Event(kind="PreShell", repo_root=r"D:\work\demo", command="cat pyproject.toml"),
            self.policy,
        )
        self.assertEqual(self.adapter.render("PreShell", cat_dec), "")

        ev_unlock = self.adapter.parse("pre-shell", _load_fixture("claude", "pre-shell-unlock.json"))
        self.assertEqual(
            ev_unlock,
            Event(kind="PreShell", repo_root=r"D:\work\demo", command="ai-guard unlock"),
        )
        unlock_dec = evaluate_event(ev_unlock, self.policy)  # type: ignore[arg-type]
        unlock_out = json.loads(self.adapter.render("PreShell", unlock_dec))
        self.assertEqual(unlock_out["hookSpecificOutput"]["permissionDecision"], "ask")
        self.assertIn("human", unlock_out["hookSpecificOutput"]["permissionDecisionReason"].lower())

        stop_payload = _load_fixture("claude", "stop.json")
        ev_stop = self.adapter.parse("stop", stop_payload)
        self.assertEqual(
            ev_stop,
            Event(kind="Stop", repo_root=r"D:\work\demo", loop_guard=False),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_repo(Path(tmp))
            save_state(root, TaskState(phase="execute", task_id="t1", tier=1))
            stop_dec = evaluate_event(Event(kind="Stop", repo_root=str(root)), self.policy)
            stop_out = json.loads(self.adapter.render("Stop", stop_dec))
            self.assertEqual(stop_out["decision"], "block")
            self.assertIn("ai-guard verify", stop_out["reason"])

            loop_dec = evaluate_event(Event(kind="Stop", repo_root=str(root), loop_guard=True), self.policy, warn=lambda _: None)
            self.assertEqual(self.adapter.render("Stop", loop_dec), "")

        bg_payload = {**stop_payload, "background_tasks": [{"id": "bg1"}]}
        self.assertIsNone(self.adapter.parse("stop", bg_payload))

    def test_parse_multiedit_and_notebook_edit(self) -> None:
        multi = self.adapter.parse(
            "pre-edit",
            {
                "hook_event_name": "PreToolUse",
                "cwd": "/work/demo",
                "tool_name": "MultiEdit",
                "tool_input": {
                    "file_path": "/work/demo/src/a.py",
                    "edits": [{"file_path": "/work/demo/src/b.py"}],
                },
            },
        )
        self.assertEqual(
            multi,
            Event(kind="PreEdit", repo_root="/work/demo", paths=("src/a.py", "src/b.py")),
        )

        nb = self.adapter.parse(
            "pre-edit",
            {
                "hook_event_name": "PreToolUse",
                "cwd": "/work/demo",
                "tool_name": "NotebookEdit",
                "tool_input": {"notebook_path": "/work/demo/nb.ipynb"},
            },
        )
        self.assertEqual(
            nb,
            Event(kind="PreEdit", repo_root="/work/demo", paths=("nb.ipynb",)),
        )


class AntigravityAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.adapter = AntigravityAdapter()
        self.policy = _policy(["antigravity"])

    def test_generated_files_snapshot_and_parity_with_claude_skills(self) -> None:
        files_first = self.adapter.files(self.policy)
        files_second = self.adapter.files(self.policy)
        self.assertEqual(files_first, files_second)
        self.assertEqual(tuple(files_first.keys()), self.adapter.owned_paths())
        self.assertNotIn("AGENTS.md", files_first)

        hooks = json.loads(files_first[".agents/hooks.json"])
        self.assertEqual(
            hooks,
            {
                "ai-guard": {
                    "PreToolUse": [
                        {
                            "matcher": "write_file|edit_file|run_command",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "ai-guard hook antigravity pre-tool",
                                    "timeout": 10,
                                }
                            ],
                        }
                    ],
                    "PostToolUse": [
                        {
                            "matcher": "write_file|edit_file",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "ai-guard hook antigravity post-tool",
                                    "timeout": 10,
                                }
                            ],
                        }
                    ],
                    "Stop": [
                        {
                            "command": "ai-guard hook antigravity stop",
                            "timeout": 30,
                        }
                    ],
                }
            },
        )

        claude_files = ClaudeAdapter().files(self.policy)
        for skill in ("ai-kickoff", "ai-interview", "ai-review"):
            self.assertEqual(
                files_first[f".agents/skills/{skill}/SKILL.md"],
                claude_files[f".claude/skills/{skill}/SKILL.md"],
            )

    def test_parse_and_render_against_all_antigravity_fixtures(self) -> None:
        ev_write = self.adapter.parse("pre-tool", _load_fixture("antigravity", "pre-tool-write-file.json"))
        self.assertEqual(
            ev_write,
            Event(kind="PreEdit", repo_root=r"d:\work\demo", paths=("src/demo/app.py",)),
        )
        self.assertEqual(self.adapter.render("PreEdit", Decision("neutral")), "")

        ev_edit = self.adapter.parse("pre-tool", _load_fixture("antigravity", "pre-tool-edit-file.json"))
        self.assertEqual(
            ev_edit,
            Event(kind="PreEdit", repo_root=r"d:\work\demo", paths=("src/demo/app.py",)),
        )
        self.assertEqual(self.adapter.render("PreEdit", Decision("neutral")), "")

        ev_pyproj = self.adapter.parse("pre-tool", _load_fixture("antigravity", "pre-tool-edit-pyproject.json"))
        self.assertEqual(
            ev_pyproj,
            Event(kind="PreEdit", repo_root=r"d:\work\demo", paths=("pyproject.toml",)),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_repo(Path(tmp))
            dec_pyproj = evaluate_event(
                Event(kind="PreEdit", repo_root=str(root), paths=ev_pyproj.paths),  # type: ignore[union-attr]
                self.policy,
            )
            rendered = json.loads(self.adapter.render("PreEdit", dec_pyproj))
            self.assertEqual(rendered["decision"], "deny")
            self.assertIn("ai-guard unlock", rendered["reason"])

        ev_post = self.adapter.parse("post-tool", _load_fixture("antigravity", "post-tool-edit-file.json"))
        self.assertEqual(
            ev_post,
            Event(kind="PostEdit", repo_root=r"d:\work\demo", paths=("src/demo/app.py",)),
        )
        self.assertEqual(self.adapter.render("PostEdit", Decision("neutral")), "{}")
        self.assertEqual(self.adapter.render("PostEdit", Decision("deny", "ignored")), "{}")

        ev_run = self.adapter.parse("pre-tool", _load_fixture("antigravity", "pre-tool-run-command.json"))
        self.assertEqual(
            ev_run,
            Event(kind="PreShell", repo_root=r"d:\work\demo", command="echo ok"),
        )
        self.assertEqual(self.adapter.render("PreShell", evaluate_event(ev_run, self.policy)), "")  # type: ignore[arg-type]

        cat_dec = evaluate_event(
            Event(kind="PreShell", repo_root=r"d:\work\demo", command="cat pyproject.toml"),
            self.policy,
        )
        self.assertEqual(self.adapter.render("PreShell", cat_dec), "")

        ev_noverify = self.adapter.parse("pre-tool", _load_fixture("antigravity", "pre-tool-no-verify.json"))
        self.assertEqual(
            ev_noverify,
            Event(kind="PreShell", repo_root=r"d:\work\demo", command="git commit --no-verify -m x"),
        )
        nv_out = json.loads(self.adapter.render("PreShell", evaluate_event(ev_noverify, self.policy)))  # type: ignore[arg-type]
        self.assertEqual(nv_out["decision"], "deny")
        self.assertIn("ai-guard verify", nv_out["reason"])

        unlock_dec = evaluate_event(
            Event(kind="PreShell", repo_root=r"d:\work\demo", command="ai-guard unlock"),
            self.policy,
        )
        unlock_out = json.loads(self.adapter.render("PreShell", unlock_dec))
        self.assertEqual(unlock_out["decision"], "force_ask")
        self.assertIn("human", unlock_out["reason"].lower())

        ev_stop = self.adapter.parse("stop", _load_fixture("antigravity", "stop.json"))
        self.assertEqual(
            ev_stop,
            Event(kind="Stop", repo_root=r"d:\work\demo", loop_guard=False),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_repo(Path(tmp))
            save_state(root, TaskState(phase="execute", task_id="t1", tier=1))
            stop_dec = evaluate_event(Event(kind="Stop", repo_root=str(root)), self.policy)
            stop_out = json.loads(self.adapter.render("Stop", stop_dec))
            self.assertEqual(stop_out["decision"], "continue")
            self.assertIn("ai-guard verify", stop_out["reason"])

            loop_dec = evaluate_event(Event(kind="Stop", repo_root=str(root), loop_guard=True), self.policy, warn=lambda _: None)
            self.assertEqual(self.adapter.render("Stop", loop_dec), "{}")

        self.assertIsNone(self.adapter.parse("stop", _load_fixture("antigravity", "stop-not-idle.json")))
        self.assertIsNone(
            self.adapter.parse(
                "stop",
                {
                    "hookEventName": "Stop",
                    "cwd": r"d:\work\demo",
                    "fullyIdle": True,
                    "terminationReason": "USER_CANCELED",
                },
            )
        )

    def test_workspace_paths_fallback_and_unknown_tool(self) -> None:
        ev = self.adapter.parse(
            "pre-tool",
            {
                "hookEventName": "PreToolUse",
                "workspacePaths": [r"d:\work\demo"],
                "toolCall": {
                    "name": "edit_file",
                    "args": {"Path": r"D:\work\demo\src\demo\app.py"},
                },
            },
        )
        self.assertEqual(
            ev,
            Event(kind="PreEdit", repo_root=r"d:\work\demo", paths=("src/demo/app.py",)),
        )

        unknown = self.adapter.parse(
            "pre-tool",
            {
                "hookEventName": "PreToolUse",
                "cwd": r"d:\work\demo",
                "toolCall": {"name": "read_file", "args": {"Path": r"d:\work\demo\pyproject.toml"}},
            },
        )
        self.assertIsNone(unknown)


class GeminiCliAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.adapter = GeminiCliAdapter()
        self.policy = _policy(["gemini_cli"])

    def test_generated_files_snapshot_and_determinism(self) -> None:
        files_first = self.adapter.files(self.policy)
        files_second = self.adapter.files(self.policy)
        self.assertEqual(files_first, files_second)
        self.assertEqual(tuple(files_first.keys()), self.adapter.owned_paths())

        gemini_md = files_first["GEMINI.md"]
        self.assertTrue(gemini_md.startswith(GENERATED_MARKER))
        self.assertIn("@AGENTS.md", gemini_md)

        settings = json.loads(files_first[".gemini/settings.json"])
        self.assertEqual(
            settings,
            {
                "hooks": {
                    "BeforeTool": [
                        {
                            "matcher": "write_file|replace",
                            "hooks": [
                                {
                                    "name": "ai-guard-pre-edit",
                                    "type": "command",
                                    "command": "ai-guard hook gemini_cli pre-edit",
                                    "timeout": 10000,
                                }
                            ],
                        },
                        {
                            "matcher": "run_shell_command",
                            "hooks": [
                                {
                                    "name": "ai-guard-pre-shell",
                                    "type": "command",
                                    "command": "ai-guard hook gemini_cli pre-shell",
                                    "timeout": 10000,
                                }
                            ],
                        },
                    ],
                    "AfterTool": [
                        {
                            "matcher": "write_file|replace",
                            "hooks": [
                                {
                                    "name": "ai-guard-post-edit",
                                    "type": "command",
                                    "command": "ai-guard hook gemini_cli post-edit",
                                    "timeout": 10000,
                                }
                            ],
                        }
                    ],
                    "AfterAgent": [
                        {
                            "matcher": "*",
                            "hooks": [
                                {
                                    "name": "ai-guard-stop",
                                    "type": "command",
                                    "command": "ai-guard hook gemini_cli stop",
                                    "timeout": 30000,
                                }
                            ],
                        }
                    ],
                }
            },
        )

        claude_files = ClaudeAdapter().files(self.policy)
        for skill in ("ai-kickoff", "ai-interview", "ai-review"):
            self.assertEqual(
                files_first[f".gemini/skills/{skill}/SKILL.md"],
                claude_files[f".claude/skills/{skill}/SKILL.md"],
            )

    def test_parse_and_render_against_all_gemini_cli_fixtures(self) -> None:
        ev_write = self.adapter.parse("pre-edit", _load_fixture("gemini_cli", "before-tool-write.json"))
        self.assertEqual(
            ev_write,
            Event(kind="PreEdit", repo_root=r"D:\work\demo", paths=("src/demo/app.py",)),
        )
        self.assertEqual(self.adapter.render("PreEdit", Decision("neutral")), "{}")

        ev_replace = self.adapter.parse("pre-edit", _load_fixture("gemini_cli", "before-tool-replace.json"))
        self.assertEqual(
            ev_replace,
            Event(kind="PreEdit", repo_root=r"D:\work\demo", paths=("src/demo/app.py",)),
        )

        ev_pyproj = self.adapter.parse("pre-edit", _load_fixture("gemini_cli", "before-tool-pyproject.json"))
        self.assertEqual(
            ev_pyproj,
            Event(kind="PreEdit", repo_root=r"D:\work\demo", paths=("pyproject.toml",)),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_repo(Path(tmp))
            dec_pyproj = evaluate_event(
                Event(kind="PreEdit", repo_root=str(root), paths=ev_pyproj.paths),  # type: ignore[union-attr]
                self.policy,
            )
            rendered = json.loads(self.adapter.render("PreEdit", dec_pyproj))
            self.assertEqual(rendered["decision"], "deny")
            self.assertIn("ai-guard unlock", rendered["reason"])

        ev_shell = self.adapter.parse("pre-shell", _load_fixture("gemini_cli", "before-tool-shell.json"))
        self.assertEqual(
            ev_shell,
            Event(kind="PreShell", repo_root=r"D:\work\demo", command="cat pyproject.toml"),
        )
        self.assertEqual(
            self.adapter.render("PreShell", evaluate_event(ev_shell, self.policy)),  # type: ignore[arg-type]
            "{}",
        )

        ev_noverify = self.adapter.parse("pre-shell", _load_fixture("gemini_cli", "before-tool-no-verify.json"))
        self.assertEqual(
            ev_noverify,
            Event(kind="PreShell", repo_root=r"D:\work\demo", command="git commit --no-verify -m x"),
        )
        nv_out = json.loads(self.adapter.render("PreShell", evaluate_event(ev_noverify, self.policy)))  # type: ignore[arg-type]
        self.assertEqual(nv_out["decision"], "deny")
        self.assertIn("ai-guard verify", nv_out["reason"])

        ev_unlock = self.adapter.parse("pre-shell", _load_fixture("gemini_cli", "before-tool-unlock.json"))
        self.assertEqual(
            ev_unlock,
            Event(kind="PreShell", repo_root=r"D:\work\demo", command="ai-guard unlock"),
        )
        unlock_out = json.loads(self.adapter.render("PreShell", evaluate_event(ev_unlock, self.policy)))  # type: ignore[arg-type]
        self.assertEqual(unlock_out["decision"], "ask")
        self.assertIn("human", unlock_out["reason"].lower())

        ev_post = self.adapter.parse("post-edit", _load_fixture("gemini_cli", "after-tool-edit.json"))
        self.assertEqual(
            ev_post,
            Event(kind="PostEdit", repo_root=r"D:\work\demo", paths=("src/demo/app.py",)),
        )
        self.assertEqual(self.adapter.render("PostEdit", Decision("neutral")), "{}")
        self.assertEqual(
            json.loads(self.adapter.render("PostEdit", Decision("deny", "found # noqa\n  fix: remove"))),
            {"decision": "deny", "reason": "found # noqa\n  fix: remove"},
        )

        ev_stop = self.adapter.parse("stop", _load_fixture("gemini_cli", "after-agent.json"))
        self.assertEqual(
            ev_stop,
            Event(kind="Stop", repo_root=r"D:\work\demo", loop_guard=False),
        )
        ev_stop_loop = self.adapter.parse("stop", _load_fixture("gemini_cli", "after-agent-loop.json"))
        self.assertEqual(
            ev_stop_loop,
            Event(kind="Stop", repo_root=r"D:\work\demo", loop_guard=True),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_repo(Path(tmp))
            save_state(root, TaskState(phase="execute", task_id="t1", tier=1))
            stop_dec = evaluate_event(Event(kind="Stop", repo_root=str(root)), self.policy)
            stop_out = json.loads(self.adapter.render("Stop", stop_dec))
            self.assertEqual(stop_out["decision"], "deny")
            self.assertIn("ai-guard verify", stop_out["reason"])

            loop_dec = evaluate_event(
                Event(kind="Stop", repo_root=str(root), loop_guard=True),
                self.policy,
                warn=lambda _: None,
            )
            self.assertEqual(self.adapter.render("Stop", loop_dec), "{}")

    def test_parse_path_fallback_unknown_tool_and_non_relevant_events(self) -> None:
        ev = self.adapter.parse(
            "before-tool",
            {
                "hook_event_name": "BeforeTool",
                "cwd": "/work/demo",
                "tool_name": "write_file",
                "tool_input": {"path": "/work/demo/src/app.py"},
            },
        )
        self.assertEqual(
            ev,
            Event(kind="PreEdit", repo_root="/work/demo", paths=("src/app.py",)),
        )
        self.assertIsNone(
            self.adapter.parse(
                "pre-edit",
                {
                    "hook_event_name": "BeforeTool",
                    "cwd": "/work/demo",
                    "tool_name": "read_file",
                    "tool_input": {"file_path": "/work/demo/pyproject.toml"},
                },
            )
        )
        self.assertIsNone(
            self.adapter.parse(
                "post-edit",
                {
                    "hook_event_name": "AfterTool",
                    "cwd": "/work/demo",
                    "tool_name": "run_shell_command",
                    "tool_input": {"command": "echo ok"},
                },
            )
        )
        self.assertIsNone(
            self.adapter.parse(
                "session-start",
                {"hook_event_name": "SessionStart", "cwd": "/work/demo"},
            )
        )
        self.assertIsNone(self.adapter.parse("pre-edit", "not-a-dict"))  # type: ignore[arg-type]

    def test_sync_and_stale_cleanup_for_gemini_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root, set_hooks=True)
            gem_policy = _write_blueprint_file(root, harnesses=["gemini_cli"])
            synced = sync_adapters(root, gem_policy)
            self.assertTrue(synced.passed)
            self.assertEqual(set(synced.written), set(self.adapter.owned_paths()))
            self.assertEqual(check_adapter_drift(root, gem_policy), ())

            generic_policy = _write_blueprint_file(root, harnesses=["generic"])
            drift = check_adapter_drift(root, generic_policy)
            self.assertEqual({f.path for f in drift}, set(self.adapter.owned_paths()))
            self.assertTrue(all(f.hint == DRIFT_FIX_HINT for f in drift))

            cleaned = sync_adapters(root, generic_policy)
            self.assertTrue(cleaned.passed)
            self.assertEqual(set(cleaned.deleted), set(self.adapter.owned_paths()))
            self.assertFalse((root / "GEMINI.md").exists())
            self.assertFalse((root / ".gemini").exists())


class CodexAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.adapter = CodexAdapter()
        self.policy = _policy(["codex"])

    def test_generated_files_snapshot_and_determinism(self) -> None:
        files_first = self.adapter.files(self.policy)
        files_second = self.adapter.files(self.policy)
        self.assertEqual(files_first, files_second)
        self.assertEqual(tuple(files_first.keys()), self.adapter.owned_paths())
        self.assertNotIn("AGENTS.md", files_first)

        hooks = json.loads(files_first[".codex/hooks.json"])
        self.assertEqual(
            hooks,
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "apply_patch",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "ai-guard hook codex pre-edit",
                                    "timeout": 10,
                                }
                            ],
                        },
                        {
                            "matcher": "Bash",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "ai-guard hook codex pre-shell",
                                    "timeout": 10,
                                }
                            ],
                        },
                    ],
                    "PostToolUse": [
                        {
                            "matcher": "apply_patch",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "ai-guard hook codex post-edit",
                                    "timeout": 10,
                                }
                            ],
                        }
                    ],
                    "Stop": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "ai-guard hook codex stop",
                                    "timeout": 30,
                                }
                            ],
                        }
                    ],
                }
            },
        )

        ag_files = AntigravityAdapter().files(self.policy)
        for skill in ("ai-kickoff", "ai-interview", "ai-review"):
            self.assertEqual(
                files_first[f".agents/skills/{skill}/SKILL.md"],
                ag_files[f".agents/skills/{skill}/SKILL.md"],
            )

    def test_parse_and_render_against_all_codex_fixtures(self) -> None:
        ev_patch = self.adapter.parse("pre-edit", _load_fixture("codex", "pre-tool-apply-patch.json"))
        self.assertEqual(
            ev_patch,
            Event(kind="PreEdit", repo_root=r"D:\work\demo", paths=("src/demo/app.py",)),
        )
        self.assertEqual(self.adapter.render("PreEdit", Decision("neutral")), "")

        ev_pyproj = self.adapter.parse("pre-edit", _load_fixture("codex", "pre-tool-pyproject.json"))
        self.assertEqual(
            ev_pyproj,
            Event(kind="PreEdit", repo_root=r"D:\work\demo", paths=("pyproject.toml",)),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_repo(Path(tmp))
            dec_pyproj = evaluate_event(
                Event(kind="PreEdit", repo_root=str(root), paths=ev_pyproj.paths),  # type: ignore[union-attr]
                self.policy,
            )
            rendered = json.loads(self.adapter.render("PreEdit", dec_pyproj))
            self.assertEqual(
                rendered,
                {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": dec_pyproj.reason,
                    }
                },
            )
            self.assertIn("ai-guard unlock", rendered["hookSpecificOutput"]["permissionDecisionReason"])

        ev_bash = self.adapter.parse("pre-shell", _load_fixture("codex", "pre-tool-bash.json"))
        self.assertEqual(
            ev_bash,
            Event(kind="PreShell", repo_root=r"D:\work\demo", command="cat pyproject.toml"),
        )
        self.assertEqual(
            self.adapter.render("PreShell", evaluate_event(ev_bash, self.policy)),  # type: ignore[arg-type]
            "",
        )

        ev_noverify = self.adapter.parse("pre-shell", _load_fixture("codex", "pre-tool-no-verify.json"))
        self.assertEqual(
            ev_noverify,
            Event(kind="PreShell", repo_root=r"D:\work\demo", command="git commit --no-verify -m x"),
        )
        nv_out = json.loads(self.adapter.render("PreShell", evaluate_event(ev_noverify, self.policy)))  # type: ignore[arg-type]
        self.assertEqual(nv_out["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("ai-guard verify", nv_out["hookSpecificOutput"]["permissionDecisionReason"])

        ev_unlock = self.adapter.parse("pre-shell", _load_fixture("codex", "pre-tool-unlock.json"))
        self.assertEqual(
            ev_unlock,
            Event(kind="PreShell", repo_root=r"D:\work\demo", command="ai-guard unlock"),
        )
        unlock_out = json.loads(self.adapter.render("PreShell", evaluate_event(ev_unlock, self.policy)))  # type: ignore[arg-type]
        self.assertEqual(unlock_out["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn(
            "Run this human-only command directly in your own terminal.",
            unlock_out["hookSpecificOutput"]["permissionDecisionReason"],
        )

        ev_post = self.adapter.parse("post-edit", _load_fixture("codex", "post-tool-apply-patch.json"))
        self.assertEqual(
            ev_post,
            Event(kind="PostEdit", repo_root=r"D:\work\demo", paths=("src/demo/app.py",)),
        )
        self.assertEqual(self.adapter.render("PostEdit", Decision("neutral")), "")
        self.assertEqual(
            json.loads(self.adapter.render("PostEdit", Decision("deny", "found # noqa\n  fix: remove"))),
            {"decision": "block", "reason": "found # noqa\n  fix: remove"},
        )

        ev_stop = self.adapter.parse("stop", _load_fixture("codex", "stop.json"))
        self.assertEqual(
            ev_stop,
            Event(kind="Stop", repo_root=r"D:\work\demo", loop_guard=False),
        )
        ev_stop_loop = self.adapter.parse("stop", _load_fixture("codex", "stop-loop.json"))
        self.assertEqual(
            ev_stop_loop,
            Event(kind="Stop", repo_root=r"D:\work\demo", loop_guard=True),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_repo(Path(tmp))
            save_state(root, TaskState(phase="execute", task_id="t1", tier=1))
            stop_dec = evaluate_event(Event(kind="Stop", repo_root=str(root)), self.policy)
            stop_out = json.loads(self.adapter.render("Stop", stop_dec))
            self.assertEqual(stop_out["decision"], "block")
            self.assertIn("ai-guard verify", stop_out["reason"])

            loop_dec = evaluate_event(
                Event(kind="Stop", repo_root=str(root), loop_guard=True),
                self.policy,
                warn=lambda _: None,
            )
            self.assertEqual(self.adapter.render("Stop", loop_dec), "")

    def test_apply_patch_edge_cases_and_non_relevant_events(self) -> None:
        multi_patch = (
            "*** Begin Patch\n"
            "*** Add File: src/new.py\n"
            "+*** Update File: pyproject.toml\n"
            "+x = 1\n"
            "*** Delete File: src/old.py\n"
            "*** Update File: /work/demo/src/app.py\n"
            "*** Move to: pyproject.toml\n"
            "@@\n"
            "*** Update File: src/new.py\n"
            "*** Update File: ../outside.py\n"
            "*** End Patch\n"
        )
        ev_multi = self.adapter.parse(
            "pre-edit",
            {
                "hook_event_name": "PreToolUse",
                "cwd": "/work/demo",
                "tool_name": "apply_patch",
                "tool_input": {"input": multi_patch},
            },
        )
        self.assertEqual(
            ev_multi,
            Event(
                kind="PreEdit",
                repo_root="/work/demo",
                paths=("src/new.py", "src/old.py", "src/app.py", "pyproject.toml"),
            ),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_repo(Path(tmp))
            dec_rename = evaluate_event(
                Event(kind="PreEdit", repo_root=str(root), paths=ev_multi.paths),  # type: ignore[union-attr]
                self.policy,
            )
            self.assertEqual(dec_rename.action, "deny")
            self.assertIn("pyproject.toml", dec_rename.reason)

        ev_direct = self.adapter.parse(
            "pre-edit",
            {
                "hook_event_name": "PreToolUse",
                "cwd": "/work/demo",
                "tool_name": "apply_patch",
                "tool_input": {"file_path": "/work/demo/src/a.py", "path": "src/b.py"},
            },
        )
        self.assertEqual(
            ev_direct,
            Event(kind="PreEdit", repo_root="/work/demo", paths=("src/a.py", "src/b.py")),
        )

        ev_str_input = self.adapter.parse(
            "pre-edit",
            {
                "hook_event_name": "PreToolUse",
                "cwd": "/work/demo",
                "tool_name": "apply_patch",
                "tool_input": "*** Begin Patch\n*** Update File: src/str.py\n*** End Patch\n",
            },
        )
        self.assertEqual(
            ev_str_input,
            Event(kind="PreEdit", repo_root="/work/demo", paths=("src/str.py",)),
        )

        self.assertIsNone(
            self.adapter.parse(
                "pre-edit",
                {
                    "hook_event_name": "PreToolUse",
                    "cwd": "/work/demo",
                    "tool_name": "apply_patch",
                    "tool_input": {"patch": "not a valid patch\n*** Update File:   \n"},
                },
            )
        )
        self.assertIsNone(
            self.adapter.parse(
                "pre-edit",
                {
                    "hook_event_name": "PreToolUse",
                    "cwd": "/work/demo",
                    "tool_name": "read_file",
                    "tool_input": {"file_path": "/work/demo/pyproject.toml"},
                },
            )
        )
        self.assertIsNone(
            self.adapter.parse(
                "post-edit",
                {
                    "hook_event_name": "PostToolUse",
                    "cwd": "/work/demo",
                    "tool_name": "Bash",
                    "tool_input": {"command": "echo ok"},
                },
            )
        )
        self.assertIsNone(
            self.adapter.parse(
                "session-start",
                {"hook_event_name": "SessionStart", "cwd": "/work/demo"},
            )
        )
        self.assertIsNone(self.adapter.parse("pre-edit", "not-a-dict"))  # type: ignore[arg-type]

    def test_shared_agents_skills_ownership_matrix(self) -> None:
        skill_paths = [f".agents/skills/{name}/SKILL.md" for name in ("ai-kickoff", "ai-interview", "ai-review")]
        combined_owned = enabled_owned_paths(["antigravity", "codex"])
        self.assertEqual(len(combined_owned), len(set(combined_owned)))
        for sp in skill_paths:
            self.assertIn(sp, combined_owned)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root, set_hooks=True)

            # [antigravity, codex] -> writes both hook configs and shared .agents/skills/
            both = _write_blueprint_file(root, harnesses=["antigravity", "codex"])
            res_both = sync_adapters(root, both)
            self.assertTrue(res_both.passed)
            self.assertEqual(set(res_both.written), set(combined_owned))
            self.assertEqual(check_adapter_drift(root, both), ())

            # [antigravity] only -> removes .codex/hooks.json, retains .agents/skills/
            ag_only = _write_blueprint_file(root, harnesses=["antigravity"])
            drift_ag = check_adapter_drift(root, ag_only)
            self.assertEqual([f.path for f in drift_ag], [".codex/hooks.json"])
            self.assertEqual(drift_ag[0].hint, DRIFT_FIX_HINT)
            res_ag = sync_adapters(root, ag_only)
            self.assertTrue(res_ag.passed)
            self.assertEqual(res_ag.deleted, (".codex/hooks.json",))
            self.assertFalse((root / ".codex").exists())
            for sp in skill_paths:
                self.assertTrue((root / sp).is_file())
            self.assertEqual(check_adapter_drift(root, ag_only), ())

            # [codex] only -> removes .agents/hooks.json, writes .codex/hooks.json, retains .agents/skills/
            codex_only = _write_blueprint_file(root, harnesses=["codex"])
            drift_codex = check_adapter_drift(root, codex_only)
            self.assertEqual({f.path for f in drift_codex}, {".codex/hooks.json", ".agents/hooks.json"})
            self.assertTrue(all(f.hint == DRIFT_FIX_HINT for f in drift_codex))
            res_codex = sync_adapters(root, codex_only)
            self.assertTrue(res_codex.passed)
            self.assertEqual(res_codex.written, (".codex/hooks.json",))
            self.assertEqual(res_codex.deleted, (".agents/hooks.json",))
            self.assertFalse((root / ".agents" / "hooks.json").exists())
            for sp in skill_paths:
                self.assertTrue((root / sp).is_file())
            self.assertEqual(check_adapter_drift(root, codex_only), ())

            # Modified shared skill triggers drift with DRIFT_FIX_HINT
            skill_target = root / skill_paths[0]
            original_skill = skill_target.read_text(encoding="utf-8")
            skill_target.write_text(original_skill + "\nmanual\n", encoding="utf-8")
            drift_mod = check_adapter_drift(root, codex_only)
            self.assertEqual([f.path for f in drift_mod], [skill_paths[0]])
            self.assertEqual(drift_mod[0].hint, DRIFT_FIX_HINT)

            # [generic] -> deletes .codex/hooks.json AND shared .agents/skills/
            generic_only = _write_blueprint_file(root, harnesses=["generic"])
            drift_gen = check_adapter_drift(root, generic_only)
            self.assertEqual({f.path for f in drift_gen}, set(self.adapter.owned_paths()))
            self.assertTrue(all(f.hint == DRIFT_FIX_HINT for f in drift_gen))
            res_gen = sync_adapters(root, generic_only)
            self.assertTrue(res_gen.passed)
            self.assertEqual(set(res_gen.deleted), set(self.adapter.owned_paths()))
            self.assertFalse((root / ".codex").exists())
            self.assertFalse((root / ".agents").exists())
            self.assertEqual(check_adapter_drift(root, generic_only), ())


class CursorAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.adapter = CursorAdapter()
        self.policy = _policy(["cursor"])

    def test_generated_files_snapshot_and_determinism(self) -> None:
        files_first = self.adapter.files(self.policy)
        files_second = self.adapter.files(self.policy)
        self.assertEqual(files_first, files_second)
        self.assertEqual(tuple(files_first.keys()), self.adapter.owned_paths())
        self.assertNotIn("AGENTS.md", files_first)
        self.assertFalse(any(path.startswith(".cursor/rules/") for path in files_first))

        hooks = json.loads(files_first[".cursor/hooks.json"])
        self.assertEqual(
            hooks,
            {
                "version": 1,
                "hooks": {
                    "preToolUse": [
                        {
                            "matcher": "Write|StrReplace|Edit|MultiEdit|Delete",
                            "command": "ai-guard hook cursor pre-edit",
                            "failClosed": True,
                        }
                    ],
                    "beforeShellExecution": [
                        {
                            "command": "ai-guard hook cursor pre-shell",
                            "failClosed": True,
                        }
                    ],
                    "afterFileEdit": [
                        {
                            "command": "ai-guard hook cursor post-edit",
                        }
                    ],
                    "stop": [
                        {
                            "command": "ai-guard hook cursor stop",
                        }
                    ],
                },
            },
        )

        claude_files = ClaudeAdapter().files(self.policy)
        for skill in ("ai-kickoff", "ai-interview", "ai-review"):
            self.assertEqual(
                files_first[f".cursor/skills/{skill}/SKILL.md"],
                claude_files[f".claude/skills/{skill}/SKILL.md"],
            )

    def test_parse_and_render_against_all_cursor_fixtures(self) -> None:
        ev_write = self.adapter.parse("pre-edit", _load_fixture("cursor", "pre-tool-write.json"))
        self.assertEqual(
            ev_write,
            Event(kind="PreEdit", repo_root=r"D:\work\demo", paths=("src/demo/app.py",)),
        )
        self.assertEqual(self.adapter.render("PreEdit", Decision("neutral")), "{}")

        ev_replace = self.adapter.parse("pre-edit", _load_fixture("cursor", "pre-tool-str-replace.json"))
        self.assertEqual(
            ev_replace,
            Event(kind="PreEdit", repo_root=r"D:\work\demo", paths=("src/demo/app.py",)),
        )

        ev_pyproj = self.adapter.parse("pre-edit", _load_fixture("cursor", "pre-tool-pyproject.json"))
        self.assertEqual(
            ev_pyproj,
            Event(kind="PreEdit", repo_root=r"D:\work\demo", paths=("pyproject.toml",)),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_repo(Path(tmp))
            dec_pyproj = evaluate_event(
                Event(kind="PreEdit", repo_root=str(root), paths=ev_pyproj.paths),  # type: ignore[union-attr]
                self.policy,
            )
            rendered = json.loads(self.adapter.render("PreEdit", dec_pyproj))
            self.assertEqual(
                rendered,
                {
                    "permission": "deny",
                    "user_message": dec_pyproj.reason,
                    "agent_message": dec_pyproj.reason,
                },
            )
            self.assertIn("ai-guard unlock", rendered["agent_message"])

        ev_shell = self.adapter.parse("pre-shell", _load_fixture("cursor", "before-shell.json"))
        self.assertEqual(
            ev_shell,
            Event(kind="PreShell", repo_root=r"D:\work\demo", command="cat pyproject.toml"),
        )
        self.assertEqual(
            self.adapter.render("PreShell", evaluate_event(ev_shell, self.policy)),  # type: ignore[arg-type]
            "{}",
        )

        ev_noverify = self.adapter.parse("pre-shell", _load_fixture("cursor", "before-shell-no-verify.json"))
        self.assertEqual(
            ev_noverify,
            Event(kind="PreShell", repo_root=r"D:\work\demo", command="git commit --no-verify -m x"),
        )
        nv_out = json.loads(self.adapter.render("PreShell", evaluate_event(ev_noverify, self.policy)))  # type: ignore[arg-type]
        self.assertEqual(nv_out["permission"], "deny")
        self.assertIn("ai-guard verify", nv_out["user_message"])
        self.assertEqual(nv_out["user_message"], nv_out["agent_message"])

        ev_unlock = self.adapter.parse("pre-shell", _load_fixture("cursor", "before-shell-unlock.json"))
        self.assertEqual(
            ev_unlock,
            Event(kind="PreShell", repo_root=r"D:\work\demo", command="ai-guard unlock"),
        )
        unlock_out = json.loads(self.adapter.render("PreShell", evaluate_event(ev_unlock, self.policy)))  # type: ignore[arg-type]
        self.assertEqual(unlock_out["permission"], "ask")
        self.assertIn("human", unlock_out["user_message"].lower())
        self.assertEqual(unlock_out["user_message"], unlock_out["agent_message"])

        ev_post = self.adapter.parse("post-edit", _load_fixture("cursor", "after-file-edit.json"))
        self.assertEqual(
            ev_post,
            Event(kind="PostEdit", repo_root=r"D:\work\demo", paths=("src/demo/app.py",)),
        )
        self.assertEqual(self.adapter.render("PostEdit", Decision("neutral")), "{}")
        self.assertEqual(
            self.adapter.render("PostEdit", Decision("deny", "found # noqa\n  fix: remove")),
            "{}",
        )

        ev_stop = self.adapter.parse("stop", _load_fixture("cursor", "stop.json"))
        self.assertEqual(
            ev_stop,
            Event(kind="Stop", repo_root=r"D:\work\demo", loop_guard=False),
        )
        ev_stop_loop = self.adapter.parse("stop", _load_fixture("cursor", "stop-loop.json"))
        self.assertEqual(
            ev_stop_loop,
            Event(kind="Stop", repo_root=r"D:\work\demo", loop_guard=True),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_repo(Path(tmp))
            save_state(root, TaskState(phase="execute", task_id="t1", tier=1))
            stop_dec = evaluate_event(Event(kind="Stop", repo_root=str(root)), self.policy)
            stop_out = json.loads(self.adapter.render("Stop", stop_dec))
            self.assertEqual(stop_out, {"followup_message": stop_dec.reason})
            self.assertIn("ai-guard verify", stop_out["followup_message"])

            loop_dec = evaluate_event(
                Event(kind="Stop", repo_root=str(root), loop_guard=True),
                self.policy,
                warn=lambda _: None,
            )
            self.assertEqual(self.adapter.render("Stop", loop_dec), "{}")

    def test_workspace_roots_stop_status_loop_count_and_edge_cases(self) -> None:
        ev_case = self.adapter.parse(
            "pre-edit",
            {
                "hook_event_name": "preToolUse",
                "workspace_roots": [r"d:\work\demo"],
                "tool_name": "MultiEdit",
                "tool_input": {"path": r"D:\work\demo\src\demo\app.py"},
            },
        )
        self.assertEqual(
            ev_case,
            Event(kind="PreEdit", repo_root=r"d:\work\demo", paths=("src/demo/app.py",)),
        )

        ev_delete = self.adapter.parse(
            "pre-edit",
            {
                "hook_event_name": "preToolUse",
                "workspace_roots": ["/work/demo"],
                "tool_name": "Delete",
                "tool_input": {"file_path": "/work/demo/pyproject.toml"},
            },
        )
        self.assertEqual(
            ev_delete,
            Event(kind="PreEdit", repo_root="/work/demo", paths=("pyproject.toml",)),
        )

        ev_pre_shell_tool = self.adapter.parse(
            "pre-tool",
            {
                "hook_event_name": "preToolUse",
                "workspace_roots": ["/work/demo"],
                "tool_name": "Shell",
                "tool_input": {"command": "git commit --no-verify -m x"},
            },
        )
        self.assertEqual(
            ev_pre_shell_tool,
            Event(kind="PreShell", repo_root="/work/demo", command="git commit --no-verify -m x"),
        )

        ev_post_tool = self.adapter.parse(
            "post-edit",
            {
                "hook_event_name": "postToolUse",
                "workspace_roots": ["/work/demo"],
                "tool_name": "Edit",
                "tool_input": {"path": "/work/demo/src/app.py"},
            },
        )
        self.assertEqual(
            ev_post_tool,
            Event(kind="PostEdit", repo_root="/work/demo", paths=("src/app.py",)),
        )

        self.assertIsNone(
            self.adapter.parse(
                "post-edit",
                {
                    "hook_event_name": "postToolUse",
                    "workspace_roots": ["/work/demo"],
                    "tool_name": "Shell",
                    "tool_input": {"command": "echo ok"},
                },
            )
        )
        self.assertIsNone(
            self.adapter.parse(
                "pre-edit",
                {
                    "hook_event_name": "preToolUse",
                    "workspace_roots": ["/work/demo"],
                    "tool_name": "Read",
                    "tool_input": {"file_path": "/work/demo/pyproject.toml"},
                },
            )
        )
        self.assertIsNone(
            self.adapter.parse(
                "session-start",
                {"hook_event_name": "sessionStart", "workspace_roots": ["/work/demo"]},
            )
        )
        self.assertIsNone(
            self.adapter.parse(
                "stop",
                {"hook_event_name": "stop", "workspace_roots": ["/work/demo"], "status": "aborted", "loop_count": 0},
            )
        )
        self.assertIsNone(
            self.adapter.parse(
                "stop",
                {"hook_event_name": "stop", "workspace_roots": ["/work/demo"], "status": "error", "loop_count": 0},
            )
        )
        self.assertEqual(
            self.adapter.parse(
                "stop",
                {"hook_event_name": "stop", "workspace_roots": ["/work/demo"], "loop_count": 2},
            ),
            Event(kind="Stop", repo_root="/work/demo", loop_guard=True),
        )
        self.assertEqual(
            self.adapter.parse(
                "stop",
                {"hook_event_name": "stop", "workspace_roots": ["/work/demo"], "status": "completed", "loop_count": "bad"},
            ),
            Event(kind="Stop", repo_root="/work/demo", loop_guard=False),
        )
        self.assertIsNone(self.adapter.parse("pre-edit", "not-a-dict"))  # type: ignore[arg-type]

    def test_sync_and_stale_cleanup_for_cursor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root, set_hooks=True)
            cursor_policy = _write_blueprint_file(root, harnesses=["cursor"])
            synced = sync_adapters(root, cursor_policy)
            self.assertTrue(synced.passed)
            self.assertEqual(set(synced.written), set(self.adapter.owned_paths()))
            self.assertEqual(check_adapter_drift(root, cursor_policy), ())

            generic_policy = _write_blueprint_file(root, harnesses=["generic"])
            drift = check_adapter_drift(root, generic_policy)
            self.assertEqual({f.path for f in drift}, set(self.adapter.owned_paths()))
            self.assertTrue(all(f.hint == DRIFT_FIX_HINT for f in drift))

            cleaned = sync_adapters(root, generic_policy)
            self.assertTrue(cleaned.passed)
            self.assertEqual(set(cleaned.deleted), set(self.adapter.owned_paths()))
            self.assertFalse((root / ".cursor").exists())


class OpenCodeAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.adapter = OpenCodeAdapter()
        self.policy = _policy(["opencode"])

    def test_generated_files_snapshot_and_determinism(self) -> None:
        files_first = self.adapter.files(self.policy)
        files_second = self.adapter.files(self.policy)
        self.assertEqual(files_first, files_second)
        self.assertEqual(tuple(files_first.keys()), self.adapter.owned_paths())
        self.assertNotIn("AGENTS.md", files_first)
        self.assertNotIn("opencode.json", files_first)

        plugin_js = files_first[".opencode/plugins/ai-guard.js"]
        self.assertTrue(
            plugin_js.startswith("// generated by ai-guard adapters sync; do not edit\n")
        )
        for token in (
            "ai-guard hook opencode",
            "node:child_process",
            "tool.execute.before",
            "tool.execute.after",
            "session.idle",
            "continuedSessions",
            "client?.session?.prompt",
        ):
            self.assertIn(token, plugin_js)

        claude_files = ClaudeAdapter().files(self.policy)
        for skill in ("ai-kickoff", "ai-interview", "ai-review"):
            self.assertEqual(
                files_first[f".opencode/skills/{skill}/SKILL.md"],
                claude_files[f".claude/skills/{skill}/SKILL.md"],
            )

    def test_parse_and_render_against_all_opencode_fixtures(self) -> None:
        ev_write = self.adapter.parse("pre-tool", _load_fixture("opencode", "before-write.json"))
        self.assertEqual(
            ev_write,
            Event(kind="PreEdit", repo_root=r"D:\work\demo", paths=("src/demo/app.py",)),
        )
        self.assertEqual(self.adapter.render("PreEdit", Decision("neutral")), "")

        ev_edit = self.adapter.parse("pre-tool", _load_fixture("opencode", "before-edit.json"))
        self.assertEqual(
            ev_edit,
            Event(kind="PreEdit", repo_root=r"D:\work\demo", paths=("src/demo/app.py",)),
        )

        ev_pyproj = self.adapter.parse(
            "pre-tool", _load_fixture("opencode", "before-pyproject.json")
        )
        self.assertEqual(
            ev_pyproj,
            Event(kind="PreEdit", repo_root=r"D:\work\demo", paths=("pyproject.toml",)),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_repo(Path(tmp))
            dec_pyproj = evaluate_event(
                Event(kind="PreEdit", repo_root=str(root), paths=ev_pyproj.paths),  # type: ignore[union-attr]
                self.policy,
            )
            rendered = json.loads(self.adapter.render("PreEdit", dec_pyproj))
            self.assertEqual(rendered, {"action": "deny", "reason": dec_pyproj.reason})
            self.assertIn("ai-guard unlock", rendered["reason"])

        ev_bash = self.adapter.parse("pre-tool", _load_fixture("opencode", "before-bash.json"))
        self.assertEqual(
            ev_bash,
            Event(kind="PreShell", repo_root=r"D:\work\demo", command="cat pyproject.toml"),
        )
        self.assertEqual(
            self.adapter.render("PreShell", evaluate_event(ev_bash, self.policy)),  # type: ignore[arg-type]
            "",
        )

        ev_noverify = self.adapter.parse(
            "pre-tool", _load_fixture("opencode", "before-no-verify.json")
        )
        self.assertEqual(
            ev_noverify,
            Event(kind="PreShell", repo_root=r"D:\work\demo", command="git commit --no-verify -m x"),
        )
        nv_out = json.loads(self.adapter.render("PreShell", evaluate_event(ev_noverify, self.policy)))  # type: ignore[arg-type]
        self.assertEqual(nv_out["action"], "deny")
        self.assertIn("ai-guard verify", nv_out["reason"])

        ev_unlock = self.adapter.parse(
            "pre-tool", _load_fixture("opencode", "before-unlock.json")
        )
        self.assertEqual(
            ev_unlock,
            Event(kind="PreShell", repo_root=r"D:\work\demo", command="ai-guard unlock"),
        )
        unlock_out = json.loads(self.adapter.render("PreShell", evaluate_event(ev_unlock, self.policy)))  # type: ignore[arg-type]
        self.assertEqual(unlock_out["action"], "deny")
        self.assertIn("Run this human-only command directly in your own terminal.", unlock_out["reason"])

        ev_post = self.adapter.parse("post-tool", _load_fixture("opencode", "after-edit.json"))
        self.assertEqual(
            ev_post,
            Event(kind="PostEdit", repo_root=r"D:\work\demo", paths=("src/demo/app.py",)),
        )
        self.assertEqual(self.adapter.render("PostEdit", Decision("neutral")), "")
        self.assertEqual(
            json.loads(self.adapter.render("PostEdit", Decision("deny", "found # noqa\n  fix: remove"))),
            {"action": "deny", "reason": "found # noqa\n  fix: remove"},
        )

        ev_stop = self.adapter.parse("stop", _load_fixture("opencode", "session-idle.json"))
        self.assertEqual(
            ev_stop,
            Event(kind="Stop", repo_root=r"D:\work\demo", loop_guard=False),
        )
        ev_stop_loop = self.adapter.parse(
            "stop", _load_fixture("opencode", "session-idle-loop.json")
        )
        self.assertEqual(
            ev_stop_loop,
            Event(kind="Stop", repo_root=r"D:\work\demo", loop_guard=True),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_repo(Path(tmp))
            save_state(root, TaskState(phase="execute", task_id="t1", tier=1))
            stop_dec = evaluate_event(Event(kind="Stop", repo_root=str(root)), self.policy)
            stop_out = json.loads(self.adapter.render("Stop", stop_dec))
            self.assertEqual(stop_out, {"action": "deny", "reason": stop_dec.reason})
            self.assertIn("ai-guard verify", stop_out["reason"])

            loop_dec = evaluate_event(
                Event(kind="Stop", repo_root=str(root), loop_guard=True),
                self.policy,
                warn=lambda _: None,
            )
            self.assertEqual(self.adapter.render("Stop", loop_dec), "")

    def test_patch_multiedit_worktree_and_edge_cases(self) -> None:
        ev_dir_case = self.adapter.parse(
            "pre-tool",
            {
                "hook_event_name": "tool.execute.before",
                "directory": r"d:\work\demo",
                "tool": "write",
                "args": {"filePath": r"D:\work\demo\src\demo\app.py"},
            },
        )
        self.assertEqual(
            ev_dir_case,
            Event(kind="PreEdit", repo_root=r"d:\work\demo", paths=("src/demo/app.py",)),
        )

        patch_text = "\n".join(
            [
                "*** Begin Patch",
                "*** Update File: src/a.py",
                "*** Add File: src/b.py",
                "*** Delete File: pyproject.toml",
                "*** Update File: src/old.py",
                "*** Move to: src/new.py",
                "*** End Patch",
            ]
        )
        ev_patch = self.adapter.parse(
            "pre-tool",
            {
                "hook_event_name": "tool.execute.before",
                "worktree": "/work/demo",
                "tool": "apply_patch",
                "args": {"patchText": patch_text},
            },
        )
        self.assertEqual(
            ev_patch,
            Event(
                kind="PreEdit",
                repo_root="/work/demo",
                paths=("src/a.py", "src/b.py", "pyproject.toml", "src/old.py", "src/new.py"),
            ),
        )

        unified_diff = "\n".join(
            [
                "--- a/src/a.py\t2026-01-01 00:00:00",
                "+++ b/src/a.py\t2026-01-01 00:00:01",
                "--- a/src/removed.py",
                "+++ /dev/null",
                "+++ b/pyproject.toml",
            ]
        )
        ev_unified = self.adapter.parse(
            "post-tool",
            {
                "hook_event_name": "tool.execute.after",
                "worktree": "/work/demo",
                "tool": "patch",
                "args": {"patch": unified_diff},
            },
        )
        self.assertEqual(
            ev_unified,
            Event(
                kind="PostEdit",
                repo_root="/work/demo",
                paths=("src/a.py", "pyproject.toml"),
            ),
        )

        ev_multi = self.adapter.parse(
            "pre-tool",
            {
                "hook_event_name": "tool.execute.before",
                "worktree": "/work/demo",
                "tool": "multiedit",
                "args": {
                    "files": [
                        "/work/demo/src/a.py",
                        {"filePath": "/work/demo/src/b.py"},
                        {"file_path": "/work/demo/src/a.py"},
                        {"path": "/work/demo/pyproject.toml"},
                    ]
                },
            },
        )
        self.assertEqual(
            ev_multi,
            Event(
                kind="PreEdit",
                repo_root="/work/demo",
                paths=("src/a.py", "src/b.py", "pyproject.toml"),
            ),
        )

        self.assertIsNone(
            self.adapter.parse(
                "pre-tool",
                {
                    "hook_event_name": "tool.execute.before",
                    "worktree": "/work/demo",
                    "tool": "patch",
                    "args": {"patchText": "not a valid patch"},
                },
            )
        )
        self.assertIsNone(
            self.adapter.parse(
                "post-tool",
                {
                    "hook_event_name": "tool.execute.after",
                    "worktree": "/work/demo",
                    "tool": "bash",
                    "args": {"command": "echo ok"},
                },
            )
        )
        for unknown_tool in ("read", "glob"):
            self.assertIsNone(
                self.adapter.parse(
                    "pre-tool",
                    {
                        "hook_event_name": "tool.execute.before",
                        "worktree": "/work/demo",
                        "tool": unknown_tool,
                        "args": {"filePath": "/work/demo/pyproject.toml"},
                    },
                )
            )
        self.assertIsNone(self.adapter.parse("pre-tool", "not-a-dict"))  # type: ignore[arg-type]

    def test_sync_and_stale_cleanup_for_opencode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root, set_hooks=True)
            user_cfg = root / "opencode.json"
            user_cfg.write_text('{"permission": {"bash": "ask"}}\n', encoding="utf-8")

            opencode_policy = _write_blueprint_file(root, harnesses=["opencode"])
            synced = sync_adapters(root, opencode_policy)
            self.assertTrue(synced.passed)
            self.assertEqual(set(synced.written), set(self.adapter.owned_paths()))
            self.assertEqual(check_adapter_drift(root, opencode_policy), ())
            self.assertEqual(user_cfg.read_text(encoding="utf-8"), '{"permission": {"bash": "ask"}}\n')

            generic_policy = _write_blueprint_file(root, harnesses=["generic"])
            drift = check_adapter_drift(root, generic_policy)
            self.assertEqual({f.path for f in drift}, set(self.adapter.owned_paths()))
            self.assertTrue(all(f.hint == DRIFT_FIX_HINT for f in drift))

            cleaned = sync_adapters(root, generic_policy)
            self.assertTrue(cleaned.passed)
            self.assertEqual(set(cleaned.deleted), set(self.adapter.owned_paths()))
            self.assertFalse((root / ".opencode").exists())
            self.assertEqual(user_cfg.read_text(encoding="utf-8"), '{"permission": {"bash": "ask"}}\n')


class AdapterSyncDriftAndProtectionTests(unittest.TestCase):
    def test_sync_idempotence_drift_and_newline_normalization(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root, set_hooks=True)
            policy = load_policy(root)

            missing = check_adapter_drift(root, policy)
            self.assertTrue(has_blocking_findings(missing))
            self.assertIn("CLAUDE.md", {f.path for f in missing})
            self.assertTrue(all(f.hint == DRIFT_FIX_HINT for f in missing))

            first = sync_adapters(root, policy)
            self.assertTrue(first.passed)
            self.assertEqual(len(first.written), 9)
            self.assertEqual(first.unchanged, ())
            self.assertEqual(first.deleted, ())
            self.assertEqual(check_adapter_drift(root, policy), ())

            second = sync_adapters(root, policy)
            self.assertTrue(second.passed)
            self.assertEqual(second.written, ())
            self.assertEqual(len(second.unchanged), 9)

            # CRLF in generated file is tolerated by newline-normalized --check
            claude_md = root / "CLAUDE.md"
            lf_content = claude_md.read_text(encoding="utf-8")
            claude_md.write_bytes(lf_content.replace("\n", "\r\n").encode("utf-8"))
            self.assertEqual(check_adapter_drift(root, policy), ())

            # Manual edit triggers drift with actionable fix hint
            claude_md.write_text(lf_content + "\nmanual edit\n", encoding="utf-8")
            drifted = check_adapter_drift(root, policy)
            self.assertEqual([f.path for f in drifted], ["CLAUDE.md"])
            rendered = format_findings(drifted)
            self.assertIn("CLAUDE.md", rendered)
            self.assertIn("fix: run 'ai-guard unlock && ai-guard adapters sync && ai-guard lock'", rendered)

    def test_sync_deletes_stale_files_and_prunes_empty_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root, set_hooks=True)
            both_policy = load_policy(root)
            self.assertTrue(sync_adapters(root, both_policy).passed)
            self.assertTrue((root / "CLAUDE.md").is_file())
            self.assertTrue((root / ".claude" / "settings.json").is_file())
            self.assertTrue((root / ".agents" / "hooks.json").is_file())

            antigravity_only = _write_blueprint_file(root, harnesses=["antigravity"])
            drift = check_adapter_drift(root, antigravity_only)
            self.assertEqual(
                {f.path for f in drift},
                set(ClaudeAdapter().owned_paths()),
            )
            self.assertTrue(all("stale" in f.message for f in drift))

            synced = sync_adapters(root, antigravity_only)
            self.assertTrue(synced.passed)
            self.assertEqual(set(synced.deleted), set(ClaudeAdapter().owned_paths()))
            self.assertFalse((root / "CLAUDE.md").exists())
            self.assertFalse((root / ".claude").exists())
            self.assertTrue((root / ".agents" / "hooks.json").is_file())
            self.assertEqual(check_adapter_drift(root, antigravity_only), ())

    def test_sync_refuses_readonly_targets_and_stale_files_without_partial_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            try:
                _init_repo(root, set_hooks=True)
                policy = load_policy(root)
                self.assertTrue(sync_adapters(root, policy).passed)
                lock_res = lock_repo(root, policy)
                self.assertIn("CLAUDE.md", lock_res.locked_files)
                self.assertIn(".agents/hooks.json", lock_res.locked_files)

                # Tamper-free status check before sync failure
                res = sync_adapters(root, policy)
                self.assertFalse(res.passed)
                self.assertEqual(res.written, ())
                self.assertTrue(
                    any("CLAUDE.md is read-only; run 'ai-guard unlock'" in err for err in res.errors)
                )

                # Removing claude while CLAUDE.md is locked must also refuse before deleting anything
                os.chmod(root / ".blueprint.json", stat.S_IREAD | stat.S_IWRITE)
                ag_only = _write_blueprint_file(root, harnesses=["antigravity"])
                stale_res = sync_adapters(root, ag_only)
                self.assertFalse(stale_res.passed)
                self.assertEqual(stale_res.deleted, ())
                self.assertTrue((root / "CLAUDE.md").is_file())
                self.assertTrue((root / ".claude" / "settings.json").is_file())
                self.assertTrue(
                    any("CLAUDE.md is read-only; run 'ai-guard unlock'" in err for err in stale_res.errors)
                )
            finally:
                _make_tree_writable(root)

    def test_protected_set_and_lock_cover_enabled_adapter_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            try:
                _init_repo(root, set_hooks=True)
                policy = load_policy(root)
                # Before sync: missing adapter files must NOT pollute unmatched_patterns
                pre_status = get_lock_status(root, policy)
                self.assertEqual(
                    pre_status.unmatched_patterns,
                    (".githooks/*", "docs/prompts/*"),
                )

                self.assertTrue(sync_adapters(root, policy).passed)
                subprocess.run(["git", "add", "-A"], cwd=root, capture_output=True, check=True)
                subprocess.run(["git", "commit", "-m", "add adapters"], cwd=root, capture_output=True, check=True)

                lock_res = lock_repo(root, policy)
                self.assertEqual(lock_res.unmatched_patterns, (".githooks/*", "docs/prompts/*"))
                for owned in enabled_owned_paths(policy.harnesses):
                    self.assertIn(owned, lock_res.locked_files)
                    self.assertFalse(is_file_writable(root / owned))

                status = get_lock_status(root, policy)
                status_paths = {item.path: item for item in status.files}
                self.assertIn("CLAUDE.md", status_paths)
                self.assertFalse(status_paths["CLAUDE.md"].writable)
                self.assertFalse(status_paths["CLAUDE.md"].expected_writable)

                # Editing a synced adapter file while locked fails working and staged checks
                os.chmod(root / "CLAUDE.md", stat.S_IREAD | stat.S_IWRITE)
                (root / "CLAUDE.md").write_text("edited\n", encoding="utf-8")
                working = check_repo(root, policy, mode="working")
                self.assertEqual(
                    [(f.path, f.rule, f.message) for f in working],
                    [("CLAUDE.md", "protected", "modified while locked")],
                )

                subprocess.run(["git", "add", "CLAUDE.md"], cwd=root, capture_output=True, check=True)
                staged = check_repo(root, policy, mode="staged")
                self.assertEqual(
                    [(f.path, f.rule, f.message) for f in staged],
                    [("CLAUDE.md", "protected", "modified while locked")],
                )

                # Unlock allows protected edit and makes adapter files writable again
                unlock_res = unlock_repo(root, policy)
                self.assertIn("CLAUDE.md", unlock_res.unlocked_files)
                self.assertTrue(is_file_writable(root / "CLAUDE.md"))
                self.assertEqual(check_repo(root, policy, mode="staged"), ())

                subprocess.run(["git", "commit", "-m", "edit claude"], cwd=root, capture_output=True, check=True)
                set_unlocked(root, False)
                range_findings = check_repo(root, policy, mode="range", diff_range="HEAD~1...HEAD")
                self.assertFalse(has_blocking_findings(range_findings))
                self.assertEqual(
                    [(f.path, f.rule, f.notice) for f in range_findings],
                    [("CLAUDE.md", "protected", True)],
                )
            finally:
                _make_tree_writable(root)

    def test_staged_and_ci_pipelines_wire_default_adapter_drift_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            try:
                _init_repo(root, set_hooks=True)
                policy = load_policy(root)
                self.assertTrue(sync_adapters(root, policy).passed)
                subprocess.run(["git", "add", "-A"], cwd=root, capture_output=True, check=True)
                subprocess.run(["git", "commit", "-m", "add adapters"], cwd=root, capture_output=True, check=True)
                base_sha = subprocess.run(
                    ["git", "rev-parse", "HEAD"],
                    cwd=root,
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout.strip()

                # Unlock and commit a manual drift to CLAUDE.md -> both staged and ci fail on [adapter-drift]
                set_unlocked(root, True)
                (root / "CLAUDE.md").write_text("drifted\n", encoding="utf-8")
                subprocess.run(["git", "add", "CLAUDE.md"], cwd=root, capture_output=True, check=True)

                runner_calls = 0

                def spy_runner(_argv: object, _cwd: Path) -> tuple[int, str]:
                    nonlocal runner_calls
                    runner_calls += 1
                    return 0, "ok"

                staged_fail = run_staged_pipeline(root, policy, runner=spy_runner)
                self.assertFalse(staged_fail.passed)
                self.assertIsNone(staged_fail.stack_result)
                self.assertEqual(runner_calls, 0)
                staged_out = format_staged_result(staged_fail)
                self.assertIn("[adapter-drift]", staged_out)
                self.assertIn("fix: run 'ai-guard unlock && ai-guard adapters sync && ai-guard lock'", staged_out)

                subprocess.run(["git", "commit", "-m", "drifted commit"], cwd=root, capture_output=True, check=True)
                ci_fail = run_ci(root, policy, base=base_sha, runner=spy_runner)
                self.assertFalse(ci_fail.passed)
                ci_out = format_ci_result(ci_fail)
                self.assertIn("[adapter-drift]", ci_out)
                self.assertIn("fix: run 'ai-guard unlock && ai-guard adapters sync && ai-guard lock'", ci_out)

                # Re-sync and commit -> staged and ci both pass
                self.assertTrue(sync_adapters(root, policy).passed)
                subprocess.run(["git", "add", "CLAUDE.md"], cwd=root, capture_output=True, check=True)
                staged_ok = run_staged_pipeline(root, policy, runner=spy_runner)
                self.assertTrue(staged_ok.passed)
                subprocess.run(["git", "commit", "-m", "re-sync"], cwd=root, capture_output=True, check=True)
                ci_ok = run_ci(root, policy, base=base_sha, runner=spy_runner)
                self.assertTrue(ci_ok.passed)
            finally:
                _make_tree_writable(root)


if __name__ == "__main__":
    unittest.main()
