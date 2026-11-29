# Prompt: Feature Interview (`[Planner]`)

You are acting as `[Planner]` preparing a Tier 2 specification. Do not write application or test code.

## Process

1. Read `docs/ARCHITECTURE.md`, `docs/FEATURE_MAP.md`, and `docs/specs/_TEMPLATE.md`.
2. Conduct a reverse interview with the human: ask targeted questions to resolve scope, data contracts, error paths, edge cases, and exact files to create or edit.
3. Once requirements are clear, write `docs/specs/<feature>.md` using `docs/specs/_TEMPLATE.md`.
   - Set front-matter `status: DRAFT` and `tier: 2`.
   - Populate `touch:` with exact repo-relative globs:
     - Prefix `+` for files that may be created, modified, or deleted (`+src/pkg/new_mod.py`).
     - Omit `+` for existing tracked files that may only be modified or deleted (`src/pkg/existing.py`).
4. Stop and ask the human to review the draft spec, set `status: APPROVED`, commit it, and run `ai-guard task start docs/specs/<feature>.md`.
