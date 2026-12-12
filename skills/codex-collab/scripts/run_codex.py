#!/usr/bin/env python3
"""Thin wrapper for running local `codex exec` / `codex exec resume` sessions."""

from __future__ import annotations

import argparse
from contextlib import ExitStack
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any

MODE_TO_SANDBOX = {
    "implement": "workspace-write",
    "review": "read-only",
}
LABEL_UNSAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")


class JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        emit_error(message, 2)
        raise SystemExit(2)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = JsonArgumentParser(
        description="Run codex exec/resume with process-group cleanup, isolated env, and compact JSON stdout."
    )
    parser.add_argument("--mode", required=True, choices=sorted(MODE_TO_SANDBOX))
    parser.add_argument("--workdir", required=True, help="Target repository or git worktree path.")
    parser.add_argument("--prompt-file", help="Path to prompt file; reads stdin when omitted.")
    parser.add_argument("--resume", help="Existing Codex thread_id to continue.")
    parser.add_argument("--label", default="run", help="Short label appended to the auto output folder.")
    parser.add_argument("--out-dir", help="Explicit directory for prompt, events, stderr, and summary.")
    parser.add_argument("--model", help="Optional model override; omitted inherits Codex config/default.")
    parser.add_argument("--effort", help="Optional reasoning effort override; omitted inherits Codex default.")
    parser.add_argument("--timeout", type=float, help="Optional timeout in seconds; terminates process group.")
    parser.add_argument(
        "--add-dir",
        action="append",
        default=[],
        help="Additional writable directory for implement mode (repeatable; forbidden in review mode and for .git).",
    )
    return parser.parse_args(argv)


def sanitize_label(raw: str) -> str:
    cleaned = LABEL_UNSAFE_RE.sub("-", raw).strip(".-")
    while ".." in cleaned:
        cleaned = cleaned.replace("..", "-")
    return (cleaned[:48].rstrip(".-")) or "run"


def is_within(path: Path, parent: Path) -> bool:
    try:
        return os.path.commonpath([str(path), str(parent)]) == str(parent)
    except ValueError:
        return False


def resolve_git_metadata_dirs(workdir: Path) -> list[Path]:
    dot_git: Path | None = None
    for candidate in (workdir, *workdir.parents):
        probe = candidate / ".git"
        if probe.exists():
            dot_git = probe
            break
    if dot_git is None:
        return []

    blocked: list[Path] = []
    if dot_git.is_dir():
        blocked.append(dot_git.resolve())
        return blocked
    if dot_git.is_file():
        try:
            first_line = dot_git.read_text(encoding="utf-8", errors="replace").splitlines()[0]
        except (OSError, IndexError):
            return blocked
        if first_line.startswith("gitdir:"):
            raw = first_line[len("gitdir:") :].strip()
            gitdir = Path(raw)
            if not gitdir.is_absolute():
                gitdir = dot_git.parent / gitdir
            resolved = gitdir.resolve()
            blocked.append(resolved)
            commondir_file = resolved / "commondir"
            if commondir_file.is_file():
                try:
                    raw_common = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    raw_common = ""
                if raw_common:
                    common = Path(raw_common)
                    if not common.is_absolute():
                        common = resolved / common
                    blocked.append(common.resolve())
            elif resolved.parent.name == "worktrees" and resolved.parent.parent.name == ".git":
                blocked.append(resolved.parent.parent.resolve())
    return blocked


