import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import loopdev  # noqa: E402


def _extract_gate_script() -> str:
    yml = (ROOT / "templates" / "stitch-automerge.yml").read_text(encoding="utf-8")
    m = re.search(r"<<'PY'\n(.*?)\n\s*PY\n", yml, re.S)
    assert m, "inline python gate script not found in templates/stitch-automerge.yml"
    return textwrap.dedent(m.group(1))


def _init_git_repo(path: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True, capture_output=True)


class LoopDevUnitTests(unittest.TestCase):
    def test_project_lock_prevents_concurrent_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            with loopdev.project_lock(state_dir, "demo") as first:
                self.assertTrue(first)
                with loopdev.project_lock(state_dir, "demo") as second:
                    self.assertFalse(second)
            with loopdev.project_lock(state_dir, "demo") as third:
                self.assertTrue(third)

    def test_compute_fingerprint_ignores_volatile_timestamps(self):
        a = {"generated_at_ms": 1, "watermarks": {"max_id": 10}, "errors": []}
        b = {"generated_at_ms": 99999, "watermarks": {"max_id": 10}, "errors": []}
        c = {"generated_at_ms": 99999, "watermarks": {"max_id": 11}, "errors": []}
        self.assertEqual(loopdev.compute_fingerprint(a), loopdev.compute_fingerprint(b))
        self.assertNotEqual(loopdev.compute_fingerprint(a), loopdev.compute_fingerprint(c))
        self.assertEqual(loopdev.compute_fingerprint({"fingerprint": "custom123"}), "custom123")
        self.assertEqual(
            loopdev.compute_fingerprint({"watermarks": {"x": 1}, "noise": 1}, ["watermarks"]),
            loopdev.compute_fingerprint({"watermarks": {"x": 1}, "noise": 2}, ["watermarks"]),
        )

    def test_check_ci_passed_falls_back_to_github_token_merged_pr(self):
        responses = {
            "repos/o/r/commits/mainsha/check-runs": {"check_runs": []},
            "repos/o/r/commits/mainsha/pulls": [
                {"number": 12, "merged_at": "2026-01-01T00:00:00Z", "head": {"sha": "prsha", "ref": "stitch/fix-ui"}}
            ],
            "repos/o/r/commits/prsha/check-runs": {
                "check_runs": [
                    {"id": 1, "name": "test", "status": "completed", "conclusion": "success"},
                    {"id": 2, "name": "auto-merge", "status": "completed", "conclusion": "success"},
                ]
            },
        }

        def fake_run(cmd, **_kwargs):
            return json.dumps(responses[cmd[2]])

        with mock.patch.object(loopdev, "_run", side_effect=fake_run):
            ok, reason = loopdev.check_ci_passed("o/r", "mainsha")
        self.assertTrue(ok)
        self.assertEqual(reason, "pr#12_ci_success")

    def test_deploy_failed_sha_prevents_infinite_rollback_loop(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            origin = root / "origin.git"
            repo = root / "repo"
            state_dir = root / "state"
            subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
            repo.mkdir()
            _init_git_repo(repo)
            (repo / "app.txt").write_text("v1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "v1"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "remote", "add", "origin", str(origin)], cwd=repo, check=True)
            subprocess.run(["git", "push", "-u", "origin", "main"], cwd=repo, check=True, capture_output=True)
            v1 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

            # Push v2 to origin, then reset local repo back to v1
            (repo / "app.txt").write_text("v2\n", encoding="utf-8")
            subprocess.run(["git", "commit", "-am", "v2"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "push", "origin", "main"], cwd=repo, check=True, capture_output=True)
            v2 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
            subprocess.run(["git", "reset", "--hard", v1], cwd=repo, check=True, capture_output=True)

            proj = {
                "name": "demo",
                "repo": str(repo),
                "gh_repo": "o/r",
                "deploy": {"cmd": "true"},
            }
            calls = []

            def flaky_deploy(deploy, repo_path):
                head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo_path, text=True).strip()
                calls.append(head)
                if head == v2:
                    raise RuntimeError("healthz failed")

            with (
                mock.patch.object(loopdev, "check_ci_passed", return_value=(True, "ci_success")),
                mock.patch.object(loopdev, "_apply_deploy", side_effect=flaky_deploy),
            ):
                # 1st attempt: deploys v2 -> fails -> rolls back to v1 -> records failed_sha=v2
                self.assertFalse(loopdev.deploy_project(proj, state_dir))
                self.assertEqual(calls, [v2, v1])
                self.assertEqual(loopdev.load_state(state_dir, "demo").get("failed_sha"), v2)
                self.assertEqual(subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip(), v1)

                # 2nd attempt on same failing v2: skipped immediately, zero rollback loop!
                self.assertTrue(loopdev.deploy_project(proj, state_dir))
                self.assertEqual(calls, [v2, v1])

    def test_public_url_timeout_does_not_trigger_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            origin = root / "origin.git"
            repo = root / "repo"
            state_dir = root / "state"
            subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
            repo.mkdir()
            _init_git_repo(repo)
            (repo / "app.txt").write_text("v1\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "v1"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "remote", "add", "origin", str(origin)], cwd=repo, check=True)
            subprocess.run(["git", "push", "-u", "origin", "main"], cwd=repo, check=True, capture_output=True)
            v1 = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

            proj = {
                "name": "demo",
                "repo": str(repo),
                "deploy": {"cmd": "true", "public_url": "https://example.invalid/"},
            }
            deploy_calls = []

            with (
                mock.patch.object(loopdev, "_apply_deploy", side_effect=lambda d, r: deploy_calls.append(1)),
                mock.patch.object(loopdev, "_probe_public_url", return_value="timed out"),
            ):
                self.assertTrue(loopdev.deploy_project(proj, state_dir))
            # Deployed once, NOT rolled back, and recorded as deployed
            self.assertEqual(len(deploy_calls), 1)
            self.assertEqual(loopdev.load_state(state_dir, "demo").get("last_deployed_sha"), v1)
            self.assertIn("WARN public_url_probe_failed", (state_dir / "demo.log").read_text(encoding="utf-8"))

    def test_sync_project_dedupes_and_respects_trigger_cooldown(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            proj = {
                "name": "demo",
                "sync": {
                    "workspace_id": "ws-1",
                    "audit_cmd": "echo '{}'",
                    "fingerprint_fields": ["watermarks"],
                    "trigger_loop": "loop-1",
                    "trigger_cooldown_min": 60,
                },
            }
            stitch_calls = []

            def fake_run(cmd, **_kwargs):
                if isinstance(cmd, str):
                    return json.dumps({"generated_at_ms": 1, "watermarks": {"ux": 5}})
                stitch_calls.append(cmd[:3])
                return json.dumps({"data": {"id": "ctx-1", "executionId": "exec-1"}})

            with mock.patch.object(loopdev, "_run", side_effect=fake_run):
                self.assertTrue(loopdev.sync_project(proj, state_dir))
                self.assertEqual(stitch_calls, [["stitch", "create", "context"], ["stitch", "generate", "insights"]])
                # Second call with identical watermark skips stitch completely
                self.assertTrue(loopdev.sync_project(proj, state_dir))
                self.assertEqual(len(stitch_calls), 2)


class AllowlistTemplateGateTests(unittest.TestCase):
    """Tests the exact inline Python gate shipped inside templates/stitch-automerge.yml."""

    def _run_gate(self, mutate_fn) -> tuple[int, str]:
        script = _extract_gate_script()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            origin = root / "origin.git"
            repo = root / "repo"
            subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
            repo.mkdir()
            _init_git_repo(repo)
            (repo / "web").mkdir()
            (repo / "tests").mkdir()
            (repo / "server").mkdir()
            (repo / ".github" / "workflows").mkdir(parents=True)
            (repo / "web" / "app.js").write_text("console.log('hi');\n", encoding="utf-8")
            (repo / "server" / "auth.py").write_text("AUTH = True\n", encoding="utf-8")
            (repo / "tests" / "test_ui_restraint.py").write_text(
                "def test_keep():\n    assert True\n", encoding="utf-8"
            )
            (repo / ".github" / "workflows" / "ci.yml").write_text("name: CI\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "base"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "remote", "add", "origin", str(origin)], cwd=repo, check=True)
            subprocess.run(["git", "push", "-u", "origin", "main"], cwd=repo, check=True, capture_output=True)

            subprocess.run(["git", "checkout", "-b", "stitch/polish"], cwd=repo, check=True, capture_output=True)
            mutate_fn(repo)
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "pr"], cwd=repo, check=True, capture_output=True)

            env = {
                **os.environ,
                "BASE_REF": "main",
                "ALLOWED_PREFIXES": "web/",
                "ADDITIVE_ONLY_FILES": "tests/test_ui_restraint.py",
                "MAX_FILES": "5",
                "MAX_LINES": "300",
            }
            res = subprocess.run([sys.executable, "-c", script], cwd=repo, env=env, capture_output=True, text=True)
            return res.returncode, res.stdout.strip()

    def test_allows_frontend_and_additive_restraint_test(self):
        def mutate(repo: Path):
            (repo / "web" / "app.js").write_text("console.log('hello');\n", encoding="utf-8")
            with (repo / "tests" / "test_ui_restraint.py").open("a", encoding="utf-8") as fh:
                fh.write("\ndef test_new_guard():\n    assert 1 == 1\n")

        rc, out = self._run_gate(mutate)
        self.assertEqual(rc, 0, out)

    def test_blocks_editing_or_emptying_restraint_test_body(self):
        def mutate(repo: Path):
            (repo / "tests" / "test_ui_restraint.py").write_text(
                "def test_keep():\n    pass\n", encoding="utf-8"
            )

        rc, out = self._run_gate(mutate)
        self.assertEqual(rc, 2)
        self.assertIn("只允许新增", out)

    def test_blocks_backend_dotfile_and_rename_bypass(self):
        rc_py, out_py = self._run_gate(lambda r: (r / "server" / "auth.py").write_text("AUTH = False\n"))
        self.assertEqual(rc_py, 2)
        self.assertIn("server/auth.py", out_py)

        rc_gh, out_gh = self._run_gate(lambda r: (r / ".github" / "workflows" / "ci.yml").write_text("name: Hack\n"))
        self.assertEqual(rc_gh, 2)
        self.assertIn(".github/workflows/ci.yml", out_gh)

        def rename_bypass(repo: Path):
            (repo / "web" / "app.js").rename(repo / "server" / "smuggled.js")

        rc_ren, out_ren = self._run_gate(rename_bypass)
        self.assertEqual(rc_ren, 2)
        self.assertIn("server/smuggled.js", out_ren)

    def test_blocks_size_cap_and_binary_files(self):
        rc_big, out_big = self._run_gate(
            lambda r: (r / "web" / "app.js").write_text("\n".join(f"const x{i} = {i};" for i in range(320)))
        )
        self.assertEqual(rc_big, 2)
        self.assertIn("超过上限", out_big)

        rc_bin, out_bin = self._run_gate(
            lambda r: (r / "web" / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
        )
        self.assertEqual(rc_bin, 2)
        self.assertIn("二进制", out_bin)


if __name__ == "__main__":
    unittest.main()
