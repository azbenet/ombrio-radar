"""
Builds the rain-radar frames for Ombrio from the EUMETNET OPERA maximum-reflectivity composite
(CC BY 4.0, open S3 bucket, a new composite every 5 minutes).

Output (in ./site):
  index.json                      frame list, tile URL pattern, coverage grid and credit
  t/<UTC time>/{z}/{x}/{y}.png    transparent 256-px Web-Mercator tiles per frame, coloured by dBZ
                                  (tiles with no rain are left out: a missing tile means dry)
"""
import datetime as dt
import io
import json
import os
import re
import sys
import urllib.request

import numpy as np
import rasterio
from PIL import Image
from rasterio.transform import from_origin
from rasterio.warp import Resampling, reproject, transform_bounds

BUCKET = "https://s3.r1.cloud.eumetsat.int/openradar-24h"
STEP_MIN = 10          # one frame every 10 minutes
HISTORY_MIN = 120      # the last two hours
ZMAX = 6               # finest tile zoom (about 2.4 km a pixel at the equator, 1.6 km in mid-Europe)
ZMIN = 2               # coarsest tile zoom (the app's minimum zoom)
CELL = 64              # coverage grid cell, in pixels at ZMAX (about 100 km in mid-Europe)
MIN_DBZ = 8.0          # below this it is drizzle-level noise: left transparent
NO_DATA = -200.0       # outside radar coverage
DRY = -100.0           # covered, no echo
HALF = 20037508.342789244
PX = 2 * HALF / (256 * 2 ** ZMAX)   # metres per pixel at ZMAX
OUT = sys.argv[1] if len(sys.argv) > 1 else "site"

# dBZ -> colour (light rain blue, then green, yellow, orange, red, magenta for hail-level echoes)
STOPS = [
    (8, (120, 200, 255, 120)), (15, (70, 160, 255, 190)), (20, (40, 120, 245, 215)),
    (25, (40, 190, 90, 225)), (30, (150, 215, 50, 230)), (35, (255, 225, 60, 235)),
    (40, (255, 160, 40, 240)), (45, (250, 80, 50, 245)), (50, (215, 40, 120, 250)),
    (55, (160, 60, 220, 255)), (70, (240, 200, 255, 255)),
]

def palette():
    """Palette entry 0 is transparent; entries 1..255 cover MIN_DBZ..70 dBZ."""
    xs = np.array([s[0] for s in STOPS], float)
    cols = np.array([s[1] for s in STOPS], float)
    dbz = np.linspace(MIN_DBZ, 70, 255)
    rgba = np.stack([np.interp(dbz, xs, cols[:, k]) for k in range(4)], 1).round().astype(np.uint8)
    return np.vstack([[0, 0, 0, 0], rgba])


def list_keys(day):
    url = f"{BUCKET}?list-type=2&prefix={day:%Y/%m/%d}/OPERA/COMP/&max-keys=1000"
    xml = urllib.request.urlopen(url, timeout=60).read().decode()
    return re.findall(r"<Key>([^<]+@DBZH\.tiff)</Key>", xml)


def frame_time(key):
    return dt.datetime.strptime(re.search(r"@(\d{8}T\d{4})@", key).group(1), "%Y%m%dT%H%M").replace(tzinfo=dt.timezone.utc)


def tile_png(idx, pal):
    img = Image.fromarray(idx, "P")
    img.putpalette(pal[:, :3].flatten().tolist())
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True, transparency=bytes(pal[:, 3].tolist()))
    return buf.getvalue()


