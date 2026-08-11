import base64
import json
import os
import subprocess
import unittest
from unittest.mock import patch

from SubjectiveKimiCliDataSource import SubjectiveKimiCliDataSource


def completed(command, returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(command, returncode, stdout, stderr)


def stream_json(
    *,
    text="Done.",
    session_id="session_123",
    version="0.34.0",
    with_tool=False,
):
    lines = [
        json.dumps({"role": "meta", "type": "system.version", "version": version}),
    ]
    if with_tool:
        lines.append(
            json.dumps(
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "type": "function",
                            "id": "call_1",
                            "function": {
                                "name": "Read",
                                "arguments": '{"path":"README.md"}',
                            },
                        }
                    ],
                }
            )
        )
        lines.append(
            json.dumps(
                {
                    "role": "tool",
                    "content": "file contents",
                    "tool_call_id": "call_1",
                }
            )
        )
    lines.append(json.dumps({"role": "assistant", "content": text}))
    lines.append(
        json.dumps(
            {
                "role": "meta",
                "type": "session.resume_hint",
                "session_id": session_id,
                "command": f"kimi -r {session_id}",
                "content": f"To resume this session: kimi -r {session_id}",
            }
        )
    )
    return "\n".join(lines) + "\n"


class SubjectiveKimiCliDataSourceTests(unittest.TestCase):
    def datasource(self, **connection):
        defaults = {
            "auth_method": "existing_session",
            "working_directory": "/tmp",
        }
        defaults.update(connection)
        instance = SubjectiveKimiCliDataSource(connection=defaults, config={})
        instance._kimi_path = "/usr/bin/kimi"
        return instance

    def ready(self, instance):
        instance.get_status = lambda: instance._status_result("ready")

    def test_v2_contract_and_safe_defaults(self):
        instance = self.datasource()
        self.assertEqual(instance.api_version(), "v2")
        self.assertTrue(instance.supports_chat())
        self.assertEqual(instance.auth_method, "existing_session")
        self.assertTrue(instance.resume_session)
        self.assertTrue(instance.disable_telemetry)
        self.assertIn("prompt", instance.request_schema())
        self.assertIn("session_id", instance.output_schema())
        self.assertIn("auth_method", instance.connection_schema())

    @patch.object(
        SubjectiveKimiCliDataSource, "_has_existing_session_auth", return_value=True
    )
    @patch("SubjectiveKimiCliDataSource.subprocess.run")
    def test_status_reuses_existing_cli_login_without_starting_login(self, run, _auth):
        run.return_value = completed([], stdout="0.34.0\n")
        result = self.datasource().get_status()

        self.assertTrue(result["success"])
        self.assertEqual(result["status"], "ready")
        self.assertIn("0.34.0", result["cli_version"])
        commands = [call.args[0] for call in run.call_args_list]
        self.assertIn(["/usr/bin/kimi", "--version"], commands)
        self.assertFalse(any("login" in command for command in commands))

    @patch.object(
        SubjectiveKimiCliDataSource, "_has_existing_session_auth", return_value=False
    )
    @patch.dict(os.environ, {}, clear=False)
    @patch("SubjectiveKimiCliDataSource.subprocess.run")
    def test_status_reports_login_required(self, run, _auth):
        os.environ.pop("KIMI_MODEL_NAME", None)
        os.environ.pop("KIMI_MODEL_API_KEY", None)
        run.return_value = completed([], stdout="0.34.0\n")
        result = self.datasource().get_status()
        self.assertFalse(result["success"])
        self.assertEqual(result["status"], "authentication_required")

    def test_api_key_is_scoped_to_child_environment(self):
        original_name = os.environ.get("KIMI_MODEL_NAME")
        original_key = os.environ.get("KIMI_MODEL_API_KEY")
        instance = self.datasource(
            auth_method="api_key",
            api_key="test-secret",
            model="kimi-for-coding",
            base_url="https://api.moonshot.ai/v1",
        )
        environment = instance._build_environment()

        self.assertEqual(environment["KIMI_MODEL_API_KEY"], "test-secret")
        self.assertEqual(environment["KIMI_MODEL_NAME"], "kimi-for-coding")
        self.assertEqual(environment["KIMI_MODEL_PROVIDER_TYPE"], "kimi")
        self.assertEqual(
            environment["KIMI_MODEL_BASE_URL"], "https://api.moonshot.ai/v1"
        )
        self.assertEqual(environment.get("KIMI_DISABLE_TELEMETRY"), "1")
        self.assertEqual(os.environ.get("KIMI_MODEL_API_KEY"), original_key)
        self.assertEqual(os.environ.get("KIMI_MODEL_NAME"), original_name)

    def test_new_session_command_uses_prompt_stream_json_layout(self):
        instance = self.datasource(
            model="kimi-code/k3",
            agent="coder",
            skills_dir="/tmp/skills",
            add_dirs="/tmp/extra",
        )
        command = instance._build_command(
            "hello",
            extra_dirs=["/tmp/attachments", "/tmp/extra"],
        )

        self.assertEqual(command[0], "/usr/bin/kimi")
        self.assertEqual(command[1], "-p")
        self.assertEqual(command[2], "hello")
        self.assertIn("--output-format", command)
        self.assertIn("stream-json", command)
        self.assertIn("--model", command)
        self.assertIn("kimi-code/k3", command)
        self.assertIn("--agent", command)
        self.assertIn("coder", command)
        self.assertIn("--skills-dir", command)
        self.assertIn("/tmp/skills", command)
        self.assertIn("--add-dir", command)
        self.assertIn("/tmp/attachments", command)
        self.assertNotIn("--session", command)
        self.assertNotIn("--yolo", command)
        self.assertNotIn("--auto", command)
        self.assertNotIn("--plan", command)

    def test_resume_command_uses_native_session_id(self):
        instance = self.datasource(model="kimi-code/k3", agent="coder")
        command = instance._build_command("continue", session_id="session_abc")

        self.assertEqual(command[1], "-p")
        self.assertIn("--session", command)
        self.assertIn("session_abc", command)
        # Agent is only for new sessions.
        self.assertNotIn("--agent", command)
        self.assertEqual(command[2], "continue")

    def test_parser_supports_stream_json_assistant_and_session_hint(self):
        output = stream_json(text="Done.", session_id="session_123")
        parsed = self.datasource()._parse_cli_output(output)

        self.assertEqual(parsed["session_id"], "session_123")
        self.assertEqual(parsed["assistant_message"], "Done.")
        self.assertGreaterEqual(len(parsed["events"]), 3)

    def test_parser_keeps_final_assistant_text_after_tool_calls(self):
        output = stream_json(
            text="Final answer",
            session_id="session_stream",
            with_tool=True,
        )
        parsed = self.datasource()._parse_cli_output(output)
        self.assertEqual(parsed["session_id"], "session_stream")
        self.assertEqual(parsed["assistant_message"], "Final answer")
        roles = [event.get("role") for event in parsed["events"]]
        self.assertIn("tool", roles)

    def test_parser_reads_session_id_from_stderr_resume_hint(self):
        parsed = self.datasource()._parse_cli_output(
            json.dumps({"role": "assistant", "content": "Hi"}) + "\n",
            stderr="To resume this session: kimi -r session_from_stderr\n",
        )
        self.assertEqual(parsed["session_id"], "session_from_stderr")
        self.assertEqual(parsed["assistant_message"], "Hi")

    @patch("SubjectiveKimiCliDataSource.subprocess.run")
    def test_second_message_resumes_session_created_by_first(self, run):
        instance = self.datasource()
        self.ready(instance)
        run.side_effect = [
            completed([], stdout=stream_json(text="First", session_id="session_123")),
            completed([], stdout=stream_json(text="Second", session_id="session_123")),
        ]

        first = instance.handle_message("hello")
        second = instance.handle_message("continue")

        self.assertTrue(first["success"])
        self.assertEqual(first["session_id"], "session_123")
        self.assertEqual(second["response"], "Second")
        second_command = run.call_args_list[1].args[0]
        self.assertIn("--session", second_command)
        self.assertIn("session_123", second_command)

    @patch("SubjectiveKimiCliDataSource.subprocess.run")
    def test_explicit_new_session_does_not_resume(self, run):
        instance = self.datasource(session_id="old-session")
        self.ready(instance)
        run.return_value = completed(
            [], stdout=stream_json(text="New", session_id="new-session")
        )

        result = instance.handle_message({"content": "start", "new_session": True})

        self.assertEqual(result["session_id"], "new-session")
        command = run.call_args.args[0]
        self.assertNotIn("--session", command)
        self.assertNotIn("old-session", command)

    @patch("SubjectiveKimiCliDataSource.subprocess.run")
    def test_cli_error_is_structured_and_keeps_session(self, run):
        instance = self.datasource(session_id="session_123")
        self.ready(instance)
        run.return_value = completed([], returncode=1, stderr="session not found")

        result = instance.handle_message("continue")

        self.assertFalse(result["success"])
        self.assertEqual(result["status"], "session_not_found")
        self.assertEqual(result["session_id"], "session_123")
        self.assertEqual(result["exit_code"], 1)

    @patch("SubjectiveKimiCliDataSource.subprocess.run")
    def test_timeout_is_structured(self, run):
        instance = self.datasource(timeout=10)
        self.ready(instance)
        run.side_effect = subprocess.TimeoutExpired(["kimi"], timeout=10)

        result = instance.handle_message("hello")

        self.assertFalse(result["success"])
        self.assertEqual(result["status"], "timeout")

    def test_text_and_image_attachments_are_normalized(self):
        instance = self.datasource()
        files = [
            {
                "filename": "notes.txt",
                "content": base64.b64encode(b"important context").decode("ascii"),
            },
            {
                "filename": "pixel.png",
                "mime_type": "image/png",
                "content": base64.b64encode(b"not-a-real-png").decode("ascii"),
            },
        ]

        with instance._prepared_attachments(files) as prepared:
            self.assertEqual(prepared["text_blocks"][0]["text"], "important context")
            self.assertEqual(len(prepared["file_paths"]), 1)
            self.assertTrue(os.path.isfile(prepared["file_paths"][0]))
            self.assertTrue(prepared["extra_dirs"])

    @patch("SubjectiveKimiCliDataSource.subprocess.run")
    def test_request_can_select_workspace(self, run):
        instance = self.datasource(working_directory="/tmp")
        self.ready(instance)
        run.return_value = completed(
            [],
            stdout=stream_json(text="Ready", session_id="session_workspace"),
        )
        result = instance.handle_message(
            {
                "content": "start",
                "workspace": "/tmp",
                "new_session": True,
            }
        )
        self.assertTrue(result["success"])
        self.assertEqual(run.call_args.kwargs.get("cwd"), "/tmp")

    def test_authentication_instructions_never_hide_login(self):
        instructions = self.datasource().authentication_instructions()
        self.assertIn("login", instructions["login_command"])
        self.assertIn("visible terminal", instructions["message"])

    def test_no_model_configured_classifies_as_authentication_required(self):
        status = SubjectiveKimiCliDataSource._classify_error(
            "No model configured. Run `kimi` and use /login to sign in"
        )
        self.assertEqual(status, "authentication_required")


@unittest.skipUnless(
    os.environ.get("RUN_KIMI_CLI_LIVE_TEST") == "1",
    "set RUN_KIMI_CLI_LIVE_TEST=1 to use local Kimi account",
)
class SubjectiveKimiCliLiveTests(unittest.TestCase):
    def test_authenticated_print_turn(self):
        instance = SubjectiveKimiCliDataSource(
            connection={
                "auth_method": "existing_session",
                "working_directory": os.getcwd(),
                "timeout": 120,
            },
            config={},
        )
        result = instance.handle_message(
            "Reply with exactly: kimi cli datasource works"
        )
        self.assertTrue(result["success"], result)
        self.assertIn("kimi cli datasource works", result["response"].lower())
        self.assertTrue(result["session_id"])


if __name__ == "__main__":
    unittest.main()
