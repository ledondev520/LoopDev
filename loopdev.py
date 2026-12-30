#!/usr/bin/env python3
"""LoopDev: lean multi-project Stitch Loop telemetry sync + guarded auto-deploy runner.

Zero external dependencies (Python 3.10+ stdlib only).
Config: ~/.config/loopdev/projects.json (override with --config or LOOPDEV_CONFIG).
State:  ~/.local/state/loopdev/         (override with --state-dir or LOOPDEV_STATE_DIR).
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import plistlib
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Iterator

DEFAULT_CONFIG = Path(os.environ.get("LOOPDEV_CONFIG", Path.home() / ".config" / "loopdev" / "projects.json"))
DEFAULT_STATE_DIR = Path(os.environ.get("LOOPDEV_STATE_DIR", Path.home() / ".local" / "state" / "loopdev"))
VOLATILE_AUDIT_KEYS = frozenset({"generated_at", "generated_at_ms", "timestamp", "ts_ms"})


def _now_ms() -> int:
    return int(time.time() * 1000)


def _log(state_dir: Path, project: str, msg: str) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] [{project}] {msg}"
    print(line, flush=True)
    with (state_dir / f"{project}.log").open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def _state_path(state_dir: Path, project: str) -> Path:
    return state_dir / f"{project}.state.json"


def load_state(state_dir: Path, project: str) -> dict:
    try:
        return json.loads(_state_path(state_dir, project).read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(state_dir: Path, project: str, state: dict) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    tmp = _state_path(state_dir, project).with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(_state_path(state_dir, project))


@contextlib.contextmanager
def project_lock(state_dir: Path, project: str) -> Iterator[bool]:
    """Non-blocking exclusive per-project lock so overlapping ticks never collide."""
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_file = (state_dir / f"{project}.lock").open("a+", encoding="utf-8")
    acquired = False
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        acquired = True
        yield True
    except BlockingIOError:
        yield False
    finally:
        if acquired:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        lock_file.close()


def _run(cmd: list[str] | str, *, cwd: Path | None = None, timeout: int = 90, shell: bool = False) -> str:
    res = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        shell=shell,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if res.returncode != 0:
        detail = (res.stderr or res.stdout).strip()[:400]
        label = cmd if isinstance(cmd, str) else " ".join(cmd)
        raise RuntimeError(f"cmd failed ({res.returncode}): {label}\n{detail}")
    return res.stdout.strip()


def compute_fingerprint(audit: dict, fields: list[str] | None = None) -> str:
    """Stable 16-hex fingerprint for telemetry dedupe."""
    if isinstance(audit.get("fingerprint"), str) and audit["fingerprint"].strip():
        return audit["fingerprint"].strip()
    if fields:
        basis = {k: audit.get(k) for k in fields}
    else:
        basis = {k: v for k, v in audit.items() if k not in VOLATILE_AUDIT_KEYS}
    raw = json.dumps(basis, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _check_run_status(gh_repo: str, sha: str, name: str) -> tuple[bool, str]:
    raw = _run(["gh", "api", f"repos/{gh_repo}/commits/{sha}/check-runs"], timeout=25)
    runs = (json.loads(raw) or {}).get("check_runs") or []
    matched = [r for r in runs if r.get("name") == name]
    if not matched:
        return False, "no_check_run_yet"
    latest = max(matched, key=lambda r: r.get("id", 0))
    status = latest.get("status") or ""
    conclusion = latest.get("conclusion") or ""
    if status != "completed":
        return False, f"ci_{status}"
    return conclusion == "success", f"ci_{conclusion}"


def check_ci_passed(
    gh_repo: str,
    sha: str,
    *,
    ci_check_name: str = "test",
    auto_merge_check_name: str = "auto-merge",
    pr_branch_prefix: str = "stitch/",
) -> tuple[bool, str]:
    """Verify CI passed on main commit, with GITHUB_TOKEN merged-PR check-run fallback."""
    ok, state = _check_run_status(gh_repo, sha, ci_check_name)
    if ok or state != "no_check_run_yet":
        return ok, state
    # PRs merged by GITHUB_TOKEN do not trigger on:push workflows; verify the merged PR's head CI.
    raw = _run(["gh", "api", f"repos/{gh_repo}/commits/{sha}/pulls"], timeout=25)
    for pr in json.loads(raw) or []:
        if not pr.get("merged_at"):
            continue
        head = pr.get("head") or {}
        head_sha = head.get("sha") or ""
        head_ref = head.get("ref") or ""
        if not head_sha or (pr_branch_prefix and not head_ref.startswith(pr_branch_prefix)):
            continue
        t_ok, t_st = _check_run_status(gh_repo, head_sha, ci_check_name)
        m_ok, m_st = _check_run_status(gh_repo, head_sha, auto_merge_check_name)
        if t_ok and m_ok:
            return True, f"pr#{pr.get('number')}_ci_success"
        return False, f"pr#{pr.get('number')}_{t_st}_{m_st}"
    return False, "no_check_run_yet"


def _apply_deploy(deploy: dict, repo: Path) -> None:
    if deploy.get("cmd"):
        _run(deploy["cmd"], cwd=repo, timeout=int(deploy.get("timeout_sec", 120)), shell=True)
        return
    ssh_host = deploy["ssh_host"]
    src_rel = deploy["src"]
    src_abs = str((repo / src_rel).resolve()) + ("/" if src_rel.endswith("/") else "")
    rsync_cmd = ["rsync", "-az"]
    for pat in deploy.get("excludes", ["__pycache__", "*.pyc", ".DS_Store"]):
        rsync_cmd.extend(["--exclude", pat])
    rsync_cmd.extend([src_abs, f"{ssh_host}:{deploy['dest']}"])
    _run(rsync_cmd, timeout=60)

    remote_steps = [s for s in (deploy.get("restart_cmd"), deploy.get("health_cmd")) if s]
    if remote_steps:
        out = _run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=12", ssh_host, " && ".join(remote_steps)],
            timeout=int(deploy.get("health_timeout_sec", 40)),
        )
        expect = deploy.get("health_expect")
        if expect and expect not in out:
            raise RuntimeError(f"health check missing {expect!r}: {out[:200]}")


def _probe_public_url(url: str, timeout: int = 15) -> str | None:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            if resp.status != 200:
                return f"status={resp.status}"
        return None
    except Exception as exc:
        return str(exc)[:200]


def deploy_project(proj: dict, state_dir: Path, *, force: bool = False) -> bool:
    name = proj["name"]
    deploy = proj.get("deploy")
    if not deploy:
        return True
    repo = Path(proj["repo"]).expanduser()
    branch = proj.get("branch", "main")
    state = load_state(state_dir, name)

    out = _run(["git", "ls-remote", "origin", f"refs/heads/{branch}"], cwd=repo, timeout=20)
    if not out:
        raise RuntimeError(f"empty ls-remote for origin/{branch}")
    remote_sha = out.split()[0]

    if not force and remote_sha == state.get("last_deployed_sha"):
        _log(state_dir, name, f"SKIP unchanged {branch} sha={remote_sha[:7]}")
        return True
    if not force and remote_sha == state.get("failed_sha"):
        _log(state_dir, name, f"SKIP previously failed sha={remote_sha[:7]} (fix & push new commit or --force)")
        return True

    gh_repo = proj.get("gh_repo")
    if gh_repo:
        ci_ok, ci_state = check_ci_passed(
            gh_repo,
            remote_sha,
            ci_check_name=proj.get("ci_check_name", "test"),
            auto_merge_check_name=proj.get("auto_merge_check_name", "auto-merge"),
            pr_branch_prefix=proj.get("pr_branch_prefix", "stitch/"),
        )
        if not ci_ok:
            _log(state_dir, name, f"WAIT sha={remote_sha[:7]} reason={ci_state}")
            return True

    if _run(["git", "status", "--porcelain"], cwd=repo):
        _log(state_dir, name, f"SKIP dirty local repo sha={remote_sha[:7]}")
        return True

    local_before = _run(["git", "rev-parse", "HEAD"], cwd=repo)
    _run(["git", "fetch", "origin", branch], cwd=repo, timeout=30)
    _run(["git", "checkout", branch], cwd=repo, timeout=15)
    _run(["git", "merge", "--ff-only", f"origin/{branch}"], cwd=repo, timeout=15)

    verify_cmd = proj.get("local_verify_cmd")
    if verify_cmd:
        try:
            _run(verify_cmd, cwd=repo, timeout=int(proj.get("verify_timeout_sec", 60)), shell=True)
        except Exception as err:
            _run(["git", "reset", "--hard", local_before], cwd=repo, timeout=15)
            state["failed_sha"] = remote_sha
            state["failed_reason"] = f"verify: {str(err)[:240]}"
            save_state(state_dir, name, state)
            _log(state_dir, name, f"VERIFY_FAILED sha={remote_sha[:7]} restored={local_before[:7]} err={err}")
            return False

    try:
        _apply_deploy(deploy, repo)
    except Exception as deploy_err:
        _log(state_dir, name, f"DEPLOY_FAILED sha={remote_sha[:7]} err={deploy_err}; rolling back to {local_before[:7]}")
        state["failed_sha"] = remote_sha
        state["failed_reason"] = f"deploy: {str(deploy_err)[:240]}"
        save_state(state_dir, name, state)
        try:
            _run(["git", "reset", "--hard", local_before], cwd=repo, timeout=15)
            _apply_deploy(deploy, repo)
            _log(state_dir, name, f"ROLLBACK_OK restored={local_before[:7]}")
        except Exception as rb_err:
            _log(state_dir, name, f"ROLLBACK_FAILED err={rb_err}")
        return False

    public_url = deploy.get("public_url")
    if public_url:
        warn = _probe_public_url(public_url)
        if warn:
            _log(state_dir, name, f"WARN public_url_probe_failed url={public_url} err={warn} (service healthy; no rollback)")

    state["last_deployed_sha"] = remote_sha
    state["last_deploy_ms"] = _now_ms()
    state.pop("failed_sha", None)
    state.pop("failed_reason", None)
    save_state(state_dir, name, state)
    _log(state_dir, name, f"DEPLOYED sha={remote_sha[:7]} (prev={local_before[:7]})")
    return True


def sync_project(proj: dict, state_dir: Path, *, force: bool = False, dry_run: bool = False) -> bool:
    name = proj["name"]
    sync = proj.get("sync")
    if not sync:
        return True
    state = load_state(state_dir, name)
    now_ms = _now_ms()
    repo = Path(proj["repo"]).expanduser() if proj.get("repo") else None
    if not dry_run:
        state["last_sync_check_ms"] = now_ms
        save_state(state_dir, name, state)

    raw = _run(sync["audit_cmd"], cwd=repo, timeout=int(sync.get("audit_timeout_sec", 45)), shell=True)
    audit = json.loads(raw)
    fp = compute_fingerprint(audit, sync.get("fingerprint_fields"))

    if not force and state.get("last_audit_fp") == fp:
        _log(state_dir, name, f"SKIP unchanged telemetry fp={fp}")
        return True

    today = datetime.now().astimezone().strftime("%Y-%m-%d")
    desc = f"{sync.get('description', 'Production telemetry snapshot')} ({today})"
    payload = {
        "dataSource": "manual",
        "description": desc,
        "data": {"content": json.dumps(audit, ensure_ascii=False, indent=2)},
    }
    cmd = ["stitch", "create", "context", "-w", sync["workspace_id"], "--json", json.dumps(payload, ensure_ascii=False)]
    if dry_run:
        cmd.append("--dry-run")
    res = json.loads(_run(cmd, timeout=60))
    cid = (res.get("data") or {}).get("id", "dry-run")
    _log(state_dir, name, f"PUSHED context={cid} fp={fp} dry_run={dry_run}")

    if not dry_run:
        state["last_audit_fp"] = fp
        state["last_sync_ms"] = now_ms

    loop_id = sync.get("trigger_loop")
    if loop_id:
        cooldown_ms = int(sync.get("trigger_cooldown_min", 20)) * 60_000
        if now_ms - int(state.get("last_trigger_ms") or 0) >= cooldown_ms:
            if dry_run:
                exec_id = "dry-run"
            else:
                trig_out = json.loads(_run(
                    ["stitch", "generate", "insights", "-w", sync["workspace_id"], "--loop", loop_id, "--json"],
                    timeout=60,
                ))
                data = trig_out.get("data") or {}
                exec_id = str(data.get("executionId") or data.get("state") or "queued")
                state["last_trigger_ms"] = now_ms
            _log(state_dir, name, f"TRIGGERED insights loop={loop_id} exec={exec_id} dry_run={dry_run}")

    if not dry_run:
        save_state(state_dir, name, state)
    return True


def seed_project(proj: dict, state_dir: Path, *, skip_sync: bool = False) -> None:
    name = proj["name"]
    state = load_state(state_dir, name)
    now_ms = _now_ms()
    if proj.get("repo"):
        repo = Path(proj["repo"]).expanduser()
        sha = _run(["git", "rev-parse", "HEAD"], cwd=repo)
        state["last_deployed_sha"] = sha
        state["last_deploy_ms"] = now_ms
        state.pop("failed_sha", None)
        state.pop("failed_reason", None)
        _log(state_dir, name, f"SEEDED last_deployed_sha={sha[:7]}")
    sync = proj.get("sync")
    if sync and not skip_sync:
        repo = Path(proj["repo"]).expanduser() if proj.get("repo") else None
        audit = json.loads(_run(sync["audit_cmd"], cwd=repo, timeout=45, shell=True))
        fp = compute_fingerprint(audit, sync.get("fingerprint_fields"))
        state["last_audit_fp"] = fp
        state["last_sync_check_ms"] = now_ms
        _log(state_dir, name, f"SEEDED last_audit_fp={fp}")
    save_state(state_dir, name, state)


def load_projects(config_path: Path, only_name: str | None = None) -> list[dict]:
    data = json.loads(config_path.read_text(encoding="utf-8"))
    projects = data.get("projects") if isinstance(data, dict) else data
    if not isinstance(projects, list):
        raise ValueError(f"invalid config format in {config_path}")
    selected = [p for p in projects if p.get("enabled", True)]
    if only_name:
        selected = [p for p in selected if p.get("name") == only_name]
        if not selected:
            raise ValueError(f"project {only_name!r} not found or disabled in {config_path}")
    return selected


def install_launchd(config_path: Path, state_dir: Path, *, interval: int = 120, label: str = "com.loopdev.runner", dry_run: bool = False) -> Path:
    plist_path = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
    script_path = str(Path(__file__).resolve())
    path_env = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:" + str(Path.home() / ".local" / "bin")
    payload = {
        "Label": label,
        "ProgramArguments": [
            sys.executable,
            script_path,
            "--config",
            str(config_path.expanduser().resolve()),
            "--state-dir",
            str(state_dir.expanduser().resolve()),
            "tick",
        ],
        "EnvironmentVariables": {"PATH": path_env, "HOME": str(Path.home())},
        "StartInterval": int(interval),
        "RunAtLoad": False,
        "StandardOutPath": str(state_dir.expanduser().resolve() / "launchd.out.log"),
        "StandardErrorPath": str(state_dir.expanduser().resolve() / "launchd.err.log"),
    }
    if dry_run:
        print(plistlib.dumps(payload).decode("utf-8"))
        return plist_path
    state_dir.mkdir(parents=True, exist_ok=True)
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    plist_path.write_bytes(plistlib.dumps(payload))
    uid = str(os.getuid())
    subprocess.run(["launchctl", "bootout", f"gui/{uid}/{label}"], capture_output=True)
    _run(["launchctl", "bootstrap", f"gui/{uid}", str(plist_path)], timeout=15)
    print(f"Installed & loaded {plist_path} (interval={interval}s)")
    return plist_path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="LoopDev: Stitch Loop sync + guarded auto-deploy runner")
    ap.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    ap.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_tick = sub.add_parser("tick", help="Run deploy checks and due telemetry syncs for all projects")
    p_tick.add_argument("--project", default=None)

    p_dep = sub.add_parser("deploy", help="Run guarded auto-deploy now")
    p_dep.add_argument("--project", default=None)
    p_dep.add_argument("--force", action="store_true")

    p_sync = sub.add_parser("sync", help="Run telemetry sync now")
    p_sync.add_argument("--project", default=None)
    p_sync.add_argument("--force", action="store_true")
    p_sync.add_argument("--dry-run", action="store_true")

    p_seed = sub.add_parser("seed", help="Seed current git HEAD and telemetry fingerprint without pushing/restarting")
    p_seed.add_argument("--project", default=None)
    p_seed.add_argument("--skip-sync", action="store_true")

    sub.add_parser("status", help="Show status of all configured projects")

    p_inst = sub.add_parser("install-launchd", help="Install single macOS launchd agent for loopdev tick")
    p_inst.add_argument("--interval", type=int, default=120)
    p_inst.add_argument("--label", default="com.loopdev.runner")
    p_inst.add_argument("--dry-run", action="store_true")

    args = ap.parse_args(argv)
    state_dir = args.state_dir.expanduser()

    if args.cmd == "install-launchd":
        install_launchd(args.config, state_dir, interval=args.interval, label=args.label, dry_run=args.dry_run)
        return 0

    projects = load_projects(args.config.expanduser(), getattr(args, "project", None))
    if args.cmd == "status":
        for p in projects:
            st = load_state(state_dir, p["name"])
            sha = (st.get("last_deployed_sha") or "-")[:7]
            fail = (st.get("failed_sha") or "-")[:7]
            fp = st.get("last_audit_fp") or "-"
            print(f"{p['name']:20s} deployed={sha} failed={fail} audit_fp={fp}")
        return 0

    had_error = False
    for proj in projects:
        name = proj["name"]
        with project_lock(state_dir, name) as locked:
            if not locked:
                _log(state_dir, name, "SKIP locked by another loopdev instance")
                continue
            try:
                if args.cmd == "seed":
                    seed_project(proj, state_dir, skip_sync=args.skip_sync)
                elif args.cmd == "deploy":
                    if not deploy_project(proj, state_dir, force=args.force):
                        had_error = True
                elif args.cmd == "sync":
                    sync_project(proj, state_dir, force=args.force, dry_run=args.dry_run)
                elif args.cmd == "tick":
                    if proj.get("deploy"):
                        if not deploy_project(proj, state_dir):
                            had_error = True
                    sync = proj.get("sync")
                    if sync:
                        st = load_state(state_dir, name)
                        interval_ms = int(sync.get("interval_sec", 1200)) * 1000
                        if _now_ms() - int(st.get("last_sync_check_ms") or 0) >= interval_ms:
                            sync_project(proj, state_dir)
            except Exception as exc:
                _log(state_dir, name, f"ERROR {exc}")
                had_error = True
    return 1 if had_error else 0


if __name__ == "__main__":
    raise SystemExit(main())
