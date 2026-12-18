#!/usr/bin/env python
"""Make a grid of flat-topped hexagons for hex-stats, like the CROME-style test grids.

The hexagons are laid out in British National Grid (EPSG:27700), with a 50 m edge (0.65 ha each) by default,
the same as T2AT_CROME2020_WGS84.gpkg. They are saved in WGS84 (EPSG:4326) with a unique `identifier` column.

Example: the Chilterns grid (about 25,000 hexagons, 12.8 km x 12.7 km around Wendover):

  python scripts/make_hex_grid.py --origin 481000 200000 --cols 170 --rows 147 --prefix CHIL \\
      --out chilterns_hexagons.gpkg
"""

import argparse
import math

import geopandas as gpd
import numpy as np
from shapely.geometry import Polygon


def hex_grid(x0: float, y0: float, cols: int, rows: int, edge: float, prefix: str) -> gpd.GeoDataFrame:
    """`cols` x `rows` flat-topped hexagons in EPSG:27700; the first centre is at (x0 + edge, y0 + h/2)."""
    h = math.sqrt(3) * edge  # height of one hexagon (flat side to flat side)
    angles = np.radians(np.arange(0, 360, 60))
    dx, dy = edge * np.cos(angles), edge * np.sin(angles)
    polys, ids = [], []
    for c in range(cols):
        cx = x0 + edge + 1.5 * edge * c
        for r in range(rows):
            cy = y0 + h / 2 + h * r + (h / 2 if c % 2 else 0)  # odd columns sit half a hexagon higher
            polys.append(Polygon(zip(cx + dx, cy + dy)))
            ids.append(f"{prefix}{len(ids):06d}")
    return gpd.GeoDataFrame({"identifier": ids}, geometry=polys, crs=27700)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--origin", nargs=2, type=float, required=True, metavar=("EASTING", "NORTHING"))
    p.add_argument("--cols", type=int, required=True)
    p.add_argument("--rows", type=int, required=True)
    p.add_argument("--edge", type=float, default=50.0, help="hexagon edge in metres (default 50)")
    p.add_argument("--prefix", default="HEX", help="identifier prefix")
    p.add_argument("--layer", help="GeoPackage layer name (default: the file name)")
    p.add_argument("--out", required=True)
    a = p.parse_args()

    grid = hex_grid(*a.origin, a.cols, a.rows, a.edge, a.prefix)
    assert grid.identifier.is_unique
    xmin, ymin, xmax, ymax = grid.total_bounds
    out = grid.to_crs(4326)
    layer = a.layer or a.out.rsplit("/", 1)[-1].removesuffix(".gpkg")
    out.to_file(a.out, layer=layer, driver="GPKG")
    print(
        f"{a.out}: {len(out):,} hexagons, {grid.area.iloc[0] / 1e4:.2f} ha each, "
        f"{(xmax - xmin) / 1000:.1f} x {(ymax - ymin) / 1000:.1f} km; "
        f"EPSG:27700 bounds {np.round(grid.total_bounds)}; WGS84 bounds {np.round(out.total_bounds, 4)}"
    )


if __name__ == "__main__":
    main()
