"""
Builds the rain-radar frames for Ombrio from open national radar composites:

  Europe   EUMETNET OPERA maximum-reflectivity composite (CC BY 4.0), every 5 minutes
  US       NOAA MRMS merged reflectivity composite (public domain), every 2 minutes: the lower 48
           states (with the Canadian radars near the border, so most of southern Canada), Alaska,
           Hawaii and the Caribbean (Puerto Rico)

Every frame is a 10-minute slot; each source gives the picture closest before the slot.

Output (in ./site):
  index.json                      frame list, tile URL pattern, coverage grid and credit
  t/<UTC time>/{z}/{x}/{y}.png    transparent 256-px Web-Mercator tiles per frame, coloured by dBZ
                                  (tiles with no rain are left out: a missing tile means dry)
"""
import datetime as dt
import gzip
import io
import json
import os
import re
import sys
import tempfile
import urllib.parse
import urllib.request

import numpy as np
import rasterio
from PIL import Image
from rasterio.transform import from_origin
from rasterio.warp import Resampling, reproject, transform_bounds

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


def s3_keys(bucket, prefix, pattern):
    keys, token = [], None
    while True:
        url = f"{bucket}?list-type=2&prefix={prefix}&max-keys=1000" + (f"&continuation-token={urllib.parse.quote(token)}" if token else "")
        xml = urllib.request.urlopen(url, timeout=60).read().decode()
        keys += re.findall(rf"<Key>([^<]*{pattern})</Key>", xml)
        m = re.search(r"<NextContinuationToken>([^<]+)</NextContinuationToken>", xml)
        if not m:
            return keys
        token = m.group(1)



class Opera:
    """EUMETNET OPERA: GeoTIFF, nodata -9.999e6 = no coverage, NaN = no echo."""
    name = "OPERA"
    bucket = "https://s3.r1.cloud.eumetsat.int/openradar-24h"

    def list(self, now):
        out = {}
        for day in (now - dt.timedelta(days=1), now):
            for k in s3_keys(self.bucket, f"{day:%Y/%m/%d}/OPERA/COMP/", r"@DBZH\.tiff"):
                t = dt.datetime.strptime(re.search(r"@(\d{8}T\d{4})@", k).group(1), "%Y%m%dT%H%M")
                out[t.replace(tzinfo=dt.timezone.utc)] = f"{self.bucket}/{k}"
        return out

    def read(self, url):
        raw = urllib.request.urlopen(url, timeout=120).read()
        with rasterio.MemoryFile(raw) as mem, mem.open() as src:
            band = src.read(1)
            dbz = np.where(band < -1e5, NO_DATA, np.where(np.isnan(band), DRY, band)).astype(np.float32)
            return dbz, src.transform, src.crs, src.bounds


class Mrms:
    """NOAA MRMS (0.01 degree): GRIB2, -999 = no coverage, -99 = no echo."""
    bucket = "https://noaa-mrms-pds.s3.amazonaws.com"

    def __init__(self, region):
        self.name = f"MRMS-{region}"
        self.product = f"{region}/MergedReflectivityQCComposite_00.50"

    def list(self, now):
        out = {}
        for day in (now - dt.timedelta(days=1), now):
            for k in s3_keys(self.bucket, f"{self.product}/{day:%Y%m%d}/", r"\.grib2\.gz"):
                t = dt.datetime.strptime(re.search(r"_(\d{8}-\d{6})\.grib2", k).group(1), "%Y%m%d-%H%M%S")
                out[t.replace(tzinfo=dt.timezone.utc)] = f"{self.bucket}/{k}"
        return out

    def read(self, url):
        raw = gzip.decompress(urllib.request.urlopen(url, timeout=120).read())
        with tempfile.NamedTemporaryFile(suffix=".grib2") as f:  # GDAL's GRIB driver wants a real file
            f.write(raw)
            f.flush()
            with rasterio.open(f.name) as src:
                band = src.read(1)
                dbz = np.where(band <= -998, NO_DATA, np.where(band <= -98, DRY, band)).astype(np.float32)
                return dbz, src.transform, "EPSG:4326", src.bounds


SOURCES = [Opera(), Mrms("CONUS"), Mrms("ALASKA"), Mrms("HAWAII"), Mrms("CARIB")]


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


