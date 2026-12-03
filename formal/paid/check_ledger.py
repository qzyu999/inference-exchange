"""Model-check Ledger.tla and its negative controls with TLC.

Usage: python formal/paid/check_ledger.py /path/to/tla2tools.jar

The base model must pass. Each control removes one guard from a disposable
copy, and TLC must report the named property as violated.
"""

import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
SPEC = (HERE / "Ledger.tla").read_text()
CFG = (HERE / "Ledger.cfg").read_text()
TEMPORAL = {"TerminalStable"}

# (name, text to replace, replacement, property TLC must report)
MUTATIONS = [
    ("reserve without funds check",
     '     /\\ Free(a, "S") + Free(a, "P") >= amt\n', "",
     "NoOverspend"),
    ("resize without funds check",
     "     /\\ freeS + freeP >= amt\n", "",
     "NoOverspend"),
    ("charge not capped at the hold",
     "      amt == Min(c, hold[r])", "      amt == c",
     "ChargeWithinHold"),
    ("settle draws on another account",
     "  LET a == Owner(r)  \\* the request's own account",
     "  LET a == CHOOSE x \\in Accounts : x # Owner(r)",
     "Conservation"),
    ("release keeps the allocation",
     "  /\\ alloc' = [alloc EXCEPT ![r] = Zero]\n  /\\ state' = [state EXCEPT ![r] = \"released\"]\n"
     "  /\\ UNCHANGED <<remaining, hold, debit, revenue, payable, fee>>",
     "  /\\ state' = [state EXCEPT ![r] = \"released\"]\n"
     "  /\\ UNCHANGED <<alloc, remaining, hold, debit, revenue, payable, fee>>",
     "HoldMatchesAllocation"),
    ("settle credits the whole charge to the platform",
     "     /\\ revenue' = revenue + Fee(amt)\n     /\\ payable' = payable + (amt - Fee(amt))",
     "     /\\ revenue' = revenue + amt\n     /\\ UNCHANGED payable",
     "FeeSplit"),
    ("settle drops the provider's earning",
     "     /\\ payable' = payable + (amt - Fee(amt))", "     /\\ UNCHANGED payable",
     "BooksBalance"),
    ("settle without compare-and-set",
     '  IN /\\ state[r] = "held"\n     /\\ remaining\'',
     '  IN /\\ state[r] \\in {"held", "settled"}\n     /\\ remaining\'',
     "TerminalStable"),
]


def only(prop: str) -> str:
    kind = "PROPERTIES" if prop in TEMPORAL else "INVARIANTS"
    head = "\n".join(l for l in CFG.splitlines() if not l.startswith(("INVARIANTS", "PROPERTIES")))
    return f"{head}\n{kind} {prop}\n"


def run_tlc(jar: str, spec: str, cfg: str, work: Path) -> str:
    (work / "Ledger.tla").write_text(spec)
    (work / "Ledger.cfg").write_text(cfg)
    proc = subprocess.run(
        ["java", "-XX:+UseParallelGC", "-cp", jar, "tlc2.TLC", "-workers", "auto",
         "-metadir", str(work / "states"), "Ledger.tla"],
        cwd=work, capture_output=True, text=True)
    shutil.rmtree(work / "states", ignore_errors=True)
    return proc.stdout + proc.stderr


def violated(output: str, prop: str) -> bool:
    if re.search(rf"(?:Invariant|Action property|Temporal property) {prop} (?:is|was) violated", output):
        return True
    return prop in TEMPORAL and "Temporal properties were violated" in output


def main() -> int:
    jar = str(Path(sys.argv[1]).resolve())
    failures = 0
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        out = run_tlc(jar, SPEC, CFG, work)
        ok = "Model checking completed. No error has been found." in out
        states = re.findall(r"^(\d+) states generated, (\d+) distinct states found", out, re.M)
        print(f"{'PASS' if ok else 'FAIL'} ledger model, {states[-1][1] if states else '?'} distinct states")
        if not ok:
            print(out[-3000:])
            failures += 1
        for name, old, new, prop in MUTATIONS:
            if SPEC.count(old) != 1:
                print(f"FAIL {name}: guard text not found exactly once")
                failures += 1
                continue
            out = run_tlc(jar, SPEC.replace(old, new), only(prop), work)
            hit = violated(out, prop)
            print(f"{'PASS' if hit else 'FAIL'} control '{name}': TLC "
                  f"{'found' if hit else 'did not find'} a {prop} counterexample")
            if not hit:
                print(out[-3000:])
                failures += 1
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
