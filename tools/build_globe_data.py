#!/usr/bin/env python3
"""Build src/epic_status/static/globe.json, the data behind the globe on the Rates page.

Two things go in, both small:

* a land mask: the sphere is cut into rows of evenly spaced dots, and one bit per dot says
  whether it falls on land (Natural Earth 1:110m land);
* one place per currency that has a flag: where on the globe its label is pinned (the label
  point of the flag's country in Natural Earth 1:50m), its flag and its minor-unit digits.

Natural Earth is public domain; download the two GeoJSON files and pass their paths:

    python3 tools/build_globe_data.py ne_110m_land.geojson ne_50m_admin_0_countries.geojson

The currency list comes from the repository (rates/data). Run it again when currencies are
added or a flag changes. Standard library only.
"""

from __future__ import annotations

import base64
import json
import math
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "src" / "epic_status" / "rates" / "data"
OUT = ROOT / "src" / "epic_status" / "static" / "globe.json"

# Degrees between rows of dots, and between dots at the equator.
STEP = 2.5

# Label points Natural Earth does not carry, or where its point suits a map and not a pin:
# the euro sits on Frankfurt, the rest on the territory itself. (lat, lon)
PLACES = {
    "eu": (50.11, 8.68),
    "gi": (36.14, -5.35),
}


def rings(geojson: dict) -> list[tuple[list[list[tuple[float, float]]], tuple[float, float, float, float]]]:
    """Every polygon as (rings, bounding box); a ring is a list of (lon, lat)."""
    out = []
    for feature in geojson["features"]:
        geom = feature["geometry"]
        polys = [geom["coordinates"]] if geom["type"] == "Polygon" else geom["coordinates"]
        for poly in polys:
            rs = [[(float(x), float(y)) for x, y in ring] for ring in poly]
            xs = [x for x, _ in rs[0]]
            ys = [y for _, y in rs[0]]
            out.append((rs, (min(xs), min(ys), max(xs), max(ys))))
    return out


def in_ring(lon: float, lat: float, ring: list[tuple[float, float]]) -> bool:
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i]
        xj, yj = ring[j]
        if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def on_land(lon: float, lat: float, polys: list) -> bool:
    for rs, (x0, y0, x1, y1) in polys:
        if lon < x0 or lon > x1 or lat < y0 or lat > y1:
            continue
        if in_ring(lon, lat, rs[0]) and not any(in_ring(lon, lat, hole) for hole in rs[1:]):
            return True
    return False


def land_mask(polys: list) -> tuple[str, int, int]:
    """One bit per dot, row by row from the south, packed into base64."""
    rows = round(180 / STEP)
    bits: list[int] = []
    for i in range(rows):
        lat = -90 + (i + 0.5) * STEP
        n = max(1, round(360 / STEP * math.cos(math.radians(lat))))
        for j in range(n):
            lon = -180 + (j + 0.5) * 360 / n
            bits.append(1 if on_land(lon, lat, polys) else 0)
    packed = bytearray((len(bits) + 7) // 8)
    for k, bit in enumerate(bits):
        if bit:
            packed[k >> 3] |= 1 << (k & 7)
    return base64.b64encode(bytes(packed)).decode("ascii"), len(bits), sum(bits)


def label_points(geojson: dict) -> dict[str, tuple[float, float]]:
    points: dict[str, tuple[float, float]] = {}
    for feature in geojson["features"]:
        p = feature["properties"]
        for key in ("ISO_A2_EH", "ISO_A2"):
            code = p.get(key)
            if code and code != "-99":
                points.setdefault(code.lower(), (float(p["LABEL_Y"]), float(p["LABEL_X"])))
    points.update(PLACES)
    return points


def places(points: dict[str, tuple[float, float]]) -> list[list]:
    currencies = json.loads((DATA / "currencies.json").read_text("utf-8"))["currencies"]
    rank = tomllib.loads((DATA / "popular.toml").read_text("utf-8"))["rank"]
    popular = {code.lower() for code in rank}
    out = []
    for c in currencies:
        flag = c.get("flag")
        if c["kind"] != "fiat" or not flag:
            continue
        if flag not in points:
            raise SystemExit(f"no place for {c['code']} (flag {flag}); add it to PLACES")
        lat, lon = points[flag]
        out.append([c["code"], flag, round(lat, 1), round(lon, 1), c["digits"], 1 if c["code"] in popular else 0])
    return out


def main() -> None:
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    land = json.loads(Path(sys.argv[1]).read_text("utf-8"))
    countries = json.loads(Path(sys.argv[2]).read_text("utf-8"))
    mask, total, hits = land_mask(rings(land))
    data = {
        "step": STEP,
        "land": mask,
        # code, flag, latitude, longitude, minor-unit digits, 1 when popular
        "places": places(label_points(countries)),
    }
    OUT.write_text(json.dumps(data, separators=(",", ":")) + "\n", "utf-8")
    print(f"{OUT.relative_to(ROOT)}: {OUT.stat().st_size} bytes, {hits} of {total} dots on land, {len(data['places'])} places")


if __name__ == "__main__":
    main()
