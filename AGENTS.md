# AGENTS.md — ai-dev-blueprint (blueprint development)

This file governs work on the blueprint repo itself. It is not `template/AGENTS.md`, which ships to generated projects.

## Session protocol

The project runs as one task per session. The human starts a new session after each task.

**Start of session — read in this order, nothing else first:**

1. `docs/PLAN.md` → section **Progress**: the current stage, the next task, and the handoff notes from the last session.
2. The spec(s) listed for the next task in `docs/specs/`. Work only from specs with `status: APPROVED`. If the next task's spec is `DRAFT`, stop and ask the human to review it.
3. `docs/ARCHITECTURE.md` only for the sections the task needs.
4. Project memory: run `pjm brief` from the repo root. The projectmem MCP server in this harness is pinned to another project; record events with the `pjm` CLI (`pjm decision`, `pjm note`, `pjm log`, `pjm attempt`, `pjm fix`), not through MCP.

**During the session:** do only the next task. If the spec is ambiguous or contradicts the code, stop and ask; do not guess.

**End of session — before reporting done:**

1. Verify the task's acceptance criteria (tests run and pass; quote the command).
2. Tick the task's checkboxes in the stage section of `docs/PLAN.md`.
3. Update **Progress** in `docs/PLAN.md`: the new next task, and 1–5 lines of handoff notes (what changed, what is unverified, any gotchas).
4. Append one line to the **Session log** table.
5. Record decisions and gotchas with `pjm`.
6. Do not commit. The human reviews and commits.

## Conventions

- Documentation and code: English. Chat with the human: Vietnamese.
- Engine runtime: Python 3.10+ stdlib only. Tests: `unittest`.
- Run tests: `$env:PYTHONPATH="engine/src"; python -m unittest discover -s engine/tests -t engine` (PowerShell) or `PYTHONPATH=engine/src python -m unittest discover -s engine/tests -t engine` (bash).
