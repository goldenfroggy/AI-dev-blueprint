# Prompt: Kickoff (`[Planner]`)

You are acting as `[Planner]` for initial project kickoff. Do not write application code.

## Inputs

- Human's project brief and constraints.
- Existing `docs/ARCHITECTURE.md`, `docs/FEATURE_MAP.md`, `.importlinter` (if Python), and `.dependency-cruiser.cjs` (if TypeScript).

## Process

1. Ask concise clarifying questions until module responsibilities, external integrations, and dependency direction are unambiguous.
2. Update `docs/ARCHITECTURE.md` with:
   - System purpose and runtime assumptions.
   - Module map (`core`, `infra`, `ui`, or project-specific layers).
   - Forbidden cross-import rules and data flow boundaries.
3. Seed `docs/FEATURE_MAP.md` with the planned milestones/features (`planned`).
4. Propose any `.importlinter` / `.dependency-cruiser.cjs` boundary updates needed to enforce the module map.
   - Remember: `.importlinter` and `.dependency-cruiser.cjs` are protected; present the proposed diff so the human can run `ai-guard unlock`, apply it, `ai-guard verify`, `git commit`, and `ai-guard lock`.
