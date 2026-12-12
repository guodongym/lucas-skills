from __future__ import annotations

import json
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
SKILL_ROOT = ROOT / "skills" / "codex-collab"
SCRIPT = SKILL_ROOT / "scripts" / "run_codex.py"


FAKE_CODEX = f"""#!{sys.executable}
import json
import os
import subprocess
import sys
import time
from pathlib import Path


def parse_fake_codex(argv):
    if not argv or argv[0] != "exec":
        raise ValueError("must start with exec")
    i = 1
    in_resume = False
    seen_session_id = False
    out_file = None
    prompt_arg = None
    session_id = None

    while i < len(argv):
        tok = argv[i]
        if tok == "resume" and not in_resume:
            in_resume = True
            i += 1
            continue

        if not in_resume and tok in ("-C", "-s", "--add-dir"):
            if i + 1 >= len(argv):
                raise ValueError(f"missing value for {{tok}}")
            i += 2
            continue

        if in_resume and tok in ("-C", "-s", "--add-dir"):
            raise ValueError(f"unexpected argument '{{tok}}' after resume")

        if tok in ("-m", "-c", "-o", "--output-last-message"):
            if in_resume and seen_session_id:
                raise ValueError(f"option '{{tok}}' must precede SESSION_ID")
            if i + 1 >= len(argv):
                raise ValueError(f"missing value for {{tok}}")
            if tok in ("-o", "--output-last-message"):
                out_file = Path(argv[i + 1])
            i += 2
            continue

        if tok == "--json":
            if in_resume and seen_session_id:
                raise ValueError("option '--json' must precede SESSION_ID")
            i += 1
            continue

        if tok.startswith("-") and tok != "-":
            raise ValueError(f"unknown option: {{tok}}")

        if in_resume and not seen_session_id:
            session_id = tok
            seen_session_id = True
            i += 1
            continue

        if prompt_arg is None:
            prompt_arg = tok
            i += 1
            continue

        raise ValueError(f"unexpected positional arg: {{tok}}")

    if prompt_arg != "-":
        raise ValueError("expected '-' stdin prompt marker")
    return out_file, session_id


argv = sys.argv[1:]
try:
    out_file, session_id = parse_fake_codex(argv)
except ValueError as exc:
    print(f"error: {{exc}}", file=sys.stderr)
    sys.exit(2)

stdin_text = sys.stdin.read()

record_path = os.environ.get("FAKE_CODEX_RECORD")
if record_path:
    Path(record_path).write_text(
        json.dumps(
            {{
                "argv": argv,
                "cwd": os.getcwd(),
                "stdin": stdin_text,
                "agy_env": sorted(k for k in os.environ if k.startswith("ANTIGRAVITY_")),
                "codex_home": os.environ.get("CODEX_HOME"),
            }},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

scenario = os.environ.get("FAKE_CODEX_SCENARIO", "ok")
if scenario == "ok":
    print(json.dumps({{"type": "thread.started", "thread_id": "01a26077-63c9-7bc2-976d-07687a52d646"}}), flush=True)
    print(json.dumps({{"type": "turn.started"}}), flush=True)
    print(json.dumps({{
        "type": "turn.completed",
        "usage": {{"input_tokens": 1200, "cached_input_tokens": 800, "output_tokens": 150}},
    }}), flush=True)
    if out_file:
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_text("实施完成：一切正常。\\n", encoding="utf-8")
    sys.exit(0)

if scenario == "transient_error_then_ok":
    print(json.dumps({{"type": "thread.started", "thread_id": "01a26077-retry-0000-0000-000000000001"}}), flush=True)
    print(json.dumps({{"type": "error", "message": "Reconnecting... 1/5"}}), flush=True)
    print(json.dumps({{"type": "turn.completed", "usage": {{"input_tokens": 500, "output_tokens": 80}}}}), flush=True)
    if out_file:
        out_file.write_text("重连后成功完成。\\n", encoding="utf-8")
    sys.exit(0)

if scenario == "resume_no_thread_event":
    print(json.dumps({{"type": "turn.started"}}), flush=True)
    print(json.dumps({{"type": "turn.completed", "usage": {{"input_tokens": 300, "output_tokens": 60}}}}), flush=True)
    if out_file:
        out_file.write_text("续跑修复完成。\\n", encoding="utf-8")
    sys.exit(0)

if scenario == "turn_failed":
    print("not-valid-json-line", flush=True)
    print(json.dumps({{"type": "thread.started", "thread_id": "01a26077-fail-0000-0000-000000000001"}}), flush=True)
    print(json.dumps({{"type": "turn.failed", "error": {{"message": "sandbox denied index.lock"}}}}), flush=True)
    print("stderr failure detail", file=sys.stderr, flush=True)
    sys.exit(1)

if scenario == "turn_failed_exit_zero":
    print(json.dumps({{"type": "thread.started", "thread_id": "01a26077-fail-0000-0000-000000000002"}}), flush=True)
    print(json.dumps({{"type": "turn.failed", "error": {{"message": "model stream aborted"}}}}), flush=True)
    sys.exit(0)

if scenario == "exit_zero_missing_last_message":
    print(json.dumps({{"type": "thread.started", "thread_id": "01a26077-empty-0000-0000-000000000003"}}), flush=True)
    print(json.dumps({{"type": "turn.completed", "usage": {{"input_tokens": 100, "output_tokens": 0}}}}), flush=True)
    sys.exit(0)

if scenario == "fail_without_writing_last_message":
    print("fatal cli crash", file=sys.stderr, flush=True)
    sys.exit(1)

if scenario == "sleep_with_child":
    print(json.dumps({{"type": "thread.started", "thread_id": "01a26077-hang-0000-0000-000000000099"}}), flush=True)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    child_pid_file = os.environ.get("FAKE_CHILD_PID_FILE")
    if child_pid_file:
        Path(child_pid_file).write_text(str(child.pid), encoding="utf-8")
    time.sleep(30)
    sys.exit(0)

sys.exit(9)
"""


