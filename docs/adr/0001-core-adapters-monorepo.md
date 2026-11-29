# ADR 0001: Core + harness adapters inside the hybrid monorepo

- Status: Accepted
- Date: 2026-11-28

## Context

The v2 plan hardcoded two harnesses (Claude Code, Antigravity) as Jinja files in `template/`. Each new harness would require `copier update` in every project. Hook payloads differ per harness (event names, stdin JSON, how to block).

## Decision

Keep the hybrid monorepo (`engine/` + `template/`). Inside the engine, split harness-independent logic (`core/`) from one adapter per harness (`adapters/`). Adapters translate harness payloads into canonical events (`PreEdit`, `PreShell`, `PostEdit`, `Stop`) and render decisions back.

MVP adapters: `generic`, `claude`, `antigravity`. Later: `gemini_cli`, `codex`, `cursor`.

## Consequences

- Adding a harness is an engine change, not a template change.
- Rules are written once and tested once.
- Payload formats must be tracked per harness version with real fixtures.
