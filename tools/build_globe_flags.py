#!/usr/bin/env python3
"""Build src/epic_status/static/flags-small/: the flags on the globe's labels and in the
currency list of the Rates page.

Both show a flag 20 pixels wide or less. Some flags in the flag-icons set carry a detailed
coat of arms and weigh 100 KB and more as SVG, which is far too much for a mark that small;
the currency list alone came to over a megabyte. So each flag these two use is drawn once
by a browser and kept as a 48 by 36 PNG (16 by 12 CSS pixels at three device pixels each)
with a 64-colour palette: about half a kilobyte each.

    python3 tools/build_globe_flags.py <flag-icons>/flags/4x3 <chrome or chromium binary>

The list of flags is every flag in src/epic_status/static/globe.json (build that first,
tools/build_globe_data.py) and every country flag in src/epic_status/rates/data/currencies.json.
Run it again after a currency with a new flag is added; until then that flag is served as
its SVG from static/flags. Flags are drawn from the flag-icons directory given, the same
set as static/flags (MIT, see the LICENSE in either directory). Needs Pillow, which the
project already depends on, and any Chromium that takes --screenshot (a headless shell does;
for a full browser add --headless to CHROME_FLAGS below).
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "src" / "epic_status" / "static"
OUT = STATIC / "flags-small"
CURRENCIES = ROOT / "src" / "epic_status" / "rates" / "data" / "currencies.json"

SIZE = (48, 36)  # 16 x 12 CSS pixels at up to 3x
DRAW = (192, 144)  # drawn larger, then scaled down, so thin lines keep their weight
COLOURS = 64
CHROME_FLAGS = ["--no-sandbox", "--disable-gpu", "--hide-scrollbars", "--force-device-scale-factor=1"]


def draw(chrome: str, svg: Path, png: Path) -> None:
    subprocess.run(
        [chrome, *CHROME_FLAGS, f"--window-size={DRAW[0]},{DRAW[1]}", f"--screenshot={png}", svg.resolve().as_uri()],
        check=True,
        capture_output=True,
        timeout=60,
    )


def main() -> None:
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    source, chrome = Path(sys.argv[1]), sys.argv[2]
    wanted_ids = {p[1] for p in json.loads((STATIC / "globe.json").read_text("utf-8"))["places"]}
    wanted_ids |= {
        c["flag"] for c in json.loads(CURRENCIES.read_text("utf-8"))["currencies"]
        if isinstance(c.get("flag"), str) and not c["flag"].startswith("crypto-")
    }
    flags = sorted(wanted_ids)
    missing = [f for f in flags if not (source / f"{f}.svg").is_file()]
    if missing:
        raise SystemExit(f"no SVG in {source} for: {' '.join(missing)}")

    OUT.mkdir(exist_ok=True)
    wanted = {f"{f}.png" for f in flags}
    for old in OUT.glob("*.png"):
        if old.name not in wanted:
            old.unlink()

    total = 0
    worst = (0, "")
    with tempfile.TemporaryDirectory() as tmp:
        for f in flags:
            big = Path(tmp) / f"{f}.png"
            draw(chrome, source / f"{f}.svg", big)
            small = Image.open(big).convert("RGB").resize(SIZE, Image.Resampling.LANCZOS)
            small = small.quantize(colors=COLOURS, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
            out = OUT / f"{f}.png"
            small.save(out, "PNG", optimize=True)
            size = out.stat().st_size
            total += size
            worst = max(worst, (size, f))
    print(f"{OUT.relative_to(ROOT)}: {len(flags)} flags, {total} bytes, largest {worst[1]}.png {worst[0]} bytes")


if __name__ == "__main__":
    main()
