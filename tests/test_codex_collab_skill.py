from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
SKILL_ROOT = ROOT / "skills" / "codex-collab"
SCRIPT = SKILL_ROOT / "scripts" / "run_codex.py"


FAKE_CODEX = f"""#!{sys.executable}
import json
import os
import sys
from pathlib import Path

argv = sys.argv[1:]
stdin_text = sys.stdin.read()

out_file = None
for i, token in enumerate(argv):
    if token in ("-o", "--output-last-message") and i + 1 < len(argv):
        out_file = Path(argv[i + 1])

record_path = os.environ.get("FAKE_CODEX_RECORD")
if record_path:
    Path(record_path).write_text(
        json.dumps({{"argv": argv, "cwd": os.getcwd(), "stdin": stdin_text}}, ensure_ascii=False),
        encoding="utf-8",
    )

scenario = os.environ.get("FAKE_CODEX_SCENARIO", "ok")
if scenario == "ok":
    print(json.dumps({{"type": "thread.started", "thread_id": "01a26077-63c9-7bc2-976d-07687a52d646"}}))
    print(json.dumps({{"type": "turn.started"}}))
    print(json.dumps({{
        "type": "turn.completed",
        "usage": {{"input_tokens": 1200, "cached_input_tokens": 800, "output_tokens": 150}},
    }}))
    if out_file:
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_text("实施完成：一切正常。\\n", encoding="utf-8")
    sys.exit(0)

if scenario == "resume_no_thread_event":
    print(json.dumps({{"type": "turn.started"}}))
    print(json.dumps({{"type": "turn.completed", "usage": {{"input_tokens": 300, "output_tokens": 60}}}}))
    if out_file:
        out_file.write_text("续跑修复完成。\\n", encoding="utf-8")
    sys.exit(0)

if scenario == "turn_failed":
    print("not-valid-json-line")
    print(json.dumps({{"type": "thread.started", "thread_id": "01a26077-fail-0000-0000-000000000001"}}))
    print(json.dumps({{"type": "turn.failed", "error": {{"message": "sandbox denied index.lock"}}}}))
    print("stderr failure detail", file=sys.stderr)
    sys.exit(1)

sys.exit(9)
"""


