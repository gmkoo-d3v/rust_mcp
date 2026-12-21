#!/usr/bin/env python3
"""Unified verification runner for the Blender MCP bridge.

Runs every stage sequentially (so Blender processes never contend across Rust and Python):
  0. cargo build
  1. structural check (check_structure.py --unused-imports)
  2. repo invariant lint (scripts/check_repo_invariants.py)
  3. cargo clippy --all-targets -- -D warnings
  4. cargo check --tests (0 warnings)
  5. full cargo test (including formal verifiers & schema fuzz)
  6. python python/tests/run_all.py --jobs N
  7. mutation_test.py (unless --skip-mutation)
  8. optional cargo test --release (when --release is passed)

Usage:
    python scripts/run_hammer_suite.py [--out-dir <dir>] [--jobs 4] [--skip-mutation] [--release] [--blender <exe>]
"""
import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PYTHON_DIR = REPO_ROOT / "python"
if str(PYTHON_DIR) not in sys.path:
    sys.path.insert(0, str(PYTHON_DIR))
from bridge import platform_compat  # noqa: E402

STRUCTURE_CHECK = Path(
    os.environ.get(
        "REFACTOR_VERIFY_SCRIPT",
        Path.home() / ".agents" / "skills" / "refactor-verify" / "scripts" / "check_structure.py",
    )
)
TARGET_RE = re.compile(r"^\s*Running\s+(.+?)\s+\((.+?)\)\s*$")
RESULT_RE = re.compile(
    r"^test result: (ok|FAILED)\. (\d+) passed; (\d+) failed; (\d+) ignored; (\d+) measured; (\d+) filtered out"
)


def iso_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def run_stage(name: str, cmd: list[str], log_path: Path, cwd: Path, timeout: int | None = None) -> dict:
    started = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        output = proc.stdout or ""
        exit_code = proc.returncode
    except subprocess.TimeoutExpired as exc:
        partial = exc.stdout or ""
        if isinstance(partial, bytes):
            partial = partial.decode("utf-8", errors="replace")
        output = partial + f"\nTIMEOUT after {timeout}s\n"
        exit_code = 124
    except OSError as exc:
        output = f"failed to execute {cmd}: {exc}\n"
        exit_code = 127
    log_path.write_text(output, encoding="utf-8")
    return {
        "name": name,
        "command": cmd,
        "exit_code": exit_code,
        "duration_s": round(time.monotonic() - started, 2),
        "log": str(log_path),
        "output": output,
    }


def parse_cargo_targets(output: str) -> list[dict]:
    targets = []
    pending = []
    for line in output.splitlines():
        match = TARGET_RE.match(line)
        if match:
            target = {
                "target": match.group(1),
                "binary": match.group(2),
                "result": "",
                "passed": 0,
                "failed": 0,
                "ignored": 0,
            }
            targets.append(target)
            pending.append(target)
            continue
        if line.startswith("   Doc-tests"):
            target = {
                "target": line.strip(),
                "binary": "",
                "result": "",
                "passed": 0,
                "failed": 0,
                "ignored": 0,
            }
            targets.append(target)
            pending.append(target)
            continue
        result = RESULT_RE.match(line.strip())
        if result:
            counts = (result.group(1), int(result.group(2)), int(result.group(3)), int(result.group(4)))
            if pending:
                target = pending.pop(0)
                target["result"], target["passed"], target["failed"], target["ignored"] = counts
    return targets


def parse_python_suites(output: str) -> list[dict]:
    suites = []
    for line in output.splitlines():
        if line.startswith("PASS ") or line.startswith("FAIL "):
            status = line.split(" ", 1)[0]
            rest = line.split(" ", 1)[1]
            name = rest.split(":", 1)[0]
            suites.append({"status": status, "suite": name, "line": line})
    return suites


