"""Keep every module <= 700 lines; report the uncapped package total.

Python lines excluding tests. A tripwire, not a target: a module that would cross 700
is a module with two concerns in it, and one large module blocks parallel slices.
"""

import pathlib
import sys

FILE_BUDGET = 700

root = pathlib.Path(__file__).resolve().parents[1] / "src" / "belegwerk_pdf2multiview"
sizes = {
    str(p.relative_to(root)): len(p.read_text(encoding="utf-8").splitlines())
    for p in sorted(root.rglob("*.py"))
}

failed = False
for name, n in sorted(sizes.items(), key=lambda kv: -kv[1]):
    over = n > FILE_BUDGET
    failed |= over
    print(f"{name:<26}{n:>6} / {FILE_BUDGET:>5} {'OVER' if over else 'ok'}")

total = sum(sizes.values())
print(f"{'package total':<26}{total:>6} (no total-size limit)")
sys.exit(1 if failed else 0)
