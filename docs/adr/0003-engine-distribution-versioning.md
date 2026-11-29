# ADR 0003: Engine distribution through git tags and compatible ranges

- Status: Accepted
- Date: 2026-11-28

## Context

v2 used an editable install, so every engine change applied immediately to every project with no pin. CI and second machines could not reproduce the engine version, and the engine could drift from the template schema.

## Decision

- Separate tags: `engine-vX.Y.Z` (immutable), `engine-vX.Y` (floating, moved to the latest patch), `template-vX.Y.Z`.
- Install from git: `uv tool install "git+<repo>@engine-vX.Y#subdirectory=engine"` on dev machines and in CI. Editable install only for blueprint development.
- `.blueprint.json` declares `schema_version` and an `engine` range (`>=0.N,<0.N+1`). Out of range → every gated command exits 3 with an install hint.
- Pre-1.0: patch = compatible; minor = may break.

## Consequences

- Zero-friction hardening survives within the range (new patterns arrive with a patch).
- Breaking changes need a template release that updates the range.
- No PyPI dependency. Private repos need CI credentials (open item).