def load_frontmatter(path: Path) -> tuple[dict, str]:
    text = path.read_text(encoding="utf-8")
    match = re.match(r"\A---\n(.*?)\n---\n", text, re.DOTALL)
    if not match:
        raise AssertionError(f"missing YAML frontmatter: {path}")
    return yaml.safe_load(match.group(1)), text[match.end() :]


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

    def test_frontmatter_and_internal_links(self) -> None:
        skill_md = SKILL_ROOT / "SKILL.md"
        lines = skill_md.read_text(encoding="utf-8").splitlines()
        self.assertLessEqual(len(lines), 220)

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

    def test_core_guardrails_present(self) -> None:
        body = (SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("git commit", body)
        self.assertIn("run_codex.py", body)
        self.assertIn("PR审查指南", body)
        self.assertIn("code-change-review", body)
        self.assertIn("scratch/codex-collab", body)


class RunCodexScriptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.workdir = self.base / "repo-wt"
        self.workdir.mkdir()
        self.bin_dir = self.base / "bin"
        self.bin_dir.mkdir()
        self.fake_codex = self.bin_dir / "codex"
        self.fake_codex.write_text(FAKE_CODEX, encoding="utf-8")
        self.fake_codex.chmod(self.fake_codex.stat().st_mode | stat.S_IEXEC)
        self.codex_home = self.base / "codex-home"
        self.codex_home.mkdir()
        (self.codex_home / "config.toml").write_text(
            'model = "gpt-6.2-sol"\n'
            'model_reasoning_effort = "xhigh"\n'
            'api_key = "secret-must-not-leak"\n',
            encoding="utf-8",
        )
        self.app_data = self.base / "agy-data"
        self.record = self.base / "record.json"

    def make_env(
        self,
        *,
        include_fake_bin: bool = True,
        include_agy: bool = True,
        scenario: str = "ok",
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
        return env

    def run_cli(
        self,
        args: list[str],
        *,
        stdin_text: str | None = None,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            input=stdin_text,
            capture_output=True,
            text=True,
            env=env or self.make_env(),
            check=False,
        )

    def test_implement_mode_defaults_to_conversation_scratch_and_hides_secrets(self) -> None:
        proc = self.run_cli(
            ["--mode", "implement", "--workdir", str(self.workdir), "--label", "row22-fix"],
            stdin_text="请先核对方案再做最小修复。\n",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertNotIn("secret-must-not-leak", proc.stdout + proc.stderr)

        summary = json.loads(proc.stdout)
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["mode"], "implement")
        self.assertEqual(summary["sandbox"], "workspace-write")
        self.assertFalse(summary["resumed"])
        self.assertEqual(summary["thread_id"], "01a26077-63c9-7bc2-976d-07687a52d646")
        self.assertEqual(summary["model"], "gpt-6.2-sol")
        self.assertEqual(summary["model_source"], "config")
        self.assertEqual(summary["reasoning_effort"], "xhigh")
        self.assertEqual(summary["effort_source"], "config")
        self.assertEqual(summary["usage"]["input_tokens"], 1200)

        out_dir = Path(summary["out_dir"]).resolve()
        expected_parent = (
            self.app_data / "brain" / "conv-123" / "scratch" / "codex-collab"
        ).resolve()
        self.assertEqual(out_dir.parent, expected_parent)
        self.assertTrue(out_dir.name.endswith("-row22-fix"))
        self.assertEqual(Path(summary["prompt_file"]).read_text(encoding="utf-8"), "请先核对方案再做最小修复。\n")
        self.assertEqual(Path(summary["last_message_file"]).read_text(encoding="utf-8"), "实施完成：一切正常。\n")
        meta_text = (out_dir / "meta.json").read_text(encoding="utf-8")
        self.assertNotIn("secret-must-not-leak", meta_text)

        recorded = json.loads(self.record.read_text(encoding="utf-8"))
        self.assertEqual(Path(recorded["cwd"]).resolve(), self.workdir.resolve())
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

    def test_review_mode_supports_prompt_file_add_dir_and_overrides(self) -> None:
        prompt_path = self.base / "input-prompt.md"
        prompt_path.write_text("请只读审查当前分支。\n", encoding="utf-8")
        extra_dir = self.base / "extra"
        extra_dir.mkdir()
        custom_out = self.base / "custom-out"

        proc = self.run_cli(
            [
                "--mode",
                "review",
                "--workdir",
                str(self.workdir),
                "--prompt-file",
                str(prompt_path),
                "--add-dir",
                str(extra_dir),
                "--model",
                "gpt-6.2-sol",
                "--effort",
                "high",
                "--out-dir",
                str(custom_out),
            ]
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        summary = json.loads(proc.stdout)
        self.assertEqual(summary["sandbox"], "read-only")
        self.assertEqual(summary["model_source"], "cli")
        self.assertEqual(summary["reasoning_effort"], "high")
        self.assertEqual(summary["effort_source"], "cli")
        self.assertEqual(Path(summary["out_dir"]).resolve(), custom_out.resolve())

        recorded = json.loads(self.record.read_text(encoding="utf-8"))
        self.assertEqual(
            recorded["argv"],
            [
                "exec",
                "-C",
                str(self.workdir.resolve()),
                "-s",
                "read-only",
                "--add-dir",
                str(extra_dir.resolve()),
                "-m",
                "gpt-6.2-sol",
                "-c",
                'model_reasoning_effort="high"',
                "--json",
                "-o",
                str(custom_out.resolve() / "last-message.md"),
                "-",
            ],
        )

    def test_resume_places_parent_options_before_resume_subcommand(self) -> None:
        thread_id = "01a26495-0e6a-7fc1-8227-a9d483a2a78a"
        proc = self.run_cli(
            [
                "--mode",
                "implement",
                "--workdir",
                str(self.workdir),
                "--resume",
                thread_id,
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
        self.assertLess(argv.index("-C"), resume_idx)
        self.assertLess(argv.index("-s"), resume_idx)
        self.assertEqual(argv[resume_idx : resume_idx + 2], ["resume", thread_id])
        self.assertEqual(argv[-1], "-")

    def test_failed_turn_reports_error_malformed_lines_and_exit_code(self) -> None:
        proc = self.run_cli(
            ["--mode", "implement", "--workdir", str(self.workdir)],
            stdin_text="请实现。\n",
            env=self.make_env(scenario="turn_failed"),
        )
        self.assertEqual(proc.returncode, 1)
        summary = json.loads(proc.stdout)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["exit_code"], 1)
        self.assertEqual(summary["thread_id"], "01a26077-fail-0000-0000-000000000001")
        self.assertIn("sandbox denied index.lock", summary["error"])
        self.assertEqual(summary["malformed_event_lines"], 1)
        self.assertTrue((Path(summary["out_dir"]) / "meta.json").is_file())

    def test_label_is_sanitized_and_non_antigravity_falls_back_to_tmp(self) -> None:
        proc = self.run_cli(
            [
                "--mode",
                "review",
                "--workdir",
                str(self.workdir),
                "--label",
                "../../evil path!",
            ],
            stdin_text="审查。\n",
            env=self.make_env(include_agy=False),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        summary = json.loads(proc.stdout)
        out_dir = Path(summary["out_dir"]).resolve()
        expected_parent = (self.base / "tmp" / "codex-collab").resolve()
        self.assertEqual(out_dir.parent, expected_parent)
        self.assertNotIn("..", out_dir.name)

    def test_input_validation_and_missing_binary(self) -> None:
        bad_dir = self.run_cli(
            ["--mode", "review", "--workdir", str(self.base / "missing")],
            stdin_text="审查。\n",
        )
        self.assertEqual(bad_dir.returncode, 2)

        empty_prompt = self.run_cli(
            ["--mode", "review", "--workdir", str(self.workdir)],
            stdin_text="   \n",
        )
        self.assertEqual(empty_prompt.returncode, 2)

        bad_effort = self.run_cli(
            ["--mode", "review", "--workdir", str(self.workdir), "--effort", 'high";bad'],
            stdin_text="审查。\n",
        )
        self.assertEqual(bad_effort.returncode, 2)

        no_bin = self.run_cli(
            ["--mode", "review", "--workdir", str(self.workdir)],
            stdin_text="审查。\n",
            env=self.make_env(include_fake_bin=False),
        )
        self.assertEqual(no_bin.returncode, 127)
        self.assertFalse(json.loads(no_bin.stdout)["ok"])


if __name__ == "__main__":
    unittest.main()