def render_markdown(summary: dict) -> str:
    lines = [
        "# Hammer suite summary",
        "",
        f"- Result: **{'PASS' if summary['ok'] else 'FAIL'}**",
        f"- Repo: `{summary['repo']}`",
        f"- Started: {summary['started']}",
        f"- Duration: {summary['duration_s']}s",
        "",
        "## Stages",
        "",
        "| Stage | Result | Exit | Duration | Log |",
        "| --- | --- | --- | --- | --- |",
    ]
    for stage in summary["stages"]:
        if stage.get("skipped"):
            lines.append(f"| {stage['name']} | SKIPPED | - | - | - |")
            continue
        result = "PASS" if stage.get("ok") else "FAIL"
        lines.append(
            f"| {stage['name']} | {result} | {stage['exit_code']} | {stage['duration_s']}s | `{stage['log']}` |"
        )
    if summary.get("cargo_targets"):
        lines += [
            "",
            "## Cargo test targets",
            "",
            "| Target | Result | Passed | Failed | Ignored |",
            "| --- | --- | --- | --- | --- |",
        ]
        for target in summary["cargo_targets"]:
            lines.append(
                f"| {target['target']} | {target['result']} | {target['passed']} | {target['failed']} | {target['ignored']} |"
            )
    if summary.get("python_suites"):
        lines += ["", "## Python suites", "", "| Suite | Status | Detail |", "| --- | --- | --- |"]
        for suite in summary["python_suites"]:
            lines.append(f"| {suite['suite']} | {suite['status']} | {suite['line']} |")
    mutation = summary.get("mutation")
    if mutation:
        lines += [
            "",
            "## Mutation testing",
            "",
            f"- Total: {mutation.get('total', 0)}, killed: {mutation.get('killed', 0)}, "
            f"survived: {mutation.get('survived', 0)}, error: {mutation.get('error', 0)}, "
            f"kill_rate: {mutation.get('kill_rate', 0.0):.1%}",
        ]
        if mutation.get("results"):
            lines += ["", "| Mutant | File | Status | Elapsed |", "| --- | --- | --- | --- |"]
            for item in mutation["results"]:
                lines.append(
                    f"| {item['id']} | {item['file']} | {item['status']} | {item['elapsed_s']}s |"
                )
    failed = [stage for stage in summary["stages"] if not stage.get("skipped") and not stage.get("ok")]
    if failed:
        lines += ["", "## Failures", ""]
        for stage in failed:
            tail = "\n".join(stage.get("output_tail", "").splitlines()[-12:])
            lines.append(f"### {stage['name']} (exit {stage['exit_code']})")
            lines.append("```")
            lines.append(tail)
            lines.append("```")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out-dir", default=str(Path(tempfile.gettempdir()) / "blender-mcp-hammer"))
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--skip-mutation", action="store_true")
    parser.add_argument("--release", action="store_true", help="also run cargo test --release --no-fail-fast")
    parser.add_argument(
        "--blender",
        default=os.environ.get("BLENDER_EXECUTABLE", str(platform_compat.default_blender_executable())),
    )
    parser.add_argument("--repo", default=str(REPO_ROOT))
    args = parser.parse_args()

    repo = Path(args.repo).resolve()
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    started_iso = iso_now()
    started = time.monotonic()
    stages = []

    def record(stage: dict, ok: bool, extra: dict | None = None) -> dict:
        stage["ok"] = ok
        stage["output_tail"] = stage.pop("output", "")[-6000:]
        if extra:
            stage.update(extra)
        stages.append(stage)
        print(
            f"[{'PASS' if ok else 'FAIL'}] {stage['name']} (exit {stage.get('exit_code', '-')}, {stage.get('duration_s', 0)}s)",
            flush=True,
        )
        return stage

    build = run_stage("cargo_build", ["cargo", "build"], out_dir / "00_cargo_build.log", repo, timeout=1200)
    record(build, build["exit_code"] == 0)

    if not STRUCTURE_CHECK.is_file():
        structure = {
            "name": "check_structure",
            "command": [sys.executable, str(STRUCTURE_CHECK), str(repo), "--unused-imports"],
            "exit_code": 127,
            "duration_s": 0.0,
            "log": str(out_dir / "01_check_structure.log"),
            "output": f"missing structural check script: {STRUCTURE_CHECK}\n",
        }
        (out_dir / "01_check_structure.log").write_text(structure["output"], encoding="utf-8")
    else:
        structure = run_stage(
            "check_structure",
            [sys.executable, str(STRUCTURE_CHECK), str(repo), "--unused-imports"],
            out_dir / "01_check_structure.log",
            repo,
            timeout=300,
        )
    record(structure, structure["exit_code"] == 0)

    invariants = run_stage(
        "repo_invariants",
        [sys.executable, str(repo / "scripts" / "check_repo_invariants.py"), "--repo", str(repo)],
        out_dir / "01b_repo_invariants.log",
        repo,
        timeout=120,
    )
    record(invariants, invariants["exit_code"] == 0)

    clippy = run_stage(
        "cargo_clippy",
        ["cargo", "clippy", "--all-targets", "--", "-D", "warnings"],
        out_dir / "01c_cargo_clippy.log",
        repo,
        timeout=1200,
    )
    record(clippy, clippy["exit_code"] == 0)

    check_tests = run_stage(
        "cargo_check_tests", ["cargo", "check", "--tests"], out_dir / "02_cargo_check_tests.log", repo, timeout=1200
    )
    warnings = [line for line in check_tests["output"].splitlines() if line.strip().startswith("warning:")]
    record(
        check_tests,
        check_tests["exit_code"] == 0 and not warnings,
        {"warnings": len(warnings)},
    )

    cargo_test = run_stage(
        "cargo_test",
        ["cargo", "test", "--no-fail-fast"],
        out_dir / "03_cargo_test.log",
        repo,
        timeout=3600,
    )
    cargo_targets = parse_cargo_targets(cargo_test["output"])
    record(cargo_test, cargo_test["exit_code"] == 0, {"targets": cargo_targets})

    run_all_cmd = [sys.executable, str(repo / "python" / "tests" / "run_all.py"), "--jobs", str(args.jobs)]
    if args.blender:
        run_all_cmd += ["--blender", args.blender]
    python_stage = run_stage("python_run_all", run_all_cmd, out_dir / "04_python_run_all.log", repo, timeout=3600)
    python_suites = parse_python_suites(python_stage["output"])
    record(python_stage, python_stage["exit_code"] == 0, {"suites": python_suites})

    mutation_summary = None
    if args.skip_mutation:
        stages.append({"name": "mutation_test", "skipped": True, "ok": True})
        print("[SKIP] mutation_test (--skip-mutation)", flush=True)
    else:
        mutation_json = out_dir / "mutation.json"
        mutation_cmd = [sys.executable, str(repo / "scripts" / "mutation_test.py"), "--json-out", str(mutation_json)]
        if args.blender:
            mutation_cmd += ["--blender", args.blender]
        mutation_stage = run_stage("mutation_test", mutation_cmd, out_dir / "05_mutation.log", repo, timeout=3600)
        if mutation_json.is_file():
            try:
                mutation_summary = json.loads(mutation_json.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                mutation_summary = None
        mutation_ok = (
            mutation_stage["exit_code"] == 0
            and mutation_summary is not None
            and mutation_summary.get("survived", 1) == 0
            and mutation_summary.get("error", 1) == 0
        )
        record(mutation_stage, mutation_ok)

    if args.release:
        release_test = run_stage(
            "cargo_test_release",
            ["cargo", "test", "--release", "--no-fail-fast"],
            out_dir / "06_cargo_test_release.log",
            repo,
            timeout=3600,
        )
        record(
            release_test,
            release_test["exit_code"] == 0,
            {"targets": parse_cargo_targets(release_test["output"])},
        )

    overall_ok = all(stage.get("ok", False) for stage in stages)
    summary = {
        "repo": str(repo),
        "started": started_iso,
        "finished": iso_now(),
        "duration_s": round(time.monotonic() - started, 2),
        "ok": overall_ok,
        "stages": stages,
        "cargo_targets": cargo_targets,
        "python_suites": python_suites,
        "mutation": mutation_summary,
    }
    summary_json = out_dir / "hammer_summary.json"
    summary_md = out_dir / "hammer_summary.md"
    summary_json.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    summary_md.write_text(render_markdown(summary), encoding="utf-8")
    print(f"summary: {summary_json}")
    print(f"summary: {summary_md}")
    print(f"overall: {'PASS' if overall_ok else 'FAIL'} ({summary['duration_s']}s)")
    return 0 if overall_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
