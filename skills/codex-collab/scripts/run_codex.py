#!/usr/bin/env python3
"""Thin wrapper for running local `codex exec` / `codex exec resume` sessions."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from datetime import datetime
from pathlib import Path
from typing import Any

MODE_TO_SANDBOX = {
    "implement": "workspace-write",
    "review": "read-only",
}
EFFORT_RE = re.compile(r"^[A-Za-z0-9_-]+$")
LABEL_UNSAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run codex exec/resume with structured artifacts and compact JSON stdout."
    )
    parser.add_argument("--mode", required=True, choices=sorted(MODE_TO_SANDBOX))
    parser.add_argument("--workdir", required=True, help="Target repository or git worktree path.")
    parser.add_argument("--prompt-file", help="Path to prompt file; reads stdin when omitted.")
    parser.add_argument("--resume", help="Existing Codex thread_id to continue.")
    parser.add_argument("--label", default="run", help="Short label appended to the auto output folder.")
    parser.add_argument("--out-dir", help="Explicit directory for prompt, events, stderr, and summary.")
    parser.add_argument("--model", help="Override model from Codex config.toml.")
    parser.add_argument("--effort", help="Override model_reasoning_effort from Codex config.toml.")
    parser.add_argument(
        "--add-dir",
        action="append",
        default=[],
        help="Additional writable directory forwarded via codex exec --add-dir (repeatable).",
    )
    return parser.parse_args(argv)


def sanitize_label(raw: str) -> str:
    cleaned = LABEL_UNSAFE_RE.sub("-", raw).strip(".-")
    while ".." in cleaned:
        cleaned = cleaned.replace("..", "-")
    return (cleaned[:48].rstrip(".-")) or "run"


def resolve_out_dir(explicit: str | None, label: str) -> Path:
    if explicit:
        out_dir = Path(explicit).expanduser().resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        return out_dir

    app_data = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    conv_id = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
    if app_data and conv_id and "/" not in conv_id and ".." not in conv_id:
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


def read_codex_defaults() -> tuple[str | None, str, str | None, str]:
    codex_home = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex")).expanduser()
    config_path = codex_home / "config.toml"
    if not config_path.is_file():
        return None, "default", None, "default"
    try:
        data = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return None, "config-unreadable", None, "config-unreadable"

    model = data.get("model") if isinstance(data.get("model"), str) else None
    effort = (
        data.get("model_reasoning_effort")
        if isinstance(data.get("model_reasoning_effort"), str)
        else None
    )
    return (
        model,
        "config" if model else "default",
        effort,
        "config" if effort else "default",
    )


def find_codex_binary() -> str | None:
    found = shutil.which("codex")
    if found:
        return found
    fallback = Path.home() / ".local" / "bin" / "codex"
    if fallback.is_file() and os.access(fallback, os.X_OK):
        return str(fallback)
    return None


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
    # In codex-cli, -C / -s / --add-dir belong to `exec` and must precede `resume`.
    cmd = [codex_bin, "exec", "-C", str(workdir), "-s", sandbox]
    for extra in add_dirs:
        cmd.extend(["--add-dir", str(extra)])
    if resume_id:
        cmd.extend(["resume", resume_id])
    if model:
        cmd.extend(["-m", model])
    if effort:
        cmd.extend(["-c", f"model_reasoning_effort={json.dumps(effort)}"])
    cmd.extend(["--json", "-o", str(last_message_file), "-"])
    return cmd


def summarize_events(events_file: Path, fallback_thread_id: str | None) -> dict[str, Any]:
    thread_id = fallback_thread_id
    usage: dict[str, Any] | None = None
    error_message: str | None = None
    malformed = 0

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
            elif event_type == "turn.completed" and isinstance(event.get("usage"), dict):
                usage = event["usage"]
            elif event_type == "turn.failed":
                err = event.get("error")
                if isinstance(err, dict) and isinstance(err.get("message"), str):
                    error_message = err["message"]
                elif isinstance(err, str):
                    error_message = err
            elif event_type == "error" and isinstance(event.get("message"), str):
                error_message = event["message"]

    return {
        "thread_id": thread_id,
        "usage": usage,
        "error": error_message,
        "malformed_event_lines": malformed,
    }


def tail_text(path: Path, limit: int = 400) -> str | None:
    if not path.is_file():
        return None
    content = path.read_text(encoding="utf-8", errors="replace").strip()
    if not content:
        return None
    return content[-limit:]


def emit_error(message: str, exit_code: int) -> int:
    print(json.dumps({"ok": False, "exit_code": exit_code, "error": message}, ensure_ascii=False))
    return exit_code


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    workdir = Path(args.workdir).expanduser().resolve()
    if not workdir.is_dir():
        return emit_error(f"Working directory does not exist: {workdir}", 2)

    add_dirs: list[Path] = []
    for raw_dir in args.add_dir:
        extra = Path(raw_dir).expanduser().resolve()
        if not extra.is_dir():
            return emit_error(f"--add-dir directory does not exist: {extra}", 2)
        add_dirs.append(extra)

    resume_id: str | None = None
    if args.resume is not None:
        resume_id = args.resume.strip()
        if not resume_id or resume_id.startswith("-"):
            return emit_error("Invalid --resume thread_id.", 2)

    if args.model is not None and (not args.model.strip() or args.model.strip().startswith("-")):
        return emit_error("Invalid --model value.", 2)

    if args.effort is not None and not EFFORT_RE.match(args.effort):
        return emit_error("Invalid --effort value; expected letters, digits, '_' or '-'.", 2)

    try:
        prompt_text, prompt_src = load_prompt(args.prompt_file)
    except (OSError, ValueError) as exc:
        return emit_error(str(exc), 2)

    codex_bin = find_codex_binary()
    if not codex_bin:
        return emit_error("codex CLI not found in PATH or ~/.local/bin/codex.", 127)

    cfg_model, cfg_model_src, cfg_effort, cfg_effort_src = read_codex_defaults()
    model_override = args.model.strip() if args.model else None
    effort_override = args.effort
    sandbox = MODE_TO_SANDBOX[args.mode]

    out_dir = resolve_out_dir(args.out_dir, args.label)
    prompt_file = out_dir / "prompt.md"
    if prompt_src is None or prompt_src != prompt_file.resolve():
        prompt_file.write_text(prompt_text, encoding="utf-8")
    events_file = out_dir / "events.jsonl"
    stderr_file = out_dir / "stderr.log"
    last_message_file = out_dir / "last-message.md"
    meta_file = out_dir / "meta.json"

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

    started = time.monotonic()
    with (
        events_file.open("w", encoding="utf-8") as events_out,
        stderr_file.open("w", encoding="utf-8") as stderr_out,
    ):
        completed = subprocess.run(
            cmd,
            input=prompt_text,
            stdout=events_out,
            stderr=stderr_out,
            text=True,
            cwd=workdir,
            check=False,
        )
    duration = round(time.monotonic() - started, 2)

    parsed = summarize_events(events_file, fallback_thread_id=resume_id)
    error_message = parsed["error"]
    if completed.returncode != 0 and not error_message:
        error_message = tail_text(stderr_file) or f"codex exited with status {completed.returncode}"

    summary: dict[str, Any] = {
        "ok": completed.returncode == 0,
        "mode": args.mode,
        "sandbox": sandbox,
        "resumed": resume_id is not None,
        "thread_id": parsed["thread_id"],
        "model": model_override or cfg_model,
        "model_source": "cli" if model_override else cfg_model_src,
        "reasoning_effort": effort_override or cfg_effort,
        "effort_source": "cli" if effort_override else cfg_effort_src,
        "workdir": str(workdir),
        "exit_code": completed.returncode,
        "duration_seconds": duration,
        "usage": parsed["usage"],
        "error": error_message,
        "malformed_event_lines": parsed["malformed_event_lines"],
        "out_dir": str(out_dir),
        "prompt_file": str(prompt_file),
        "last_message_file": str(last_message_file),
        "events_file": str(events_file),
        "stderr_file": str(stderr_file),
    }
    meta_file.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return completed.returncode


if __name__ == "__main__":
    raise SystemExit(main())
