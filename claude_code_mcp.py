import json
import os
import subprocess
import uuid
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP


ROOT = Path(__file__).resolve().parent
STATE_DIR = ROOT / "claude_state"
SESSIONS_FILE = STATE_DIR / "sessions.json"
LOG_DIR = ROOT / "claude_logs"
FINAL_SCHEMA = json.dumps(
    {
        "type": "object",
        "properties": {
            "summary": {"type": "string"},
            "changed_files": {"type": "array", "items": {"type": "string"}},
            "tests": {"type": "array", "items": {"type": "string"}},
            "blockers": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["summary", "changed_files", "tests", "blockers"],
        "additionalProperties": False,
    },
    separators=(",", ":"),
)

mcp = FastMCP("claude_code")


def normalized_cwd(cwd: str) -> str:
    return str(Path(cwd).resolve())


def npm_global_command(command_name: str, environment_name: str) -> str:
    configured_command = os.environ.get(environment_name)
    if configured_command:
        return configured_command
    if os.name != "nt":
        return command_name
    npm_command = "npm.cmd"
    npm_prefix = subprocess.check_output(
        [npm_command, "prefix", "-g"], text=True, encoding="utf-8"
    ).strip()
    return str(Path(npm_prefix) / f"{command_name}.cmd")


def load_sessions() -> dict[str, str]:
    if not SESSIONS_FILE.exists():
        return {}
    return json.loads(SESSIONS_FILE.read_text(encoding="utf-8"))


def session_for(cwd: str) -> tuple[str, bool]:
    sessions = load_sessions()
    key = normalized_cwd(cwd)
    if key in sessions:
        return sessions[key], True
    return str(uuid.uuid4()), False


def save_session(cwd: str, session_id: str) -> None:
    sessions = load_sessions()
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    sessions[normalized_cwd(cwd)] = session_id
    SESSIONS_FILE.write_text(
        json.dumps(sessions, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def command_for(session_id: str, resumed: bool) -> list[str]:
    command = [
        npm_global_command("claude", "CLAUDE_COMMAND"),
        "-p",
        "--output-format",
        "json",
        "--json-schema",
        FINAL_SCHEMA,
        "--permission-mode",
        "bypassPermissions",
    ]
    if resumed:
        command.extend(["--resume", session_id])
    else:
        command.extend(["--session-id", session_id])
    return command


def run_process(
    command: list[str], prompt: str, cwd: str, stdout_log: Path, stderr_log: Path
) -> subprocess.CompletedProcess[bytes]:
    with stdout_log.open("wb") as stdout_file, stderr_log.open("wb") as stderr_file:
        return subprocess.run(
            command,
            cwd=cwd,
            input=prompt.encode("utf-8"),
            stdout=stdout_file,
            stderr=stderr_file,
        )


def context_limit_reached(stdout_log: Path, stderr_log: Path) -> bool:
    output = "\n".join(
        path.read_text(encoding="utf-8", errors="replace")
        for path in (stdout_log, stderr_log)
        if path.exists()
    ).lower()
    return any(
        marker in output
        for marker in (
            "maximum context length",
            "prompt is too long",
            "conversation too long",
            "context window",
        )
    )


def parse_result(stdout_log: Path) -> dict[str, Any]:
    payload = json.loads(stdout_log.read_text(encoding="utf-8"))
    if payload.get("is_error"):
        raise ValueError(str(payload.get("result", "Claude Code failed")))
    result = payload.get("structured_output")
    required = {"summary", "changed_files", "tests", "blockers"}
    if not isinstance(result, dict) or set(result) != required:
        raise ValueError("Claude Code returned an unexpected JSON result")
    return result


@mcp.tool()
def run_claude(prompt: str, cwd: str) -> dict[str, Any]:
    """在指定工作目录中运行或继续运行 Claude Code。"""
    task_id = str(uuid.uuid4())
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    stdout_log = LOG_DIR / f"{task_id}.stdout.log"
    stderr_log = LOG_DIR / f"{task_id}.stderr.log"
    if not prompt.strip():
        stdout_log.touch()
        error = "Prompt must not be empty"
        stderr_log.write_text(error, encoding="utf-8")
        return {
            "status": "failed",
            "exit_code": None,
            "result": None,
            "stdout_log": str(stdout_log),
            "stderr_log": str(stderr_log),
            "error": error,
        }

    session_id, resumed = session_for(cwd)

    command = command_for(session_id, resumed)

    try:
        process = run_process(command, prompt, cwd, stdout_log, stderr_log)
    except OSError as error:
        if not stdout_log.exists():
            stdout_log.touch()
        if not stderr_log.exists():
            stderr_log.write_text(str(error), encoding="utf-8")
        return {
            "status": "failed",
            "exit_code": None,
            "result": None,
            "stdout_log": str(stdout_log),
            "stderr_log": str(stderr_log),
            "error": str(error),
        }

    replaced_session = False
    context_limit_stdout_log = None
    context_limit_stderr_log = None
    if resumed and context_limit_reached(stdout_log, stderr_log):
        context_limit_stdout_log = stdout_log
        context_limit_stderr_log = stderr_log
        session_id = str(uuid.uuid4())
        save_session(cwd, session_id)
        stdout_log = LOG_DIR / f"{task_id}.retry.stdout.log"
        stderr_log = LOG_DIR / f"{task_id}.retry.stderr.log"
        try:
            process = run_process(
                command_for(session_id, False), prompt, cwd, stdout_log, stderr_log
            )
            replaced_session = True
        except OSError as error:
            stdout_log.touch()
            stderr_log.write_text(str(error), encoding="utf-8")
            return {
                "status": "failed",
                "exit_code": None,
                "result": None,
                "stdout_log": str(stdout_log),
                "stderr_log": str(stderr_log),
                "context_limit_stdout_log": str(context_limit_stdout_log),
                "context_limit_stderr_log": str(context_limit_stderr_log),
                "session_reset": True,
                "error": str(error),
            }

    try:
        result = parse_result(stdout_log)
        parse_error = None
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as error:
        result = None
        parse_error = str(error)

    completed = process.returncode == 0 and result is not None
    if completed and not resumed:
        save_session(cwd, session_id)

    response: dict[str, Any] = {
        "status": "completed" if completed else "failed",
        "exit_code": process.returncode,
        "result": result,
        "stdout_log": str(stdout_log),
        "stderr_log": str(stderr_log),
    }
    if process.returncode != 0:
        response["error"] = f"Claude Code exited with code {process.returncode}"
    elif parse_error:
        response["error"] = parse_error
    if replaced_session:
        response["context_limit_stdout_log"] = str(context_limit_stdout_log)
        response["context_limit_stderr_log"] = str(context_limit_stderr_log)
        response["session_reset"] = True
    return response


if __name__ == "__main__":
    mcp.run(transport="stdio")
