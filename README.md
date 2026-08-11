# Subjective Kimi CLI Datasource

Resumable Subjective v2 chat datasource backed by local Moonshot Kimi Code CLI.

## Authentication

Default `existing_session` mode reuses credentials already managed by Kimi CLI:

```bash
kimi login
# or interactive:
kimi
# then /login
```

Login is never started invisibly by the datasource. Device/browser login must remain visible to the user.

API-key mode is also supported via Kimi's documented `KIMI_MODEL_*` environment channel (not shell `KIMI_API_KEY`, which the CLI ignores). The key is passed only to the child Kimi process and is not written into the global process environment or `config.toml`.

## Conversation behavior

First message runs:

```bash
kimi -p "prompt" --output-format stream-json
```

Datasource captures `session_id` from stream-json meta (`session.resume_hint`) or stderr resume hints. Following messages run:

```bash
kimi -p "next prompt" --output-format stream-json --session SESSION_ID
```

Returned object contains:

```json
{
  "success": true,
  "status": "completed",
  "response": "assistant response",
  "session_id": "session_…",
  "model": "",
  "error": "",
  "events": [],
  "usage": {}
}
```

Send `{ "content": "...", "new_session": true }` to start a fresh conversation. Send `session_id` to resume an explicit Kimi session.

Text attachments are embedded into the prompt. Binary/image attachments are written to temporary files, exposed via `--add-dir`, and referenced in the prompt so Kimi can read them. Temporary files are removed after the turn.

Optional connection controls map to Kimi Code flags:

| Connection field | CLI flag / env |
| --- | --- |
| `model` | `--model` / `KIMI_MODEL_NAME` (api_key mode) |
| `api_key` | `KIMI_MODEL_API_KEY` (api_key mode only) |
| `provider_type` | `KIMI_MODEL_PROVIDER_TYPE` |
| `base_url` | `KIMI_MODEL_BASE_URL` |
| `working_directory` | subprocess `cwd` |
| `agent` | `--agent` (new sessions only) |
| `agent_file` | `--agent-file` (new sessions only) |
| `skills_dir` | `--skills-dir` (repeatable) |
| `add_dirs` | `--add-dir` (repeatable) |
| `disable_telemetry` | `KIMI_DISABLE_TELEMETRY=1` |

Note: prompt mode (`-p`) always uses Kimi's auto permission policy. Flags `--yolo`, `--auto`, and `--plan` cannot be combined with `-p`.

## Status

`run({"action": "status"})` or `get_status()` returns one of:

- `ready`
- `not_installed`
- `authentication_required`
- `quota_limited`
- `execution_error`

## Tests

Set local dependency paths when running directly from a source checkout:

```bash
export PYTHONPATH=/subjective/libs/dependencies/subjective-abstract-data-source-package:/subjective/libs/dependencies/brainboost_data_source_logger_package:/subjective/libs/dependencies/brainboost_configuration_package:$PWD
python -m pytest -q tests/test_kimi_cli_datasource.py
```

Live test consumes account capacity and is disabled by default:

```bash
RUN_KIMI_CLI_LIVE_TEST=1 python -m pytest -q tests/test_kimi_cli_datasource.py
```
