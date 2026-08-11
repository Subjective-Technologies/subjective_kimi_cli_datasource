from __future__ import annotations

import base64
import binascii
import json
import mimetypes
import os
import re
import shutil
import subprocess
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from brainboost_data_source_logger_package.BBLogger import BBLogger
from subjective_abstract_data_source_package import SubjectiveDataSource


class SubjectiveKimiCliDataSource(SubjectiveDataSource):
    """On-demand, resumable chat datasource backed by the local Kimi Code CLI.

    Authentication stays owned by Kimi CLI. By default this datasource reuses
    an existing ``kimi login`` session / configured providers. An API key can
    be supplied explicitly via the ``KIMI_MODEL_*`` environment channel and is
    never copied into global process state or returned to callers.
    """

    AUTH_EXISTING_SESSION = "existing_session"
    AUTH_API_KEY = "api_key"
    MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
    PROVIDER_TYPES = ("kimi", "openai", "anthropic")

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        connection = self._connection or {}

        auth_method = str(connection.get("auth_method") or self.AUTH_EXISTING_SESSION)
        # Older saved connections may have called CLI OAuth mode simply "oauth".
        self.auth_method = (
            self.AUTH_EXISTING_SESSION if auth_method == "oauth" else auth_method
        )
        self.api_key = str(connection.get("api_key") or "")
        self.configured_kimi_path = str(
            connection.get("kimi_path") or connection.get("cli_path") or ""
        )
        self.model = str(connection.get("model") or "")
        self.provider_type = str(connection.get("provider_type") or "kimi").strip() or "kimi"
        self.base_url = str(connection.get("base_url") or "").strip()
        self.working_directory = str(
            connection.get("working_directory") or os.getcwd()
        )
        self.timeout = self._coerce_int(connection.get("timeout"), 600, minimum=10)
        self.agent = str(connection.get("agent") or "").strip()
        self.agent_file = str(connection.get("agent_file") or "").strip()
        self.skills_dir = str(connection.get("skills_dir") or "").strip()
        self.add_dirs = str(
            connection.get("add_dirs")
            or connection.get("add_dir")
            or ""
        ).strip()
        self.disable_telemetry = self._coerce_bool(
            connection.get("disable_telemetry", True)
        )
        self.resume_session = self._coerce_bool(
            connection.get("resume_session", True)
        )
        self.session_id = str(connection.get("session_id") or "") or None

        self._kimi_path: str | None = None
        self._lock = threading.RLock()

    @classmethod
    def connection_schema(cls) -> dict:
        return {
            "auth_method": {
                "type": "select",
                "label": "Authentication",
                "required": True,
                "default": cls.AUTH_EXISTING_SESSION,
                "options": [cls.AUTH_EXISTING_SESSION, cls.AUTH_API_KEY],
                "description": (
                    "Reuse existing Kimi CLI login / config.toml providers, or "
                    "provide an API key for a temporary KIMI_MODEL_* session. "
                    "Run 'kimi login' separately when OAuth login is required."
                ),
            },
            "api_key": {
                "type": "password",
                "label": "Moonshot / Kimi API Key",
                "required": False,
                "placeholder": "sk-...",
                "description": (
                    "Used only when Authentication is api_key. Passed via "
                    "KIMI_MODEL_API_KEY (never written to config.toml)."
                ),
            },
            "provider_type": {
                "type": "select",
                "label": "API Key Provider Type",
                "options": list(cls.PROVIDER_TYPES),
                "default": "kimi",
                "required": False,
                "description": (
                    "Provider protocol used with api_key auth "
                    "(KIMI_MODEL_PROVIDER_TYPE)."
                ),
            },
            "base_url": {
                "type": "text",
                "label": "API Base URL",
                "required": False,
                "placeholder": "https://api.moonshot.ai/v1",
                "description": (
                    "Optional base URL for api_key mode (KIMI_MODEL_BASE_URL)."
                ),
            },
            "kimi_path": {
                "type": "file_path",
                "label": "Kimi CLI Path",
                "required": False,
                "placeholder": "/path/to/kimi",
                "description": "Optional override. PATH is searched when blank.",
            },
            "model": {
                "type": "text",
                "label": "Model",
                "required": False,
                "placeholder": "Leave blank to use Kimi CLI default_model",
                "description": (
                    "Model alias for -m, or KIMI_MODEL_NAME when using api_key auth."
                ),
            },
            "working_directory": {
                "type": "folder_path",
                "label": "Working Directory",
                "placeholder": "/path/to/project",
                "description": "Workspace presented to a new Kimi session.",
            },
            "session_id": {
                "type": "text",
                "label": "Initial Session ID",
                "required": False,
                "description": "Optional Kimi session ID to resume.",
            },
            "resume_session": {
                "type": "checkbox",
                "label": "Resume Conversation",
                "default": True,
                "description": "Continue the session created by the previous message.",
            },
            "timeout": {
                "type": "number",
                "label": "Timeout (seconds)",
                "default": 600,
                "min": 10,
            },
            "agent": {
                "type": "text",
                "label": "Agent Profile",
                "required": False,
                "placeholder": "coder",
                "description": (
                    "Optional agent profile for new sessions only (--agent). "
                    "Cannot be combined with session resume."
                ),
            },
            "agent_file": {
                "type": "file_path",
                "label": "Agent File",
                "required": False,
                "placeholder": "/path/to/agent.md",
                "description": (
                    "Optional agent definition Markdown for new sessions "
                    "(--agent-file)."
                ),
            },
            "skills_dir": {
                "type": "text",
                "label": "Skills Directories",
                "required": False,
                "placeholder": "/path/to/skills,/path/to/more",
                "description": (
                    "Comma-separated skill directories that replace auto-discovered "
                    "skills for this run (--skills-dir)."
                ),
            },
            "add_dirs": {
                "type": "text",
                "label": "Extra Workspace Directories",
                "required": False,
                "placeholder": "/path/to/extra,/another/path",
                "description": (
                    "Comma-separated additional workspace directories (--add-dir)."
                ),
            },
            "disable_telemetry": {
                "type": "checkbox",
                "label": "Disable Telemetry",
                "default": True,
                "description": "Sets KIMI_DISABLE_TELEMETRY=1 for child processes.",
            },
        }

    @classmethod
    def request_schema(cls) -> dict:
        return {
            "prompt": {"type": "textarea", "label": "Prompt", "required": False},
            "session_id": {
                "type": "text",
                "label": "Session ID",
                "required": False,
            },
            "new_session": {
                "type": "checkbox",
                "label": "Start New Session",
                "default": False,
            },
            "action": {
                "type": "select",
                "label": "Action",
                "options": ["status", "send", "reset_session"],
                "default": "status",
            },
        }

    @classmethod
    def output_schema(cls) -> dict:
        return {
            "success": {"type": "bool", "label": "Success"},
            "status": {"type": "text", "label": "Status"},
            "response": {"type": "textarea", "label": "Response"},
            "session_id": {"type": "text", "label": "Session ID"},
            "model": {"type": "text", "label": "Model"},
            "error": {"type": "text", "label": "Error"},
            "events": {"type": "*", "label": "Kimi Events"},
            "usage": {"type": "*", "label": "Usage"},
        }

    @classmethod
    def icon(cls) -> str:
        icon_path = os.path.join(os.path.dirname(__file__), "icon.svg")
        try:
            with open(icon_path, "r", encoding="utf-8") as handle:
                return handle.read()
        except OSError:
            return ""

    def supports_chat(self) -> bool:
        return True

    def run(self, request: dict) -> dict:
        request = request or {}
        action = str(request.get("action") or "status")
        prompt = request.get("prompt") or request.get("message")

        if action == "reset_session":
            self.reset_session()
            return self._status_result("ready")
        if action == "send" or prompt:
            payload = dict(request)
            payload["content"] = prompt or ""
            return self.handle_message(payload, files=request.get("files"))
        return self.get_status()

    def get_status(self) -> dict:
        """Return installation and authentication health without changing auth state."""
        kimi_path = self._find_kimi_cli()
        if not kimi_path:
            return self._status_result(
                "not_installed",
                error="Kimi CLI was not found. Install it or configure kimi_path.",
            )

        version = self._command_text([kimi_path, "--version"], timeout=10)
        if self.auth_method == self.AUTH_API_KEY:
            if not self.api_key:
                return self._status_result(
                    "authentication_required",
                    error="Authentication method is api_key, but no API key is configured.",
                    version=version,
                )
            if not self.model:
                return self._status_result(
                    "authentication_required",
                    error=(
                        "api_key authentication requires a model "
                        "(used as KIMI_MODEL_NAME)."
                    ),
                    version=version,
                )
            return self._status_result("ready", version=version)

        if self._has_existing_session_auth():
            return self._status_result("ready", version=version)

        # Ephemeral model env already present in the parent shell.
        if os.environ.get("KIMI_MODEL_NAME") and os.environ.get("KIMI_MODEL_API_KEY"):
            return self._status_result("ready", version=version)

        return self._status_result(
            "authentication_required",
            error=(
                "Kimi CLI login or provider configuration is required. "
                "Run 'kimi login' in a visible terminal, set default_model and "
                "providers in ~/.kimi-code/config.toml, or configure an API key."
            ),
            version=version,
        )

    def authentication_instructions(self) -> dict:
        """Return safe login instructions; never launch hidden interactive login."""
        kimi_path = self._find_kimi_cli() or "kimi"
        return {
            "status": "authentication_required",
            "login_command": f"{kimi_path} login",
            "message": (
                "Run login command in a visible terminal. Kimi CLI owns and stores "
                "credentials under ~/.kimi-code/; this datasource does not receive them. "
                "Alternatively configure providers in config.toml or use api_key auth."
            ),
        }

    def reset_session(self) -> None:
        with self._lock:
            self.session_id = None

    def handle_message(self, message: Any, files: list | None = None) -> dict:
        """Send one turn and return normalized response plus Kimi CLI events."""
        with self._lock:
            normalized = self._normalize_message(message, files)
            prompt = normalized["prompt"].strip()
            attachments = normalized["files"]
            requested_session_id = normalized["session_id"]
            new_session = normalized["new_session"]
            requested_working_directory = normalized["working_directory"]

            if not prompt and not attachments:
                return self._error_result("invalid_request", "Message is empty.")

            status = self.get_status()
            if status["status"] != "ready":
                result = self._error_result(status["status"], status["error"])
                result["authentication"] = self.authentication_instructions()
                return result

            if new_session:
                self.session_id = None
            if requested_session_id:
                self.session_id = requested_session_id
            if requested_working_directory:
                workspace = os.path.abspath(
                    os.path.expanduser(requested_working_directory)
                )
                if not os.path.isdir(workspace):
                    return self._error_result(
                        "invalid_request",
                        f"Working directory does not exist: {workspace}",
                    )
                self.working_directory = workspace

            with self._prepared_attachments(attachments) as prepared:
                effective_prompt = prompt
                if prepared["text_blocks"]:
                    effective_prompt = self._append_text_attachments(
                        effective_prompt, prepared["text_blocks"]
                    )
                if prepared["file_paths"]:
                    effective_prompt = self._append_file_path_hints(
                        effective_prompt, prepared["file_paths"]
                    )
                if not effective_prompt:
                    effective_prompt = "Review the attached file."

                resume_id = self.session_id if self.resume_session else None
                extra_dirs = list(prepared["extra_dirs"])
                for directory in self._split_csv(self.add_dirs):
                    expanded = os.path.abspath(os.path.expanduser(directory))
                    if expanded not in extra_dirs:
                        extra_dirs.append(expanded)

                command = self._build_command(
                    effective_prompt,
                    session_id=resume_id,
                    extra_dirs=extra_dirs,
                )
                BBLogger.log(
                    "[SubjectiveKimiCliDataSource] Starting Kimi turn "
                    f"mode={'resume' if resume_id else 'new'} "
                    f"session={resume_id or '-'} workspace={self.working_directory}"
                )
                result = self._execute_command(command)

            if result["success"] and result.get("session_id"):
                self.session_id = result["session_id"]
            elif not result.get("session_id"):
                result["session_id"] = self.session_id or ""
            return result

    def _execute_command(self, command: list[str]) -> dict:
        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=self.timeout,
                env=self._build_environment(),
                cwd=self._valid_working_directory(),
            )
        except subprocess.TimeoutExpired:
            BBLogger.log(
                f"[SubjectiveKimiCliDataSource] Kimi turn timed out after {self.timeout}s"
            )
            return self._error_result(
                "timeout", f"Kimi execution timed out after {self.timeout} seconds."
            )
        except OSError as exc:
            BBLogger.log(f"[SubjectiveKimiCliDataSource] Failed to start Kimi: {exc}")
            return self._error_result("execution_error", str(exc))

        parsed = self._parse_cli_output(
            completed.stdout or "",
            stderr=completed.stderr or "",
        )
        if completed.returncode != 0:
            error_text = (
                completed.stderr
                or parsed.get("error")
                or parsed.get("raw_text")
                or ""
            ).strip()
            status = self._classify_error(error_text or (parsed.get("result") or ""))
            BBLogger.log(
                "[SubjectiveKimiCliDataSource] Kimi turn failed "
                f"exit={completed.returncode} status={status}: {error_text[:500]}"
            )
            result = self._error_result(
                status, error_text or f"Kimi exited with code {completed.returncode}."
            )
            result.update(
                {
                    "events": parsed["events"],
                    "session_id": parsed["session_id"] or self.session_id or "",
                    "usage": parsed["usage"],
                    "exit_code": completed.returncode,
                    "model": parsed.get("model") or self.model,
                }
            )
            return result

        response = (parsed["assistant_message"] or "").strip()
        if not response:
            if parsed.get("error"):
                status = self._classify_error(parsed["error"])
                result = self._error_result(status, parsed["error"])
                result.update(
                    {
                        "events": parsed["events"],
                        "session_id": parsed["session_id"] or self.session_id or "",
                        "usage": parsed["usage"],
                        "exit_code": completed.returncode,
                        "model": parsed.get("model") or self.model,
                    }
                )
                return result
            return {
                **self._error_result(
                    "invalid_response",
                    "Kimi completed without an assistant message.",
                ),
                "events": parsed["events"],
                "session_id": parsed["session_id"] or self.session_id or "",
                "usage": parsed["usage"],
                "exit_code": completed.returncode,
            }

        BBLogger.log(
            "[SubjectiveKimiCliDataSource] Kimi turn completed "
            f"session={parsed['session_id'] or self.session_id or '-'}"
        )
        return {
            "success": True,
            "status": "completed",
            "response": response,
            "session_id": parsed["session_id"] or self.session_id or "",
            "model": parsed.get("model") or self.model,
            "error": "",
            "events": parsed["events"],
            "usage": parsed["usage"],
            "exit_code": completed.returncode,
        }

    def _build_command(
        self,
        message: str,
        *,
        session_id: str | None = None,
        extra_dirs: list[str] | None = None,
    ) -> list[str]:
        kimi_path = self._find_kimi_cli()
        if not kimi_path:
            raise RuntimeError("Kimi CLI not found")

        # Prompt mode always uses auto permissions; --yolo/--auto/--plan are
        # rejected by the CLI when combined with -p.
        command = [kimi_path, "-p", message, "--output-format", "stream-json"]

        if session_id:
            command.extend(["--session", session_id])
        if self.model and self.auth_method != self.AUTH_API_KEY:
            # In api_key mode the model is supplied via KIMI_MODEL_NAME.
            command.extend(["--model", self.model])
        elif self.model and self.auth_method == self.AUTH_API_KEY:
            # Still allow -m override; KIMI_MODEL_NAME remains the enable switch.
            command.extend(["--model", self.model])

        if not session_id:
            if self.agent:
                command.extend(["--agent", self.agent])
            elif self.agent_file:
                command.extend(["--agent-file", self.agent_file])

        for directory in self._split_csv(self.skills_dir):
            command.extend(["--skills-dir", directory])

        for directory in extra_dirs or []:
            command.extend(["--add-dir", directory])

        return command

    def _parse_cli_output(self, output: str, *, stderr: str = "") -> dict:
        """Parse Kimi CLI prompt-mode stream-json output.

        Each stdout line is a JSON object. Assistant text is collected from
        ``role=assistant`` messages; session IDs come from meta
        ``session.resume_hint`` lines (and stderr resume hints as fallback).
        """
        events: list[dict[str, Any]] = []
        assistant_parts: list[str] = []
        session_id = ""
        usage: dict[str, Any] = {}
        model = ""
        error = ""
        raw_lines: list[str] = []

        stripped = (output or "").strip()
        for line in stripped.splitlines() if stripped else []:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                raw_lines.append(line)
                continue
            if not isinstance(event, dict):
                continue
            events.append(event)

            role = str(event.get("role") or "")
            event_type = str(event.get("type") or "")

            if event.get("session_id") and not session_id:
                session_id = str(event.get("session_id") or "")
            if event.get("sessionId") and not session_id:
                session_id = str(event.get("sessionId") or "")
            if event.get("model") and not model:
                model = str(event.get("model") or "")

            if role == "meta":
                if event_type == "session.resume_hint" and event.get("session_id"):
                    session_id = str(event.get("session_id") or session_id)
                if event_type in {"error", "turn.error"} or event.get("error"):
                    error = str(
                        event.get("error_message")
                        or event.get("error")
                        or event.get("content")
                        or error
                    )
                if isinstance(event.get("usage"), dict):
                    usage = event["usage"]
                continue

            if role == "assistant":
                text = self._extract_text(event)
                if text and (not assistant_parts or assistant_parts[-1] != text):
                    assistant_parts.append(text)
                if isinstance(event.get("usage"), dict):
                    usage = event["usage"]
                continue

            if role == "tool":
                # Keep tool events in the stream but do not treat them as final text.
                continue

            # Compatibility with Claude/Grok-like stream shapes if Kimi emits them.
            if event_type in {"result", "end"} or event.get("subtype") in {
                "success",
                "error",
            }:
                extracted = self._extract_from_payload(event)
                if extracted["assistant_message"]:
                    assistant_parts = [extracted["assistant_message"]]
                if extracted["session_id"]:
                    session_id = extracted["session_id"]
                if extracted["usage"]:
                    usage = extracted["usage"]
                if extracted["model"]:
                    model = extracted["model"]
                if extracted["error"]:
                    error = extracted["error"]

        if not session_id and stderr:
            session_id = self._session_id_from_stderr(stderr) or ""

        if not error and stderr:
            lowered = stderr.lower()
            if any(
                token in lowered
                for token in (
                    "no model configured",
                    "login",
                    "auth.login_required",
                    "failed to run prompt",
                )
            ):
                # Prefer the last non-empty stderr line.
                error_lines = [part.strip() for part in stderr.splitlines() if part.strip()]
                if error_lines:
                    error = error_lines[-1]

        assistant_message = "\n".join(part for part in assistant_parts if part).strip()
        if not assistant_message and raw_lines:
            # Text-mode fallback if stream-json was unavailable.
            assistant_message = "\n".join(raw_lines).strip()

        return {
            "events": events,
            "assistant_message": assistant_message,
            "session_id": session_id,
            "usage": usage,
            "model": model,
            "error": error,
            "raw_text": "\n".join(raw_lines),
        }

    def _extract_from_payload(self, payload: dict[str, Any]) -> dict:
        session_id = str(
            payload.get("session_id")
            or payload.get("sessionId")
            or payload.get("thread_id")
            or ""
        )
        model = str(payload.get("model") or "")
        usage = self._extract_usage(payload)
        error = ""
        if payload.get("is_error") or payload.get("subtype") in {
            "error",
            "error_during_execution",
            "error_max_turns",
        }:
            error = str(
                payload.get("error")
                or payload.get("result")
                or payload.get("message")
                or "Kimi reported an error."
            )

        assistant_message = ""
        for key in ("result", "text", "output_text", "content", "message"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                assistant_message = value
                if key in {"result", "text"}:
                    break
        if not assistant_message:
            assistant_message = self._extract_text(payload)

        return {
            "assistant_message": assistant_message,
            "session_id": session_id,
            "usage": usage,
            "model": model,
            "error": error,
        }

    @staticmethod
    def _extract_usage(payload: dict[str, Any]) -> dict[str, Any]:
        usage: dict[str, Any] = {}
        nested = payload.get("usage")
        if isinstance(nested, dict):
            usage.update(nested)
        for key in (
            "total_cost_usd",
            "duration_ms",
            "num_turns",
            "input_tokens",
            "output_tokens",
            "input",
            "output",
            "cacheRead",
            "cacheCreate",
        ):
            if key in payload and payload[key] is not None:
                usage[key] = payload[key]
        return usage

    @staticmethod
    def _extract_text(payload: dict[str, Any]) -> str:
        direct = (
            payload.get("content")
            or payload.get("text")
            or payload.get("output_text")
            or payload.get("result")
            or payload.get("data")
        )
        if isinstance(direct, str):
            return direct

        message = payload.get("message")
        if isinstance(message, dict):
            nested = SubjectiveKimiCliDataSource._extract_text(message)
            if nested:
                return nested
        if isinstance(message, str):
            return message

        content = payload.get("content")
        if not isinstance(content, list):
            return ""

        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if item.get("type") in {"thinking", "reasoning"}:
                    continue
                text = item.get("text") or item.get("output_text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)

    @staticmethod
    def _session_id_from_stderr(stderr: str) -> str | None:
        # "To resume this session: kimi -r session_..."
        match = re.search(
            r"kimi\s+(?:-r|--session|-S)\s+([A-Za-z0-9_.:-]+)",
            stderr or "",
        )
        if match:
            return match.group(1)
        match = re.search(r"session[_-]?id[=:\s]+([A-Za-z0-9_.:-]+)", stderr or "", re.I)
        if match:
            return match.group(1)
        return None

    def _has_existing_session_auth(self) -> bool:
        """Return True when Kimi CLI appears configured for authenticated use.

        Does not print, log, or return credential material.
        """
        home = self._kimi_code_home()
        credentials_dir = os.path.join(home, "credentials")
        if os.path.isdir(credentials_dir):
            try:
                for name in os.listdir(credentials_dir):
                    if name.endswith(".json"):
                        return True
                    nested = os.path.join(credentials_dir, name)
                    if os.path.isdir(nested):
                        for nested_name in os.listdir(nested):
                            if nested_name.endswith(".json"):
                                return True
            except OSError:
                pass

        config_path = os.path.join(home, "config.toml")
        if not os.path.isfile(config_path):
            return False
        try:
            with open(config_path, "r", encoding="utf-8") as handle:
                text = handle.read()
        except (OSError, UnicodeDecodeError):
            return False

        # Presence of a configured default model or provider table is enough
        # to attempt a turn; the CLI will surface auth errors if credentials
        # are incomplete.
        if re.search(r'(?m)^\s*default_model\s*=\s*"[^"]+\S"', text):
            return True
        if re.search(r"(?m)^\s*\[providers\.", text):
            return True
        if re.search(r'(?m)^\s*api_key\s*=\s*"[^"]+\S"', text):
            return True
        return False

    @staticmethod
    def _kimi_code_home() -> str:
        home = os.environ.get("KIMI_CODE_HOME") or os.path.expanduser("~/.kimi-code")
        return os.path.expanduser(home)

    def _normalize_message(self, message: Any, files: list | None) -> dict:
        prompt = ""
        embedded_files: list[Any] = []
        session_id = ""
        new_session = False
        working_directory = ""

        if isinstance(message, dict):
            prompt_value = (
                message.get("content")
                if message.get("content") is not None
                else message.get(
                    "text", message.get("prompt", message.get("message", ""))
                )
            )
            prompt = str(prompt_value or "")
            for key in ("files", "attachments"):
                value = message.get(key)
                if isinstance(value, list):
                    embedded_files.extend(value)
            session_id = str(message.get("session_id") or "")
            new_session = self._coerce_bool(message.get("new_session", False))
            working_directory = str(
                message.get("working_directory") or message.get("workspace") or ""
            ).strip()
        else:
            prompt = str(message or "")

        all_files = list(embedded_files)
        if isinstance(files, list):
            all_files.extend(files)
        return {
            "prompt": prompt,
            "files": all_files,
            "session_id": session_id or None,
            "new_session": new_session,
            "working_directory": working_directory,
        }

    @contextmanager
    def _prepared_attachments(self, files: list[Any]) -> Iterator[dict[str, list]]:
        with tempfile.TemporaryDirectory(prefix="subjective-kimi-cli-") as temp_dir:
            text_blocks: list[dict[str, str]] = []
            file_paths: list[str] = []
            extra_dirs: list[str] = []

            for index, item in enumerate(files):
                prepared = self._prepare_attachment(item, temp_dir, index)
                if not prepared:
                    continue
                if prepared["kind"] == "text":
                    text_blocks.append(
                        {"name": prepared["name"], "text": prepared["text"]}
                    )
                elif prepared["kind"] == "file":
                    file_paths.append(prepared["path"])
                    parent = os.path.dirname(prepared["path"])
                    if parent and parent not in extra_dirs:
                        extra_dirs.append(parent)

            if file_paths and temp_dir not in extra_dirs:
                extra_dirs.append(temp_dir)
            yield {
                "text_blocks": text_blocks,
                "file_paths": file_paths,
                "extra_dirs": extra_dirs,
            }

    def _prepare_attachment(
        self, item: Any, temp_dir: str, index: int
    ) -> dict[str, str] | None:
        if isinstance(item, str):
            path = os.path.abspath(os.path.expanduser(item))
            return self._prepare_path_attachment(path)
        if not isinstance(item, dict):
            return None

        source_path = item.get("path") or item.get("file_path")
        if source_path:
            return self._prepare_path_attachment(
                os.path.abspath(os.path.expanduser(str(source_path)))
            )

        name = Path(str(item.get("name") or item.get("filename") or f"file-{index}"))
        safe_name = name.name or f"file-{index}"
        mime_type = str(
            item.get("mime_type")
            or item.get("type")
            or mimetypes.guess_type(safe_name)[0]
            or "application/octet-stream"
        )
        raw_value = item.get("data_base64")
        if raw_value is None:
            raw_value = item.get("content")
        if raw_value is None and isinstance(item.get("text"), str):
            return {"kind": "text", "name": safe_name, "text": item["text"]}
        if raw_value is None:
            return None

        try:
            raw = base64.b64decode(str(raw_value), validate=True)
        except (binascii.Error, ValueError):
            raw = str(raw_value).encode("utf-8", errors="replace")
        if len(raw) > self.MAX_ATTACHMENT_BYTES:
            return {
                "kind": "text",
                "name": safe_name,
                "text": f"[Attachment omitted: exceeds {self.MAX_ATTACHMENT_BYTES} bytes]",
            }

        if mime_type.startswith("image/") or not self._looks_like_text(raw, mime_type):
            path = os.path.join(temp_dir, f"{index}-{safe_name}")
            with open(path, "wb") as handle:
                handle.write(raw)
            return {"kind": "file", "name": safe_name, "path": path}

        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = "[Binary attachment; textual content unavailable]"
        return {"kind": "text", "name": safe_name, "text": text}

    def _prepare_path_attachment(self, path: str) -> dict[str, str] | None:
        if not os.path.isfile(path):
            return {
                "kind": "text",
                "name": os.path.basename(path) or "attachment",
                "text": f"[Attachment path not found: {path}]",
            }
        name = os.path.basename(path)
        mime_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
        if mime_type.startswith("image/"):
            return {"kind": "file", "name": name, "path": path}
        if os.path.getsize(path) > self.MAX_ATTACHMENT_BYTES:
            return {
                "kind": "text",
                "name": name,
                "text": f"[Attachment omitted: exceeds {self.MAX_ATTACHMENT_BYTES} bytes]",
            }
        try:
            with open(path, "r", encoding="utf-8") as handle:
                text = handle.read()
            return {"kind": "text", "name": name, "text": text}
        except (OSError, UnicodeDecodeError):
            return {"kind": "file", "name": name, "path": path}

    @staticmethod
    def _looks_like_text(raw: bytes, mime_type: str) -> bool:
        if mime_type.startswith("text/") or mime_type in {
            "application/json",
            "application/xml",
            "application/javascript",
            "application/x-yaml",
            "application/yaml",
        }:
            return True
        if b"\x00" in raw[:1024]:
            return False
        try:
            raw[:4096].decode("utf-8")
            return True
        except UnicodeDecodeError:
            return False

    @staticmethod
    def _append_text_attachments(prompt: str, blocks: list[dict[str, str]]) -> str:
        sections = [prompt] if prompt else []
        for block in blocks:
            sections.append(
                f"<attachment name={json.dumps(block['name'])}>\n"
                f"{block['text']}\n"
                "</attachment>"
            )
        return "\n\n".join(sections)

    @staticmethod
    def _append_file_path_hints(prompt: str, paths: list[str]) -> str:
        sections = [prompt] if prompt else []
        for path in paths:
            sections.append(
                f"<attachment_path path={json.dumps(path)}>\n"
                "Read this attached file from the local filesystem.\n"
                "</attachment_path>"
            )
        return "\n\n".join(sections)

    def _find_kimi_cli(self) -> str | None:
        if self._kimi_path:
            return self._kimi_path

        candidates: list[str] = []
        if self.configured_kimi_path:
            candidates.append(os.path.expanduser(self.configured_kimi_path))
        path_candidate = shutil.which("kimi")
        if path_candidate:
            candidates.append(path_candidate)
        candidates.extend(
            [
                os.path.expanduser("~/.kimi-code/bin/kimi"),
                os.path.expanduser("~/.local/bin/kimi"),
                os.path.expanduser("~/bin/kimi"),
                "/usr/local/bin/kimi",
                os.path.expanduser("~/.npm-global/bin/kimi"),
                os.path.expanduser("~/AppData/Local/Programs/kimi/kimi.exe"),
                os.path.expanduser("~/AppData/Roaming/npm/kimi.cmd"),
            ]
        )

        for candidate in candidates:
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                self._kimi_path = os.path.abspath(candidate)
                return self._kimi_path
        return None

    def _build_environment(self) -> dict[str, str]:
        environment = os.environ.copy()
        if self.disable_telemetry:
            environment["KIMI_DISABLE_TELEMETRY"] = "1"
        if self.auth_method == self.AUTH_API_KEY and self.api_key:
            # Kimi does not auto-read KIMI_API_KEY from the shell; the
            # documented ephemeral channel is the KIMI_MODEL_* family.
            environment["KIMI_MODEL_NAME"] = self.model or "kimi-for-coding"
            environment["KIMI_MODEL_API_KEY"] = self.api_key
            environment["KIMI_MODEL_PROVIDER_TYPE"] = (
                self.provider_type
                if self.provider_type in self.PROVIDER_TYPES
                else "kimi"
            )
            if self.base_url:
                environment["KIMI_MODEL_BASE_URL"] = self.base_url
        return environment

    def _valid_working_directory(self) -> str | None:
        if self.working_directory and os.path.isdir(self.working_directory):
            return self.working_directory
        return None

    @staticmethod
    def _combined_output(completed: subprocess.CompletedProcess) -> str:
        return "\n".join(
            part.strip()
            for part in (completed.stdout or "", completed.stderr or "")
            if part and part.strip()
        )

    def _command_text(self, command: list[str], timeout: int) -> str:
        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=self._build_environment(),
            )
        except (OSError, subprocess.SubprocessError):
            return ""
        return self._combined_output(completed).strip()

    @staticmethod
    def _split_csv(value: str) -> list[str]:
        return [
            part.strip()
            for part in value.replace("\n", ",").split(",")
            if part.strip()
        ]

    @staticmethod
    def _classify_error(error_text: str) -> str:
        lowered = error_text.lower()
        if any(
            token in lowered
            for token in (
                "login",
                "not authenticated",
                "unauthorized",
                "authentication failed",
                "authentication_failed",
                "auth.login_required",
                "not logged in",
                "no model configured",
                "sign in",
                "use /login",
            )
        ):
            return "authentication_required"
        if any(
            token in lowered
            for token in (
                "usage limit",
                "rate limit",
                "quota",
                "too many requests",
                "billing",
                "credit",
            )
        ):
            return "quota_limited"
        if "session" in lowered and any(
            token in lowered
            for token in ("not found", "unknown", "does not exist", "invalid")
        ):
            return "session_not_found"
        return "execution_error"

    def _status_result(
        self, status: str, *, error: str = "", version: str = ""
    ) -> dict:
        return {
            "success": status == "ready",
            "status": status,
            "response": "",
            "session_id": self.session_id or "",
            "model": self.model,
            "error": error,
            "events": [],
            "usage": {},
            "provider": "kimi_cli",
            "cli_path": self._find_kimi_cli() or "",
            "cli_version": version,
        }

    def _error_result(self, status: str, error: str) -> dict:
        return {
            "success": False,
            "status": status,
            "response": "",
            "session_id": self.session_id or "",
            "model": self.model,
            "error": error,
            "events": [],
            "usage": {},
        }

    @staticmethod
    def _coerce_bool(value: Any) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return bool(value)

    @staticmethod
    def _coerce_int(value: Any, default: int, *, minimum: int) -> int:
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            parsed = default
        return max(minimum, parsed)
