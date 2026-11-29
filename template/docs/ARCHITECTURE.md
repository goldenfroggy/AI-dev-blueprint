# Architecture

> Filled at project kickoff via `docs/prompts/00-kickoff.md`.

## 1. Purpose

Describe what this project does, who uses it, and runtime assumptions.

## 2. Module map

| Layer | Package | Responsibility | Allowed dependencies |
| :--- | :--- | :--- | :--- |
| `core` | `src/<package>/core/` | Pure domain logic and data contracts | Standard library only (no `infra`, no `ui`) |
| `infra` | `src/<package>/infra/` | Storage, network, subprocesses, external APIs | `core` |
| `ui` | `src/<package>/ui/` | CLI, HTTP handlers, or user-facing presentation | `core`, `infra` |

## 3. Forbidden cross-imports

- `core` must not import `infra` or `ui` (enforced by `.importlinter` when Python stack is enabled).
