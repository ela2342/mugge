#!/usr/bin/env python3
"""F-638: local-demo's coefficient seed mirrors the Pi for silent slots.

Owner: "The only safe value for an unknown speaker is negative infinity."
A slot whose boot-profile slot has no speaker or no power data is SILENT
(limiter_ceilings SILENT: "no-speaker" / "no-data"; GM keeps its gain and
clamp at 0, D-124). Its filter must say so too: the shipped all-zero
configs/coeffs/zero.wav (as the Pi seed and every publish), never the
passthrough Dirac scripts/generate-dirac.py writes for all four slots.
The silent slots come from the product's own rule (limiter_ceilings on the
boot profile, the same profile local-demo's limiters use), not a hard-wired
slot (AE).

Usage: local-demo-seed-silent.py <generation dir>   (before SHA256SUMS)
Prints the slots it zeroed.
"""

import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ZERO = ROOT / "configs" / "coeffs" / "zero.wav"


def _lc():
    rc = str(ROOT / "src" / "room-correction")
    if rc not in sys.path:
        sys.path.insert(0, rc)
    import limiter_ceilings
    return limiter_ceilings


def silent_slots(root: Path = ROOT) -> list[str]:
    """Slot files whose boot-profile slot is silent (no speaker / no data).
    ``root`` holds the configs (configs/speakers, configs/hardware)."""
    lc = _lc()
    # No FIR dir: the silent rule does not depend on the filters.
    res = lc.boot_result(root, fir_dir=root / ".no-fir-dir-for-the-silent-rule")
    return sorted(n for n, e in res["slots"].items() if e.get("limit") in lc.SILENT)


def zero_silent_slots(gen_dir, root: Path = ROOT) -> list[str]:
    gen_dir = Path(gen_dir)
    done = []
    for name in silent_slots(root):
        shutil.copyfile(ZERO, gen_dir / name)
        done.append(name)
    return done


def main(argv) -> int:
    if len(argv) != 2:
        print(f"Usage: {argv[0]} <generation dir>", file=sys.stderr)
        return 2
    print(" ".join(zero_silent_slots(argv[1])) or "(none)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
