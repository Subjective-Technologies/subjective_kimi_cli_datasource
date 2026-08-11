# V2 Datasource Instructions

This package implements a Subjective v2 on-demand chat datasource.

## Required class methods

- `connection_schema()` — durable connection fields (no `connection_name`)
- `request_schema()` — per-request inputs
- `output_schema()` — fields returned by `run()`
- `icon()` — classmethod that reads `icon.svg`
- `run(request)` — executes status / send / reset_session

## Safety rules

- Never launch interactive login invisibly. Return `authentication_instructions()` with a visible login command instead.
- Never write API keys into the global process environment; pass them only to the child CLI process via `KIMI_MODEL_*`.
- Prefer reusing provider-owned CLI sessions (`kimi login` / `config.toml` providers) over storing secrets in Subjective connection state.
- Prompt mode always uses Kimi auto permissions; do not pass `--yolo`/`--auto`/`--plan` with `-p`.

## Kimi CLI mapping

- Headless turn: `kimi -p PROMPT --output-format stream-json`
- Resume: `--session SESSION_ID` (alias `-S` / hidden `--resume`)
- Auth: existing `~/.kimi-code/credentials/` or providers in `config.toml`, or ephemeral `KIMI_MODEL_*`
- Login command for operators: `kimi login`

Canonical architecture doc (when present in tree):
`com_subjective_architecture_docs/architecture/27_v2_datasource_authoring_instructions.md`
