"""Model-check VendorCap.tla and its negative controls with TLC.

Usage: python formal/paid/check_vendorcap.py /path/to/tla2tools.jar
"""

import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
SPEC = (HERE / "VendorCap.tla").read_text()
CFG = (HERE / "VendorCap.cfg").read_text()

# (name, text to replace, replacement, invariant TLC must report)
MUTATIONS = [
    ("cap ignores pending exposure",
     "  /\\ Spent + Pending + Hold <= Cap\n", "  /\\ Spent + Hold <= Cap\n",
     "WorstCaseWithinCap"),
    ("exposure recorded after the call, not at admission",
     "  /\\ exposure' = [exposure EXCEPT ![r] = Hold]\n  /\\ UNCHANGED <<owed, paid, absorbed>>",
     "  /\\ UNCHANGED <<exposure, owed, paid, absorbed>>",
     "WorstCaseWithinCap"),
    ("no cap check",
     "  /\\ Spent + Pending + Hold <= Cap\n", "",
     "CapNeverExceeded"),
    ("an interrupted call counts only the customer charge",
     "  /\\ paid' = [paid EXCEPT ![r] = pay]\n  /\\ UNCHANGED <<exposure, owed, absorbed>>",
     "  /\\ paid' = [paid EXCEPT ![r] = pay]\n  /\\ exposure' = [exposure EXCEPT ![r] = 0]\n"
     "  /\\ UNCHANGED <<owed, absorbed>>",
     "WorstCaseWithinCap"),
    ("no absorbed-cost check at admission (BILL-024)",
     "  /\\ absorbed + AbsPending + Hold <= ACap\n", "",
     "AbsorbedWithinCap"),
    ("absorbed check ignores calls in flight",
     "  /\\ absorbed + AbsPending + Hold <= ACap\n", "  /\\ absorbed + Hold <= ACap\n",
     "AbsorbedWithinCap"),
]


def only(prop: str) -> str:
    head = "\n".join(l for l in CFG.splitlines() if not l.startswith("INVARIANTS"))
    return f"{head}\nINVARIANTS {prop}\n"


def run_tlc(jar: str, spec: str, cfg: str, work: Path) -> str:
    (work / "VendorCap.tla").write_text(spec)
    (work / "VendorCap.cfg").write_text(cfg)
    proc = subprocess.run(["java", "-cp", jar, "tlc2.TLC", "-workers", "auto",
                           "-metadir", str(work / "states"), "VendorCap.tla"],
                          cwd=work, capture_output=True, text=True)
    shutil.rmtree(work / "states", ignore_errors=True)
    return proc.stdout + proc.stderr


def main() -> int:
    jar = str(Path(sys.argv[1]).resolve())
    failures = 0
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        out = run_tlc(jar, SPEC, CFG, work)
        ok = "Model checking completed. No error has been found." in out
        states = re.findall(r"^(\d+) states generated, (\d+) distinct states found", out, re.M)
        print(f"{'PASS' if ok else 'FAIL'} vendor cap model, {states[-1][1] if states else '?'} distinct states")
        if not ok:
            print(out[-3000:])
            failures += 1
        for name, old, new, prop in MUTATIONS:
            if SPEC.count(old) != 1:
                print(f"FAIL {name}: guard text not found exactly once")
                failures += 1
                continue
            out = run_tlc(jar, SPEC.replace(old, new), only(prop), work)
            hit = re.search(rf"Invariant {prop} is violated", out) is not None
            print(f"{'PASS' if hit else 'FAIL'} control '{name}': TLC "
                  f"{'found' if hit else 'did not find'} a {prop} counterexample")
            failures += 0 if hit else 1
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
