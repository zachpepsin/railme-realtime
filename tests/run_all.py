#!/usr/bin/env python3
"""Run every tests/test_*.py, each in its own child process (python -I), and print one line per suite.

run:  python -I tests/run_all.py

Each suite is also runnable alone (python -I tests/test_<name>.py). The full output of each suite is kept in
tests/_out/run_all/<suite>.log. Exit code 0 when every suite passes, 1 otherwise.
The Java check in test_end_to_end.py runs only when GTFS_RT_JAVA_CLASSPATH is set (see that file); the environment is
passed on to the suites unchanged.
"""
import glob
import os
import re
import shutil
import subprocess
import sys
import time

TESTS = os.path.dirname(os.path.abspath(__file__))
LOGS = os.path.join(TESTS, "_out", "run_all")
SUMMARY = re.compile(r"^(ALL OK|FAILED.*|\d+ ok, \d+ FAIL.*|Ran \d+ tests? in .*|OK.*)$")


def summary(text):
    """The suite's own result line(s): 'ALL OK', '80 ok, 0 FAIL', or unittest's 'Ran N tests' + 'OK'."""
    lines = [ln.strip() for ln in text.splitlines() if SUMMARY.match(ln.strip())]
    return " / ".join(lines[-2:]) if lines else (text.strip().splitlines() or [""])[-1][:120]


def main():
    shutil.rmtree(LOGS, ignore_errors=True)
    os.makedirs(LOGS)
    suites = sorted(glob.glob(os.path.join(TESTS, "test_*.py")))
    failed = []
    for path in suites:
        name = os.path.basename(path)
        t0 = time.time()
        p = subprocess.run([sys.executable, "-I", path], cwd=os.path.dirname(TESTS), capture_output=True, text=True)
        out = p.stdout + p.stderr
        with open(os.path.join(LOGS, name[:-3] + ".log"), "w") as fh:
            fh.write(out)
        if p.returncode != 0:
            failed.append(name)
        print("%-4s  %-32s %6.1f s  %s" % ("ok" if p.returncode == 0 else "FAIL", name, time.time() - t0,
                                           summary(out) if p.returncode == 0 else
                                           "exit %d, see tests/_out/run_all/%s.log" % (p.returncode, name[:-3])),
              flush=True)
    print("ALL OK (%d suites)" % len(suites) if not failed else "FAILED: %s" % ", ".join(failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
