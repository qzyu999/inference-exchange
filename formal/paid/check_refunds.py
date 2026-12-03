"""Model-check Refunds.tla and its negative controls with TLC.

Usage: python formal/paid/check_refunds.py /path/to/tla2tools.jar
"""

import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
SPEC = (HERE / "Refunds.tla").read_text()
CFG = (HERE / "Refunds.cfg").read_text()
TEMPORAL = {"NoNewSpendWhileBlocked"}

# (name, text to replace, replacement, property TLC must report)
MUTATIONS = [
    ("refund hold ignores holds on the lot",
     "  /\\ ~blocked\n  /\\ Free >= RefundAmt\n", "  /\\ ~blocked\n  /\\ rem >= RefundAmt\n",
     "NoOverspend"),
    ("reserve ignores the dispute hold",
     "  /\\ ~blocked\n  /\\ Free >= a\n", "  /\\ ~blocked\n  /\\ rem - hold - RefundHold >= a\n",
     "NoOverspend"),
    ("retry after key expiry without a lookup",
     "  /\\ IF procKnows\n     THEN UNCHANGED <<procKnows, procMoved, procResult>>\n"
     "     ELSE /\\ procKnows' = TRUE\n          /\\ procResult' = IF ok THEN \"ok\" ELSE \"fail\"\n"
     "          /\\ procMoved' = IF ok THEN 1 ELSE 0\n",
     "  /\\ IF procKnows /\\ keyLive\n     THEN UNCHANGED <<procKnows, procMoved, procResult>>\n"
     "     ELSE /\\ procKnows' = TRUE\n          /\\ procResult' = IF ok THEN \"ok\" ELSE \"fail\"\n"
     "          /\\ procMoved' = procMoved + (IF ok THEN 1 ELSE 0)\n",
     "RefundExactlyOnce"),
    ("finish refund without compare-and-set",
     "FinishRefund ==\n  /\\ refund = \"pending\"\n", "FinishRefund ==\n  /\\ refund \\in {\"pending\", \"succeeded\"}\n",
     "Conservation"),
    ("a dispute on spent credit does not block",
     "        /\\ blocked' = (DisputeAmt - h > 0)\n", "        /\\ blocked' = FALSE\n",
     "BlockedWhenShort"),
    ("a blocked account can still reserve",
     "  /\\ hold = 0\n  /\\ ~blocked\n  /\\ Free >= a\n", "  /\\ hold = 0\n  /\\ Free >= a\n",
     "NoNewSpendWhileBlocked"),
]


def only(prop: str) -> str:
    kind = "PROPERTIES" if prop in TEMPORAL else "INVARIANTS"
    head = "\n".join(l for l in CFG.splitlines() if not l.startswith(("INVARIANTS", "PROPERTIES")))
    return f"{head}\n{kind} {prop}\n"


def run_tlc(jar: str, spec: str, cfg: str, work: Path) -> str:
    (work / "Refunds.tla").write_text(spec)
    (work / "Refunds.cfg").write_text(cfg)
    proc = subprocess.run(["java", "-cp", jar, "tlc2.TLC", "-workers", "2",
                           "-metadir", str(work / "states"), "Refunds.tla"],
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
        print(f"{'PASS' if ok else 'FAIL'} refunds model, {states[-1][1] if states else '?'} distinct states")
        if not ok:
            print(out[-3000:])
            failures += 1
        for name, old, new, prop in MUTATIONS:
            if SPEC.count(old) != 1:
                print(f"FAIL {name}: guard text not found exactly once ({SPEC.count(old)})")
                failures += 1
                continue
            out = run_tlc(jar, SPEC.replace(old, new), only(prop), work)
            hit = violated(out, prop)
            print(f"{'PASS' if hit else 'FAIL'} control '{name}': TLC "
                  f"{'found' if hit else 'did not find'} a {prop} counterexample")
            if not hit:
                print(out[-2000:])
            failures += 0 if hit else 1
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