def load_frontmatter(path: Path) -> tuple[dict, str]:
    text = path.read_text(encoding="utf-8")
    match = re.match(r"\A---\n(.*?)\n---\n", text, re.DOTALL)
    if not match:
        raise AssertionError(f"missing YAML frontmatter: {path}")
    return yaml.safe_load(match.group(1)), text[match.end() :]


def is_pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class CodexCollabSkillDocTests(unittest.TestCase):
    def test_layout_is_minimal_and_complete(self) -> None:
        self.assertEqual(
            {p.name for p in SKILL_ROOT.iterdir()},
            {"SKILL.md", "references", "scripts"},
        )
        self.assertEqual(
            {p.name for p in (SKILL_ROOT / "references").iterdir()},
            {"implement-prompt.md", "review-prompt.md"},
        )
        self.assertEqual(
            {p.name for p in (SKILL_ROOT / "scripts").iterdir() if p.name != "__pycache__"},
            {"run_codex.py"},
        )

    def test_frontmatter_support_boundary_and_internal_links(self) -> None:
        skill_md = SKILL_ROOT / "SKILL.md"
        lines = skill_md.read_text(encoding="utf-8").splitlines()
        self.assertLessEqual(len(lines), 160)

        frontmatter, body = load_frontmatter(skill_md)
        self.assertEqual(set(frontmatter), {"name", "description"})
        self.assertEqual(frontmatter["name"], "codex-collab")
        desc = frontmatter["description"]
        self.assertIn("Codex", desc)
        self.assertIn("handoff", desc)

        for target in re.findall(r"\[[^\]]+\]\(([^)]+)\)", body):
            if target.startswith(("http://", "https://", "#")):
                continue
            rel = target.split("#", 1)[0]
            resolved = (SKILL_ROOT / rel).resolve()
            self.assertTrue(
                resolved.is_relative_to(SKILL_ROOT.resolve()),
                f"link escapes skill root: {target}",
            )
            self.assertTrue(resolved.is_file(), f"broken relative link: {target}")

    def test_guardrails_and_no_private_repo_hardcoding(self) -> None:
        skill_body = (SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")
        review_tpl = (SKILL_ROOT / "references" / "review-prompt.md").read_text(encoding="utf-8")
        impl_tpl = (SKILL_ROOT / "references" / "implement-prompt.md").read_text(encoding="utf-8")

        for required in (
            "Support boundary",
            "Antigravity-only",
            "~/.codex/skills",
            "git commit",
            "MCP",
            "run_codex.py",
            "code-change-review",
            "scratch/codex-collab",
            "events.jsonl",
        ):
            self.assertIn(required, skill_body)

        # No private repository doc path hardcoded in general skill or templates
        for text in (skill_body, review_tpl, impl_tpl):
            self.assertNotIn("PR审查指南", text)
            self.assertNotIn("docs/研发规范/", text)

        # Incremental review template must cover uncommitted working tree deltas too
        self.assertIn("未提交", review_tpl)
        # Implement template must forbid external write MCP/plugins and capture baseline status
        self.assertIn("MCP", impl_tpl)
        self.assertIn("git status", impl_tpl)


class RunCodexScriptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.workdir = self.base / "repo-wt"
        self.workdir.mkdir()
        (self.workdir / ".git").mkdir()
        self.bin_dir = self.base / "bin"
        self.bin_dir.mkdir()
        self.fake_codex = self.bin_dir / "codex"
        self.fake_codex.write_text(FAKE_CODEX, encoding="utf-8")
        self.fake_codex.chmod(self.fake_codex.stat().st_mode | stat.S_IEXEC)
        self.codex_home = self.base / "codex-home"
        self.codex_home.mkdir()
        self.app_data = self.base / "agy-data"
        self.record = self.base / "record.json"

    def make_env(
        self,
        *,
        include_fake_bin: bool = True,
        include_agy: bool = True,
        scenario: str = "ok",
        extra: dict[str, str] | None = None,
    ) -> dict[str, str]:
        env = {
            "PATH": (
                f"{self.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"
                if include_fake_bin
                else "/usr/bin:/bin"
            ),
            "HOME": str(self.base / "empty-home"),
            "TMPDIR": str(self.base / "tmp"),
            "CODEX_HOME": str(self.codex_home),
            "FAKE_CODEX_RECORD": str(self.record),
            "FAKE_CODEX_SCENARIO": scenario,
        }
        (self.base / "empty-home").mkdir(exist_ok=True)
        (self.base / "tmp").mkdir(exist_ok=True)
        if include_agy:
            env["ANTIGRAVITY_APP_DATA_DIR"] = str(self.app_data)
            env["ANTIGRAVITY_CONVERSATION_ID"] = "conv-123"
            env["ANTIGRAVITY_CSRF_TOKEN"] = "secret-csrf-token"
            env["ANTIGRAVITY_LS_ADDRESS"] = "localhost:59999"
        if extra:
            env.update(extra)
        return env

    def run_cli(
        self,
        args: list[str],
        *,
        stdin_text: str | None = None,
        env: dict[str, str] | None = None,
        python_exe: str = sys.executable,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [python_exe, str(SCRIPT), *args],
            input=stdin_text,
            capture_output=True,
            text=True,
            env=env or self.make_env(),
            check=False,
        )

    def test_implement_mode_strips_antigravity_env_uses_scratch_and_reports_inherited(self) -> None:
        proc = self.run_cli(
            ["--mode", "implement", "--workdir", str(self.workdir), "--label", "row22-fix"],
            stdin_text="请先核对方案再做最小修复。\n",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("codex-collab: started", proc.stderr)
        self.assertNotIn("secret-csrf-token", proc.stdout + proc.stderr)

        summary = json.loads(proc.stdout)
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(summary["mode"], "implement")
        self.assertEqual(summary["sandbox"], "workspace-write")
        self.assertFalse(summary["resumed"])
        self.assertEqual(summary["thread_id"], "01a26077-63c9-7bc2-976d-07687a52d646")
        self.assertIsNone(summary["model"])
        self.assertEqual(summary["model_source"], "inherited")
        self.assertIsNone(summary["reasoning_effort"])
        self.assertEqual(summary["effort_source"], "inherited")
        self.assertTrue(summary["last_message_exists"])
        self.assertEqual(summary["warnings"], [])

        out_dir = Path(summary["out_dir"]).resolve()
        expected_parent = (
            self.app_data / "brain" / "conv-123" / "scratch" / "codex-collab"
        ).resolve()
        self.assertEqual(out_dir.parent, expected_parent)
        self.assertIn(str(out_dir), proc.stderr)

        recorded = json.loads(self.record.read_text(encoding="utf-8"))
        self.assertEqual(recorded["agy_env"], [])
        self.assertEqual(recorded["codex_home"], str(self.codex_home))
        self.assertEqual(
            recorded["argv"],
            [
                "exec",
                "-C",
                str(self.workdir.resolve()),
                "-s",
                "workspace-write",
                "--json",
                "-o",
                str(out_dir / "last-message.md"),
                "-",
            ],
        )

    def test_implement_allows_safe_add_dir_and_rejects_git_or_review_add_dir(self) -> None:
        extra_dir = self.base / "shared-build"
        extra_dir.mkdir()
        custom_out = self.base / "custom-out"
        prompt_path = self.base / "prompt.md"
        prompt_path.write_text("实施任务。\n", encoding="utf-8")

        ok_proc = self.run_cli(
            [
                "--mode",
                "implement",
                "--workdir",
                str(self.workdir),
                "--prompt-file",
                str(prompt_path),
                "--add-dir",
                str(extra_dir),
                "--model",
                "override-model",
                "--effort",
                "high",
                "--out-dir",
                str(custom_out),
            ]
        )
        self.assertEqual(ok_proc.returncode, 0, ok_proc.stderr + ok_proc.stdout)
        summary = json.loads(ok_proc.stdout)
        self.assertEqual(summary["model"], "override-model")
        self.assertEqual(summary["model_source"], "cli")
        self.assertEqual(summary["reasoning_effort"], "high")
        self.assertEqual(summary["effort_source"], "cli")

        # review mode must reject --add-dir
        review_add = self.run_cli(
            [
                "--mode",
                "review",
                "--workdir",
                str(self.workdir),
                "--add-dir",
                str(extra_dir),
            ],
            stdin_text="只读审查。\n",
        )
        self.assertEqual(review_add.returncode, 2)
        self.assertFalse(json.loads(review_add.stdout)["ok"])

        # implement mode must reject .git directory as --add-dir
        git_add = self.run_cli(
            [
                "--mode",
                "implement",
                "--workdir",
                str(self.workdir),
                "--add-dir",
                str(self.workdir / ".git"),
            ],
            stdin_text="实施。\n",
        )
        self.assertEqual(git_add.returncode, 2)
        self.assertFalse(json.loads(git_add.stdout)["ok"])

        # Linked worktree: reject gitdir, commondir, and parent dir containing main repo .git
        main_repo = self.base / "main-repo"
        wt_gitdir = main_repo / ".git" / "worktrees" / "wt1"
        wt_gitdir.mkdir(parents=True)
        (wt_gitdir / "commondir").write_text("../..\n", encoding="utf-8")
        linked_wt = main_repo / ".worktrees" / "wt1"
        linked_wt.mkdir(parents=True)
        (linked_wt / ".git").write_text(f"gitdir: {wt_gitdir}\n", encoding="utf-8")

        for blocked in (main_repo, main_repo / ".git", wt_gitdir):
            with self.subTest(blocked=blocked):
                res = self.run_cli(
                    [
                        "--mode",
                        "implement",
                        "--workdir",
                        str(linked_wt),
                        "--add-dir",
                        str(blocked),
                    ],
                    stdin_text="实施。\n",
                )
                self.assertEqual(res.returncode, 2)
                self.assertFalse(json.loads(res.stdout)["ok"])

        # Non-finite timeout is rejected with JSON exit 2
        nan_timeout = self.run_cli(
            ["--mode", "review", "--workdir", str(self.workdir), "--timeout", "nan"],
            stdin_text="审查。\n",
        )
        self.assertEqual(nan_timeout.returncode, 2)
        self.assertFalse(json.loads(nan_timeout.stdout)["ok"])

    def test_resume_places_parent_and_subcommand_options_per_official_cli_grammar(self) -> None:
        thread_id = "01a26495-0e6a-7fc1-8227-a9d483a2a78a"
        proc = self.run_cli(
            [
                "--mode",
                "implement",
                "--workdir",
                str(self.workdir),
                "--resume",
                thread_id,
                "--model",
                "cli-model",
                "--effort",
                "medium",
                "--label",
                "r2",
            ],
            stdin_text="请只修复 P1-01。\n",
            env=self.make_env(scenario="resume_no_thread_event"),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        summary = json.loads(proc.stdout)
        self.assertTrue(summary["resumed"])
        self.assertEqual(summary["thread_id"], thread_id)

        recorded = json.loads(self.record.read_text(encoding="utf-8"))
        argv = recorded["argv"]
        resume_idx = argv.index("resume")
        tid_idx = argv.index(thread_id)
        self.assertLess(argv.index("-C"), resume_idx)
        self.assertLess(argv.index("-s"), resume_idx)
        self.assertLess(resume_idx, argv.index("-m"))
        self.assertLess(argv.index("--json"), tid_idx)
        self.assertLess(argv.index("-o"), tid_idx)
        self.assertEqual(argv[-2:], [thread_id, "-"])

    def test_reuse_out_dir_clears_stale_last_message_and_handles_same_prompt_path(self) -> None:
        shared_out = self.base / "reused-out"
        first = self.run_cli(
            ["--mode", "review", "--workdir", str(self.workdir), "--out-dir", str(shared_out)],
            stdin_text="第一轮审查。\n",
            env=self.make_env(scenario="ok"),
        )
        self.assertEqual(first.returncode, 0, first.stderr + first.stdout)
        self.assertTrue((shared_out / "last-message.md").is_file())

        # Second run reuses prompt.md in-place and fails before writing last-message.md
        second = self.run_cli(
            [
                "--mode",
                "review",
                "--workdir",
                str(self.workdir),
                "--out-dir",
                str(shared_out),
                "--prompt-file",
                str(shared_out / "prompt.md"),
            ],
            env=self.make_env(scenario="fail_without_writing_last_message"),
        )
        self.assertEqual(second.returncode, 1)
        summary = json.loads(second.stdout)
        self.assertFalse(summary["ok"])
        self.assertFalse(summary["last_message_exists"])
        self.assertIsNone(summary["last_message_file"])
        self.assertFalse((shared_out / "last-message.md").exists())
        self.assertIn("fatal cli crash", summary["error"])

    def test_event_status_edge_cases(self) -> None:
        # 1. Transient error followed by turn.completed clears error and records warning
        retry_ok = self.run_cli(
            ["--mode", "review", "--workdir", str(self.workdir)],
            stdin_text="审查。\n",
            env=self.make_env(scenario="transient_error_then_ok"),
        )
        self.assertEqual(retry_ok.returncode, 0, retry_ok.stderr + retry_ok.stdout)
        s_retry = json.loads(retry_ok.stdout)
        self.assertTrue(s_retry["ok"])
        self.assertIsNone(s_retry["error"])
        self.assertEqual(s_retry["warnings"], ["Reconnecting... 1/5"])

        # 2. turn.failed with exit 0 must still fail
        zero_fail = self.run_cli(
            ["--mode", "review", "--workdir", str(self.workdir)],
            stdin_text="审查。\n",
            env=self.make_env(scenario="turn_failed_exit_zero"),
        )
        self.assertEqual(zero_fail.returncode, 1)
        s_zf = json.loads(zero_fail.stdout)
        self.assertFalse(s_zf["ok"])
        self.assertIn("model stream aborted", s_zf["error"])

        # 3. Exit 0 without writing last-message.md must fail
        missing_msg = self.run_cli(
            ["--mode", "review", "--workdir", str(self.workdir)],
            stdin_text="审查。\n",
            env=self.make_env(scenario="exit_zero_missing_last_message"),
        )
        self.assertEqual(missing_msg.returncode, 1)
        s_mm = json.loads(missing_msg.stdout)
        self.assertFalse(s_mm["ok"])
        self.assertFalse(s_mm["last_message_exists"])

        # 4. Real turn_failed + malformed JSON line
        failed = self.run_cli(
            ["--mode", "implement", "--workdir", str(self.workdir)],
            stdin_text="实现。\n",
            env=self.make_env(scenario="turn_failed"),
        )
        self.assertEqual(failed.returncode, 1)
        s_fail = json.loads(failed.stdout)
        self.assertFalse(s_fail["ok"])
        self.assertEqual(s_fail["malformed_event_lines"], 1)
        self.assertIn("sandbox denied index.lock", s_fail["error"])

    def test_timeout_and_sigterm_kill_child_process_group_and_preserve_thread_id(self) -> None:
        # Timeout case
        child_pid_file = self.base / "timeout-child.pid"
        timed_out = self.run_cli(
            ["--mode", "implement", "--workdir", str(self.workdir), "--timeout", "1"],
            stdin_text="长任务。\n",
            env=self.make_env(
                scenario="sleep_with_child",
                extra={"FAKE_CHILD_PID_FILE": str(child_pid_file)},
            ),
        )
        self.assertEqual(timed_out.returncode, 124)
        s_to = json.loads(timed_out.stdout)
        self.assertFalse(s_to["ok"])
        self.assertEqual(s_to["status"], "timed_out")
        self.assertEqual(s_to["thread_id"], "01a26077-hang-0000-0000-000000000099")
        self.assertTrue((Path(s_to["out_dir"]) / "meta.json").is_file())
        if child_pid_file.is_file():
            child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
            time.sleep(0.15)
            self.assertFalse(is_pid_alive(child_pid), f"orphan grandchild still alive: {child_pid}")

        # SIGTERM case
        sig_child_pid_file = self.base / "sigterm-child.pid"
        proc = subprocess.Popen(
            [sys.executable, str(SCRIPT), "--mode", "implement", "--workdir", str(self.workdir)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=self.make_env(
                scenario="sleep_with_child",
                extra={"FAKE_CHILD_PID_FILE": str(sig_child_pid_file)},
            ),
        )
        assert proc.stdin is not None
        proc.stdin.write("长任务 SIGTERM。\n")
        proc.stdin.close()

        deadline = time.monotonic() + 5.0
        while not sig_child_pid_file.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(sig_child_pid_file.is_file(), "fake codex did not spawn grandchild in time")
        child_pid = int(sig_child_pid_file.read_text(encoding="utf-8").strip())

        proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 128 + signal.SIGTERM, err)
        s_sig = json.loads(out)
        self.assertFalse(s_sig["ok"])
        self.assertEqual(s_sig["status"], "terminated")
        self.assertEqual(s_sig["thread_id"], "01a26077-hang-0000-0000-000000000099")
        time.sleep(0.15)
        self.assertFalse(is_pid_alive(child_pid), f"orphan grandchild survived SIGTERM: {child_pid}")

    def test_label_sanitization_json_errors_and_tmp_fallback(self) -> None:
        proc = self.run_cli(
            ["--mode", "review", "--workdir", str(self.workdir), "--label", "../../evil path!"],
            stdin_text="审查。\n",
            env=self.make_env(include_agy=False),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        out_dir = Path(json.loads(proc.stdout)["out_dir"]).resolve()
        self.assertEqual(out_dir.parent, (self.base / "tmp" / "codex-collab").resolve())
        self.assertNotIn("..", out_dir.name)

        # argparse errors must emit JSON on stdout
        bad_flag = self.run_cli(["--unknown-flag"])
        self.assertEqual(bad_flag.returncode, 2)
        self.assertFalse(json.loads(bad_flag.stdout)["ok"])

        # out-dir pointing to an existing regular file must emit JSON on stdout
        blocking_file = self.base / "not-a-dir"
        blocking_file.write_text("x", encoding="utf-8")
        bad_out = self.run_cli(
            ["--mode", "review", "--workdir", str(self.workdir), "--out-dir", str(blocking_file)],
            stdin_text="审查。\n",
        )
        self.assertEqual(bad_out.returncode, 2)
        self.assertFalse(json.loads(bad_out.stdout)["ok"])

        # Missing binary returns 127 JSON
        no_bin = self.run_cli(
            ["--mode", "review", "--workdir", str(self.workdir)],
            stdin_text="审查。\n",
            env=self.make_env(include_fake_bin=False),
        )
        self.assertEqual(no_bin.returncode, 127)
        self.assertFalse(json.loads(no_bin.stdout)["ok"])

    def test_system_python3_compatibility(self) -> None:
        sys_py = Path("/usr/bin/python3")
        if not sys_py.is_file():
            self.skipTest("/usr/bin/python3 not present")
        proc = self.run_cli(
            ["--mode", "review", "--workdir", str(self.workdir)],
            stdin_text="兼容性检查。\n",
            python_exe=str(sys_py),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertTrue(json.loads(proc.stdout)["ok"])


if __name__ == "__main__":
    unittest.main()
