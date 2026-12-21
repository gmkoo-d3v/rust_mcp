#!/usr/bin/env python3
"""Run every Blender Python test suite in parallel with bounded workers.

Usage:
    python python/tests/run_all.py [--jobs N] [suite ...]
"""
import argparse
import concurrent.futures
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
PYTHON_DIR = HERE.parent
if str(PYTHON_DIR) not in sys.path:
    sys.path.insert(0, str(PYTHON_DIR))

from bridge import platform_compat  # noqa: E402

DEFAULT_BLENDER = platform_compat.default_blender_executable()


def run_suite(blender: Path, suite: Path) -> tuple[Path, float, int, str]:
    start = time.monotonic()
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(
        [str(blender), "--background", "--factory-startup", "--python", str(suite)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )
    output = proc.stdout + proc.stderr
    summary = next((line.strip() for line in reversed(output.splitlines()) if line.startswith(("OK", "FAILED"))), "")
    ran = next((line.strip() for line in output.splitlines() if line.startswith("Ran ")), "")
    code = proc.returncode
    if code == 0 and (not ran or not summary):
        # Blender can exit 0 after an uncaught script exception; never report that as a pass.
        code = 1
        tail = " | ".join(line.strip() for line in output.splitlines()[-4:] if line.strip())
        summary = f"no test summary (exit={proc.returncode}): {tail[:300]}"
    return suite, time.monotonic() - start, code, f"{ran} {summary}".strip()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--blender", default=os.environ.get("BLENDER_EXECUTABLE", str(DEFAULT_BLENDER)))
    parser.add_argument("suites", nargs="*")
    args = parser.parse_args()
    blender = Path(args.blender)
    suites = [Path(s).resolve() for s in args.suites] if args.suites else sorted(HERE.glob("test_*.py"))
    if not suites:
        print("no test suites found", file=sys.stderr)
        return 1
    failed = 0
    started = time.monotonic()
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
        futures = [pool.submit(run_suite, blender, suite) for suite in suites]
        for future in concurrent.futures.as_completed(futures):
            suite, elapsed, code, summary = future.result()
            print(f"{'PASS' if code == 0 else 'FAIL'} {suite.name}: {elapsed:.1f}s {summary}", flush=True)
            if code != 0:
                failed += 1
    print(f"total {len(suites)} suites, {failed} failed, {time.monotonic() - started:.1f}s")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
