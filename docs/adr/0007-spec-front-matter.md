# ADR 0007: Stdlib-parsable spec front-matter

- Status: Accepted
- Date: 2026-11-28

## Context

`spec_gate` needs machine-readable status and touch scope. The engine runtime is stdlib-only, so it has no YAML parser.

## Decision

Specs, `REPORT.md` and `REVIEW.md` use a front-matter subset: `key: value` lines and `key:` followed by `  - item` lists. Comments and blank lines are allowed; anything else is a parse error.

Spec keys: `status` (`DRAFT` / `APPROVED`), `tier` (`2`), `touch` (glob list; `+` prefix allows creating new files). The body keeps the 6 human-readable sections.

## Consequences

- The parser is about 40 lines and has no dependencies.
- Specs stay readable as Markdown in any viewer.
- No nested structures; extending the format means extending the subset grammar.