def max_pool(a, f):
    if f == 1:
        return a
    h, w = a.shape
    return a.reshape(h // f, f, w // f, f).max(axis=(1, 3))


def main():
    now = dt.datetime.now(dt.timezone.utc)
    keys = list_keys(now - dt.timedelta(days=1)) + list_keys(now)
    by_time = {frame_time(k): k for k in keys}
    if not by_time:
        sys.exit("no composites found")
    latest = max(by_time)
    wanted = [t for t in sorted(by_time) if t > latest - dt.timedelta(minutes=HISTORY_MIN + 1)
              and (latest - t).total_seconds() / 60 % STEP_MIN == 0]

    pal = palette()
    frames, grid, covered, files = [], None, None, 0
    for t in wanted:
        raw = urllib.request.urlopen(f"{BUCKET}/{by_time[t]}", timeout=120).read()
        with rasterio.MemoryFile(raw) as mem, mem.open() as src:
            band = src.read(1)
            dbz = np.where(band < -1e5, NO_DATA, np.where(np.isnan(band), DRY, band)).astype(np.float32)
            if grid is None:
                # the ZMAX tiles that hold the composite: a pixel grid aligned with them
                west, south, east, north = transform_bounds(src.crs, "EPSG:3857", *src.bounds)
                tx0, tx1 = int((west + HALF) // (256 * PX)), int((east + HALF) // (256 * PX))
                ty0, ty1 = int((HALF - north) // (256 * PX)), int((HALF - south) // (256 * PX))
                grid = (tx0, ty0, tx1 - tx0 + 1, ty1 - ty0 + 1)
                dst_tr = from_origin(-HALF + tx0 * 256 * PX, HALF - ty0 * 256 * PX, PX, PX)
            tx0, ty0, nx, ny = grid
            out = np.full((ny * 256, nx * 256), NO_DATA, np.float32)
            reproject(dbz, out, src_transform=src.transform, src_crs=src.crs, src_nodata=None,
                      dst_transform=dst_tr, dst_crs="EPSG:3857", dst_nodata=NO_DATA, resampling=Resampling.max)
        covered = (out > (NO_DATA + DRY) / 2) if covered is None else covered | (out > (NO_DATA + DRY) / 2)
        idx = np.where(out < MIN_DBZ, 0, 1 + np.clip((out - MIN_DBZ) / (70 - MIN_DBZ) * 254, 0, 254)).astype(np.uint8)
        stamp = f"{t:%Y%m%dT%H%M}"
        n = 0
        for z in range(ZMIN, ZMAX + 1):
            f = 2 ** (ZMAX - z)           # ZMAX pixels per pixel at this zoom
            span = 256 * f                 # ZMAX pixels per tile at this zoom
            for y in range((ty0 * 256) // span, ((ty0 + ny) * 256 - 1) // span + 1):
                for x in range((tx0 * 256) // span, ((tx0 + nx) * 256 - 1) // span + 1):
                    r0, c0 = y * span - ty0 * 256, x * span - tx0 * 256
                    block = np.zeros((span, span), np.uint8)
                    rs, cs = max(r0, 0), max(c0, 0)
                    re_, ce = min(r0 + span, idx.shape[0]), min(c0 + span, idx.shape[1])
                    if re_ <= rs or ce <= cs:
                        continue
                    block[rs - r0:re_ - r0, cs - c0:ce - c0] = idx[rs:re_, cs:ce]
                    tile = max_pool(block, f)
                    if not tile.any():
                        continue
                    os.makedirs(f"{OUT}/t/{stamp}/{z}/{x}", exist_ok=True)
                    with open(f"{OUT}/t/{stamp}/{z}/{x}/{y}.png", "wb") as fh:
                        fh.write(tile_png(tile, pal))
                    n += 1
        files += n
        frames.append({"t": int(t.timestamp() * 1000), "id": stamp})
        print(stamp, n, "tiles", file=sys.stderr)

    # coverage grid: one character per CELL x CELL block of ZMAX pixels, "1" where radar sees
    tx0, ty0, nx, ny = grid
    h, w = covered.shape
    cov = covered[: h - h % CELL, : w - w % CELL].reshape(h // CELL, CELL, w // CELL, CELL).mean(axis=(1, 3)) >= 0.3
    index = {
        "generated": int(now.timestamp() * 1000),
        "stepMinutes": STEP_MIN,
        "tiles": "t/{id}/{z}/{x}/{y}.png",
        "minZoom": ZMIN,
        "maxZoom": ZMAX,
        "frames": frames,
        "coverage": {"zoom": ZMAX, "x0": tx0 * 256, "y0": ty0 * 256, "cell": CELL,
                     "rows": ["".join("1" if c else "0" for c in row) for row in cov]},
        "credit": "EUMETNET OPERA radar composite (CC BY 4.0), modified",
    }
    with open(f"{OUT}/index.json", "w") as f:
        json.dump(index, f, separators=(",", ":"))
    print(len(frames), "frames,", files, "tiles,", os.path.getsize(f"{OUT}/index.json"), "bytes index", file=sys.stderr)


if __name__ == "__main__":
    main()
