"""Unit and live-fixture tests for ai_guard.adapters."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from ai_guard.adapters import (
    ADAPTER_REGISTRY,
    KNOWN_HARNESSES,
    enabled_owned_paths,
    get_adapter,
)
from ai_guard.adapters.antigravity import AntigravityAdapter
from ai_guard.adapters.base import GENERATED_MARKER, relativize_repo_path
from ai_guard.adapters.claude import ClaudeAdapter
from ai_guard.adapters.generic import GenericAdapter
from ai_guard.core.events import Decision, Event
from ai_guard.core.frontmatter import parse_frontmatter
from ai_guard.core.policy import Policy, parse_policy
from ai_guard.core.rules import evaluate_event
from ai_guard.core.state import TaskState, save_state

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


def _init_repo(root: Path) -> Path:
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
    (root / "src" / "demo").mkdir(parents=True, exist_ok=True)
    (root / "src" / "demo" / "app.py").write_text("def greet() -> str:\n    return 'a'\n", encoding="utf-8")
    (root / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")
    (root / ".blueprint.json").write_text("{}\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=root, capture_output=True, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=root, capture_output=True, check=True)
    return root


class AdapterRegistryAndBaseTests(unittest.TestCase):
    def test_registry_and_helpers(self) -> None:
        self.assertEqual(KNOWN_HARNESSES, frozenset({"generic", "claude", "antigravity"}))
        self.assertIsInstance(get_adapter("generic"), GenericAdapter)
        self.assertIsInstance(get_adapter("claude"), ClaudeAdapter)
        self.assertIsInstance(get_adapter("antigravity"), AntigravityAdapter)
        self.assertEqual(set(ADAPTER_REGISTRY), {"generic", "claude", "antigravity"})

        with self.assertRaises(KeyError):
            get_adapter("unknown")

        owned = enabled_owned_paths(["generic", "claude", "antigravity"])
        self.assertIn("CLAUDE.md", owned)
        self.assertIn(".claude/settings.json", owned)
        self.assertIn(".agents/hooks.json", owned)
        self.assertEqual(len(owned), len(set(owned)))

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


if __name__ == "__main__":
    unittest.main()
