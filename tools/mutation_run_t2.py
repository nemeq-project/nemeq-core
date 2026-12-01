#!/usr/bin/env python3
"""T2 staging mutants: each mutation must make test_staging.py fail."""
from __future__ import annotations
import json, pathlib, subprocess, sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "tests" / "mutations" / "t2.json"

def main() -> int:
    mutants = json.loads(MANIFEST.read_text(encoding="utf-8"))
    killed = 0
    for m in mutants:
        path = ROOT / m["file"]
        original = path.read_text(encoding="utf-8")
        if original.count(m["old"]) != 1:
            print(f"{m['name']}: ANCHOR {original.count(m['old'])}")
            continue
        try:
            path.write_text(original.replace(m["old"], m["new"], 1), encoding="utf-8")
            proc = subprocess.run([sys.executable, "-m", "pytest", "-q", m["test"]],
                                  cwd=ROOT, capture_output=True, text=True)
            caught = proc.returncode != 0
            killed += caught
            tail = (proc.stdout or proc.stderr).strip().splitlines()
            print(f"{m['name']}: {'KILLED' if caught else 'SURVIVED'}"
                  + (f" ({tail[-1]})" if tail else ""))
        finally:
            path.write_text(original, encoding="utf-8")
    print(f"killed {killed}/{len(mutants)}")
    return 0 if killed == len(mutants) else 1

if __name__ == "__main__":
    sys.exit(main())