def resolve_out_dir(explicit: str | None, label: str) -> Path:
    if explicit:
        out_dir = Path(explicit).expanduser().resolve()
        if out_dir.exists() and not out_dir.is_dir():
            raise ValueError(f"--out-dir is not a directory: {out_dir}")
        out_dir.mkdir(parents=True, exist_ok=True)
        return out_dir

    app_data = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    conv_id = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
    if app_data and conv_id and "/" not in conv_id and "\\" not in conv_id and ".." not in conv_id:
        root = Path(app_data).expanduser() / "brain" / conv_id / "scratch" / "codex-collab"
    else:
        root = Path(tempfile.gettempdir()) / "codex-collab"
    root.mkdir(parents=True, exist_ok=True)

    stem = f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{sanitize_label(label)}"
    for index in range(1, 1000):
        candidate = root / (stem if index == 1 else f"{stem}-{index}")
        try:
            candidate.mkdir(parents=False, exist_ok=False)
            return candidate.resolve()
        except FileExistsError:
            continue
    raise RuntimeError(f"Could not allocate unique output directory under {root}")


def find_codex_binary() -> str | None:
    found = shutil.which("codex")
    if found:
        return found
    fallback = Path.home() / ".local" / "bin" / "codex"
    if fallback.is_file() and os.access(fallback, os.X_OK):
        return str(fallback)
    return None


def validate_token(name: str, raw: str | None) -> str | None:
    if raw is None:
        return None
    val = raw.strip()
    if not val or val.startswith("-") or any(ch.isspace() or ord(ch) < 32 for ch in val):
        raise ValueError(f"Invalid {name} value.")
    return val


def load_prompt(prompt_file: str | None) -> tuple[str, Path | None]:
    if prompt_file:
        path = Path(prompt_file).expanduser().resolve()
        if not path.is_file():
            raise ValueError(f"Prompt file not found: {path}")
        text = path.read_text(encoding="utf-8")
    else:
        if sys.stdin.isatty():
            raise ValueError("Provide --prompt-file or pipe prompt text on stdin.")
        text = sys.stdin.read()
        path = None
    if not text.strip():
        raise ValueError("Prompt text is empty.")
    return text, path


def build_command(
    *,
    codex_bin: str,
    workdir: Path,
    sandbox: str,
    add_dirs: list[Path],
    resume_id: str | None,
    model: str | None,
    effort: str | None,
    last_message_file: Path,
) -> list[str]:
    # Parent `exec` options precede `resume`; `resume` options precede SESSION_ID per CLI usage.
    cmd = [codex_bin, "exec", "-C", str(workdir), "-s", sandbox]
    for extra in add_dirs:
        cmd.extend(["--add-dir", str(extra)])
    if resume_id:
        cmd.append("resume")
    if model:
        cmd.extend(["-m", model])
    if effort:
        cmd.extend(["-c", f"model_reasoning_effort={json.dumps(effort)}"])
    cmd.extend(["--json", "-o", str(last_message_file)])
    if resume_id:
        cmd.append(resume_id)
    cmd.append("-")
    return cmd


def summarize_events(events_file: Path, fallback_thread_id: str | None) -> dict[str, Any]:
    thread_id = fallback_thread_id
    usage: dict[str, Any] | None = None
    error_message: str | None = None
    warnings: list[str] = []
    turn_failed = False
    malformed = 0

    if not events_file.is_file():
        return {
            "thread_id": thread_id,
            "usage": None,
            "error": None,
            "warnings": [],
            "turn_failed": False,
            "malformed_event_lines": 0,
        }

    with events_file.open("r", encoding="utf-8", errors="replace") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                malformed += 1
                continue
            if not isinstance(event, dict):
                malformed += 1
                continue

            event_type = event.get("type")
            if event_type == "thread.started":
                started_id = event.get("thread_id") or event.get("session_id")
                if isinstance(started_id, str) and started_id:
                    thread_id = started_id
            elif event_type == "turn.completed":
                error_message = None
                if isinstance(event.get("usage"), dict):
                    usage = event["usage"]
            elif event_type == "turn.failed":
                turn_failed = True
                err = event.get("error")
                if isinstance(err, dict) and isinstance(err.get("message"), str):
                    error_message = err["message"]
                elif isinstance(err, str):
                    error_message = err
                else:
                    error_message = "Codex turn failed."
            elif event_type == "error" and isinstance(event.get("message"), str):
                warnings.append(event["message"])
                error_message = event["message"]

    return {
        "thread_id": thread_id,
        "usage": usage,
        "error": error_message,
        "warnings": warnings,
        "turn_failed": turn_failed,
        "malformed_event_lines": malformed,
    }


