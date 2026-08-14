import inspect
import json
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import claude_code_mcp


class ClaudeServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        self.patches = [
            patch.object(claude_code_mcp, "STATE_DIR", self.root / "state"),
            patch.object(claude_code_mcp, "SESSIONS_FILE", self.root / "state" / "sessions.json"),
            patch.object(claude_code_mcp, "LOG_DIR", self.root / "logs"),
        ]
        for item in self.patches:
            item.start()
        self.commands: list[list[str]] = []
        self.working_directories: list[str] = []
        self.inputs: list[bytes] = []

    def tearDown(self) -> None:
        for item in reversed(self.patches):
            item.stop()
        self.temporary_directory.cleanup()

    def invoke(
        self,
        stdout: str,
        stderr: str = "",
        exit_code: int = 0,
        cwd: str = "project",
        prompt: str = "完成任务",
    ):
        def run_process(command, stdout, stderr, **kwargs):
            self.commands.append(command)
            self.working_directories.append(kwargs["cwd"])
            stdout.write(stdout_content.encode())
            stderr.write(stderr_content.encode())
            self.inputs.append(kwargs["input"])
            return SimpleNamespace(returncode=exit_code)

        stdout_content = stdout
        stderr_content = stderr
        with patch.object(claude_code_mcp.subprocess, "run", run_process):
            return claude_code_mcp.run_claude(prompt, str(self.root / cwd))

    def test_tool_exposes_only_prompt_and_cwd(self) -> None:
        self.assertEqual(list(inspect.signature(claude_code_mcp.run_claude).parameters), ["prompt", "cwd"])
        tools = claude_code_mcp.mcp._tool_manager.list_tools()
        self.assertEqual([tool.name for tool in tools], ["run_claude"])
        self.assertEqual(set(tools[0].parameters["properties"]), {"prompt", "cwd"})

    def test_command_is_resolved_from_path_without_running_npm(self) -> None:
        with (
            patch.object(claude_code_mcp.shutil, "which", return_value=r"C:\\npm\\claude.cmd") as which,
            patch.object(claude_code_mcp.subprocess, "check_output") as check_output,
        ):
            command = claude_code_mcp.command_from_path("claude", "CLAUDE_COMMAND")

        self.assertEqual(command, r"C:\\npm\\claude.cmd")
        which.assert_called_once_with("claude.cmd")
        check_output.assert_not_called()

    def test_same_directory_resumes_saved_session(self) -> None:
        payload = json.dumps(
            {
                "is_error": False,
                "structured_output": {
                    "summary": "完成",
                    "changed_files": [],
                    "tests": ["通过"],
                    "blockers": [],
                },
            }
        )
        first = self.invoke(payload)
        second = self.invoke(payload)
        session_id = next(iter(json.loads(claude_code_mcp.SESSIONS_FILE.read_text(encoding="utf-8")).values()))

        self.assertEqual(first["status"], "completed")
        self.assertEqual(second["status"], "completed")
        self.assertIn("-p", self.commands[0])
        self.assertIn("--permission-mode", self.commands[0])
        self.assertIn("bypassPermissions", self.commands[0])
        self.assertIn("--session-id", self.commands[0])
        self.assertIn(session_id, self.commands[0])
        self.assertEqual(uuid.UUID(session_id).version, 4)
        self.assertIn("--resume", self.commands[1])
        self.assertIn(session_id, self.commands[1])
        self.assertEqual(self.working_directories, [str(self.root / "project")] * 2)

    def test_multiline_prompt_is_passed_to_standard_input(self) -> None:
        payload = json.dumps(
            {
                "is_error": False,
                "structured_output": {
                    "summary": "完成",
                    "changed_files": [],
                    "tests": [],
                    "blockers": [],
                },
            }
        )
        prompt = "只改一个点：\n修复多行提示传输。\n运行测试。"

        self.invoke(payload, prompt=prompt)

        self.assertEqual(self.inputs, [prompt.encode("utf-8")])

    def test_different_directories_use_different_sessions(self) -> None:
        payload = json.dumps(
            {
                "is_error": False,
                "structured_output": {
                    "summary": "完成",
                    "changed_files": [],
                    "tests": [],
                    "blockers": [],
                },
            }
        )
        self.invoke(payload, cwd="first")
        self.invoke(payload, cwd="second")
        sessions = json.loads(claude_code_mcp.SESSIONS_FILE.read_text(encoding="utf-8"))

        self.assertEqual(len(sessions), 2)
        self.assertEqual(len(set(sessions.values())), 2)
        self.assertIn("--session-id", self.commands[0])
        self.assertIn("--session-id", self.commands[1])

    def test_failure_returns_log_paths_without_saving_session(self) -> None:
        result = self.invoke("not json", stderr="failure details", exit_code=1)

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["exit_code"], 1)
        self.assertIsNone(result["result"])
        self.assertTrue(Path(result["stdout_log"]).exists())
        self.assertTrue(Path(result["stderr_log"]).exists())
        self.assertEqual(Path(result["stderr_log"]).read_text(encoding="utf-8"), "failure details")
        self.assertFalse(claude_code_mcp.SESSIONS_FILE.exists())

    def test_context_limit_rotates_session_and_retries_once(self) -> None:
        old_session_id = str(uuid.uuid4())
        claude_code_mcp.save_session(str(self.root / "project"), old_session_id)
        responses = iter(
            [
                (
                    json.dumps(
                        {
                            "is_error": True,
                            "result": "API Error: maximum context length exceeded",
                        }
                    ),
                    "",
                    1,
                ),
                (
                    json.dumps(
                        {
                            "is_error": False,
                            "structured_output": {
                                "summary": "新会话完成",
                                "changed_files": [],
                                "tests": [],
                                "blockers": [],
                            },
                        }
                    ),
                    "",
                    0,
                ),
            ]
        )

        def run_process(command, stdout, stderr, **kwargs):
            content, error, exit_code = next(responses)
            self.commands.append(command)
            stdout.write(content.encode())
            stderr.write(error.encode())
            return SimpleNamespace(returncode=exit_code)

        with patch.object(claude_code_mcp.subprocess, "run", run_process):
            result = claude_code_mcp.run_claude("完成任务", str(self.root / "project"))

        new_session_id = next(
            iter(json.loads(claude_code_mcp.SESSIONS_FILE.read_text(encoding="utf-8")).values())
        )
        self.assertEqual(result["status"], "completed")
        self.assertTrue(result["session_reset"])
        self.assertNotEqual(new_session_id, old_session_id)
        self.assertIn("--resume", self.commands[0])
        self.assertIn(old_session_id, self.commands[0])
        self.assertIn("--session-id", self.commands[1])
        self.assertIn(new_session_id, self.commands[1])
        self.assertTrue(Path(result["context_limit_stdout_log"]).exists())

    def test_empty_prompt_does_not_start_claude(self) -> None:
        result = claude_code_mcp.run_claude("   ", str(self.root / "project"))

        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"], "Prompt must not be empty")
        self.assertFalse(claude_code_mcp.SESSIONS_FILE.exists())


if __name__ == "__main__":
    unittest.main()