def grid_for(bounds, crs):
    """The ZMAX tiles that hold a composite: (first tile x, first tile y, tiles across, tiles down)."""
    west, south, east, north = transform_bounds(crs, "EPSG:3857", *bounds)
    north, south = min(north, HALF * 0.999), max(south, -HALF * 0.999)
    tx0, tx1 = int((west + HALF) // (256 * PX)), int((east + HALF) // (256 * PX))
    ty0, ty1 = int((HALF - north) // (256 * PX)), int((HALF - south) // (256 * PX))
    return tx0, ty0, tx1 - tx0 + 1, ty1 - ty0 + 1


def to_mercator(dbz, transform, crs, grid):
    tx0, ty0, nx, ny = grid
    out = np.full((ny * 256, nx * 256), NO_DATA, np.float32)
    reproject(dbz, out, src_transform=transform, src_crs=crs, src_nodata=None,
              dst_transform=from_origin(-HALF + tx0 * 256 * PX, HALF - ty0 * 256 * PX, PX, PX),
              dst_crs="EPSG:3857", dst_nodata=NO_DATA, resampling=Resampling.max)
    return out


def cut_tiles(idx, grid, tiles):
    """Adds the tiles of one region to `tiles` ((z, x, y) -> 256x256 palette indexes), keeping the
    strongest echo where regions share a low-zoom tile."""
    tx0, ty0, nx, ny = grid
    for z in range(ZMIN, ZMAX + 1):
        f = 2 ** (ZMAX - z)           # ZMAX pixels per pixel at this zoom
        span = 256 * f                 # ZMAX pixels per tile at this zoom
        for y in range((ty0 * 256) // span, ((ty0 + ny) * 256 - 1) // span + 1):
            for x in range((tx0 * 256) // span, ((tx0 + nx) * 256 - 1) // span + 1):
                r0, c0 = y * span - ty0 * 256, x * span - tx0 * 256
                rs, cs = max(r0, 0), max(c0, 0)
                re_, ce = min(r0 + span, idx.shape[0]), min(c0 + span, idx.shape[1])
                if re_ <= rs or ce <= cs:
                    continue
                part = idx[rs:re_, cs:ce]
                if not part.any():
                    continue
                block = np.zeros((span, span), np.uint8)
                block[rs - r0:re_ - r0, cs - c0:ce - c0] = part
                tile = max_pool(block, f)
                key = (z, x, y)
                tiles[key] = np.maximum(tiles[key], tile) if key in tiles else tile


def main():
    now = dt.datetime.now(dt.timezone.utc)
    avail = {s.name: s.list(now) for s in SOURCES}
    for s in SOURCES:
        print(s.name, len(avail[s.name]), "pictures, newest", max(avail[s.name], default=None), file=sys.stderr)
    newest = [max(a) for a in avail.values() if a]
    if not newest:
        sys.exit("no composites found")
    # newest 10-minute slot that the sources that are working have reached
    working = [t for t in newest if now - t < dt.timedelta(hours=1)] or newest
    last = min(working)
    # rounded down to 5 minutes (the job runs every 5 minutes); the frames are 10 minutes apart from there
    last = last.replace(minute=last.minute - last.minute % 5, second=0, microsecond=0)
    slots = [last - dt.timedelta(minutes=STEP_MIN * i) for i in range(HISTORY_MIN // STEP_MIN, -1, -1)]

    pal = palette()
    grids, covered = {}, {}
    frames, files = [], 0
    for t in slots:
        tiles, used = {}, []
        for s in SOURCES:
            # the newest picture at or before the slot, at most 6 minutes old
            near = [u for u in avail[s.name] if t - dt.timedelta(minutes=6) <= u <= t]
            if not near:
                continue
            pic = max(near)
            try:
                dbz, transform, crs, bounds = s.read(avail[s.name][pic])
            except Exception as e:  # one broken file must not stop the others
                print(s.name, pic, "failed:", e, file=sys.stderr)
                continue
            if s.name not in grids:
                grids[s.name] = grid_for(bounds, crs)
                print(s.name, "bounds", [round(b, 2) for b in bounds], "grid", grids[s.name], file=sys.stderr)
            out = to_mercator(dbz, transform, crs, grids[s.name])
            seen = out > (NO_DATA + DRY) / 2
            covered[s.name] = seen if s.name not in covered else covered[s.name] | seen
            idx = np.where(out < MIN_DBZ, 0, 1 + np.clip((out - MIN_DBZ) / (70 - MIN_DBZ) * 254, 0, 254)).astype(np.uint8)
            cut_tiles(idx, grids[s.name], tiles)
            used.append(s.name)
        stamp = f"{t:%Y%m%dT%H%M}"
        for (z, x, y), tile in tiles.items():
            os.makedirs(f"{OUT}/t/{stamp}/{z}/{x}", exist_ok=True)
            with open(f"{OUT}/t/{stamp}/{z}/{x}/{y}.png", "wb") as fh:
                fh.write(tile_png(tile, pal))
        files += len(tiles)
        if used:
            frames.append({"t": int(t.timestamp() * 1000), "id": stamp})
        print(stamp, "+".join(used) or "nothing", len(tiles), "tiles", file=sys.stderr)

    # coverage grid over all regions: one character per CELL x CELL block of ZMAX pixels, "1" where radar sees
    gx0 = min(g[0] for g in grids.values()) * 256
    gy0 = min(g[1] for g in grids.values()) * 256
    gx1 = max((g[0] + g[2]) for g in grids.values()) * 256
    gy1 = max((g[1] + g[3]) for g in grids.values()) * 256
    gx0, gy0 = gx0 - gx0 % CELL, gy0 - gy0 % CELL
    cov = np.zeros(((gy1 - gy0 + CELL - 1) // CELL, (gx1 - gx0 + CELL - 1) // CELL))
    for name, seen in covered.items():
        tx0, ty0, _, _ = grids[name]
        h, w = seen.shape
        frac = seen[: h - h % CELL, : w - w % CELL].reshape(h // CELL, CELL, w // CELL, CELL).mean(axis=(1, 3))
        r, c = (ty0 * 256 - gy0) // CELL, (tx0 * 256 - gx0) // CELL
        cov[r:r + frac.shape[0], c:c + frac.shape[1]] = np.maximum(cov[r:r + frac.shape[0], c:c + frac.shape[1]], frac)
    index = {
        "generated": int(now.timestamp() * 1000),
        "stepMinutes": STEP_MIN,
        "tiles": "t/{id}/{z}/{x}/{y}.png",
        "minZoom": ZMIN,
        "maxZoom": ZMAX,
        "frames": frames,
        "coverage": {"zoom": ZMAX, "x0": int(gx0), "y0": int(gy0), "cell": CELL,
                     "rows": ["".join("1" if c >= 0.3 else "0" for c in row) for row in cov]},
        "credit": "EUMETNET OPERA radar composite (CC BY 4.0), modified; NOAA MRMS",
    }
    with open(f"{OUT}/index.json", "w") as f:
        json.dump(index, f, separators=(",", ":"))
    print(len(frames), "frames,", files, "tiles,", os.path.getsize(f"{OUT}/index.json"), "bytes index", file=sys.stderr)


if __name__ == "__main__":
    main()