def tail_text(path: Path, limit: int = 400) -> str | None:
    if not path.is_file():
        return None
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 4096))
            raw = handle.read()
    except OSError:
        return None
    content = raw.decode("utf-8", errors="replace").strip()
    return content[-limit:] if content else None


class _SignalStop(BaseException):
    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


def _pgroup_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return False
    return True


def terminate_process_group(proc: subprocess.Popen[Any], grace_seconds: float = 5.0) -> None:
    pgid = proc.pid
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    deadline = time.monotonic() + grace_seconds
    while time.monotonic() < deadline:
        if proc.poll() is not None and not _pgroup_alive(pgid):
            return
        time.sleep(0.05)
    if proc.poll() is None or _pgroup_alive(pgid):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        pass


def emit_error(message: str, exit_code: int) -> int:
    print(json.dumps({"ok": False, "exit_code": exit_code, "error": message}, ensure_ascii=False))
    return exit_code


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    workdir = Path(args.workdir).expanduser().resolve()
    if not workdir.is_dir():
        return emit_error(f"Working directory does not exist: {workdir}", 2)

    if args.timeout is not None and (not math.isfinite(args.timeout) or args.timeout <= 0):
        return emit_error("--timeout must be a finite positive number of seconds.", 2)

    if args.mode == "review" and args.add_dir:
        return emit_error("--add-dir is not allowed in review mode.", 2)

    git_dirs = resolve_git_metadata_dirs(workdir)
    add_dirs: list[Path] = []
    for raw_dir in args.add_dir:
        extra = Path(raw_dir).expanduser().resolve()
        if not extra.is_dir():
            return emit_error(f"--add-dir directory does not exist: {extra}", 2)
        if ".git" in extra.parts or any(
            is_within(extra, gd) or is_within(gd, extra) for gd in git_dirs
        ):
            return emit_error(f"--add-dir must not grant write access to Git metadata: {extra}", 2)
        add_dirs.append(extra)

    try:
        resume_id = validate_token("--resume", args.resume)
        model_override = validate_token("--model", args.model)
        effort_override = validate_token("--effort", args.effort)
        prompt_text, prompt_src = load_prompt(args.prompt_file)
    except (OSError, ValueError) as exc:
        return emit_error(str(exc), 2)

    codex_bin = find_codex_binary()
    if not codex_bin:
        return emit_error("codex CLI not found in PATH or ~/.local/bin/codex.", 127)

    sandbox = MODE_TO_SANDBOX[args.mode]
    try:
        out_dir = resolve_out_dir(args.out_dir, args.label)
        prompt_file = out_dir / "prompt.md"
        if prompt_src is None or prompt_src != prompt_file.resolve():
            prompt_file.write_text(prompt_text, encoding="utf-8")
        events_file = out_dir / "events.jsonl"
        stderr_file = out_dir / "stderr.log"
        last_message_file = out_dir / "last-message.md"
        meta_file = out_dir / "meta.json"
        last_message_file.unlink(missing_ok=True)
    except (OSError, ValueError, RuntimeError) as exc:
        return emit_error(str(exc), 2)

    cmd = build_command(
        codex_bin=codex_bin,
        workdir=workdir,
        sandbox=sandbox,
        add_dirs=add_dirs,
        resume_id=resume_id,
        model=model_override,
        effort=effort_override,
        last_message_file=last_message_file,
    )
    child_env = {k: v for k, v in os.environ.items() if not k.startswith("ANTIGRAVITY_")}

    started = time.monotonic()
    received_signal: int | None = None
    timed_out = False
    proc: subprocess.Popen[Any] | None = None

    def handle_signal(signum: int, _frame: Any) -> None:
        raise _SignalStop(signum)

    prev_sigterm = signal.signal(signal.SIGTERM, handle_signal)
    prev_sigint = signal.signal(signal.SIGINT, handle_signal)

    try:
        with ExitStack() as stack:
            prompt_in = stack.enter_context(prompt_file.open("r", encoding="utf-8"))
            events_out = stack.enter_context(events_file.open("w", encoding="utf-8"))
            stderr_out = stack.enter_context(stderr_file.open("w", encoding="utf-8"))
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdin=prompt_in,
                    stdout=events_out,
                    stderr=stderr_out,
                    cwd=str(workdir),
                    env=child_env,
                    start_new_session=True,
                )
            except OSError as exc:
                return emit_error(f"Failed to launch codex CLI: {exc}", 126)

            meta_file.write_text(
                json.dumps(
                    {
                        "ok": False,
                        "status": "running",
                        "pid": proc.pid,
                        "mode": args.mode,
                        "sandbox": sandbox,
                        "resumed": resume_id is not None,
                        "thread_id": resume_id,
                        "workdir": str(workdir),
                        "out_dir": str(out_dir),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            print(f"codex-collab: started pid={proc.pid} out_dir={out_dir}", file=sys.stderr, flush=True)
            try:
                proc.wait(timeout=args.timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
                signal.signal(signal.SIGINT, signal.SIG_IGN)
                terminate_process_group(proc)
    except _SignalStop as exc:
        received_signal = exc.signum
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        if proc is not None:
            terminate_process_group(proc)
    finally:
        if proc is not None and (proc.poll() is None or _pgroup_alive(proc.pid)):
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            terminate_process_group(proc)
        signal.signal(signal.SIGTERM, prev_sigterm)
        signal.signal(signal.SIGINT, prev_sigint)

    duration = round(time.monotonic() - started, 2)
    parsed = summarize_events(events_file, fallback_thread_id=resume_id)
    last_message_exists = (
        last_message_file.is_file()
        and bool(last_message_file.read_text(encoding="utf-8", errors="replace").strip())
    )

    raw_rc = proc.returncode if proc is not None and proc.returncode is not None else 1
    if received_signal is not None:
        status = "terminated"
        exit_code = 128 + received_signal
        ok = False
        error_message = f"Terminated by signal {received_signal}."
    elif timed_out:
        status = "timed_out"
        exit_code = 124
        ok = False
        error_message = f"Timed out after {args.timeout}s."
    else:
        ok = raw_rc == 0 and not parsed["turn_failed"] and last_message_exists
        status = "completed" if ok else "failed"
        exit_code = 0 if ok else (raw_rc if raw_rc != 0 else 1)
        error_message = parsed["error"]
        if not ok and not error_message:
            if raw_rc == 0 and not last_message_exists:
                error_message = "codex exited 0 without writing a non-empty last-message.md."
            else:
                error_message = tail_text(stderr_file) or f"codex exited with status {raw_rc}"

    summary: dict[str, Any] = {
        "ok": ok,
        "status": status,
        "mode": args.mode,
        "sandbox": sandbox,
        "resumed": resume_id is not None,
        "thread_id": parsed["thread_id"],
        "model": model_override,
        "model_source": "cli" if model_override else "inherited",
        "reasoning_effort": effort_override,
        "effort_source": "cli" if effort_override else "inherited",
        "workdir": str(workdir),
        "exit_code": exit_code,
        "duration_seconds": duration,
        "usage": parsed["usage"],
        "error": error_message,
        "warnings": parsed["warnings"],
        "malformed_event_lines": parsed["malformed_event_lines"],
        "last_message_exists": last_message_exists,
        "out_dir": str(out_dir),
        "prompt_file": str(prompt_file),
        "last_message_file": str(last_message_file) if last_message_exists else None,
        "events_file": str(events_file),
        "stderr_file": str(stderr_file),
    }
    meta_file.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
