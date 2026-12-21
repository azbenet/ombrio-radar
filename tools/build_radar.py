"""
Builds the rain-radar frames for Ombrio from open national radar composites:

  Europe   EUMETNET OPERA maximum-reflectivity composite (CC BY 4.0), every 5 minutes
  US       NOAA MRMS merged reflectivity composite (public domain), every 2 minutes: the lower 48
           states (with the Canadian radars near the border, so most of southern Canada), Alaska,
           Hawaii and the Caribbean (Puerto Rico)
  Canada   Environment and Climate Change Canada national radar (Data Server End-use Licence), every 6 minutes

Every frame is a 10-minute slot; each source gives the picture closest before the slot.

Output (in ./site):
  index.json                      frame list, tile URL pattern, coverage grid and credit
  t/<UTC time>/{z}/{x}/{y}.png    transparent 256-px Web-Mercator tiles per frame, coloured by dBZ
                                  (tiles with no rain are left out: a missing tile means dry)
"""
import concurrent.futures
import datetime as dt
import gzip
import io
import json
import multiprocessing
import os
import re
import sys
import tempfile
import urllib.parse
import urllib.request

import numpy as np
import rasterio
import rasterio.coords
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
    """EUMETNET OPERA: GeoTIFF (nodata -9.999e6 = no coverage, NaN = no echo), or the same picture as
    ODIM HDF5 when no GeoTIFF is published for that time (nodata = no coverage, undetect = no echo)."""
    name = "OPERA"
    bucket = "https://s3.r1.cloud.eumetsat.int/openradar-24h"

    def list(self, now):
        out = {}
        for day in (now - dt.timedelta(days=1), now):
            for k in s3_keys(self.bucket, f"{day:%Y/%m/%d}/OPERA/COMP/", r"@DBZH\.(?:tiff|h5)"):
                t = dt.datetime.strptime(re.search(r"@(\d{8}T\d{4})@", k).group(1), "%Y%m%dT%H%M")
                t = t.replace(tzinfo=dt.timezone.utc)
                if t not in out or k.endswith(".tiff"):  # the GeoTIFF when both exist
                    out[t] = f"{self.bucket}/{k}"
        return out

    def fetch(self, url):
        return urllib.request.urlopen(url, timeout=120).read()

    def read(self, raw):
        if raw[:4] == b"\x89HDF":
            return self.read_odim(raw)
        with rasterio.MemoryFile(raw) as mem, mem.open() as src:
            band = src.read(1)
            dbz = np.where(band < -1e5, NO_DATA, np.where(np.isnan(band), DRY, band)).astype(np.float32)
            return dbz, src.transform, src.crs, src.bounds

    @staticmethod
    def read_odim(raw):
        import h5py
        from rasterio.crs import CRS
        from rasterio.warp import transform as warp_points
        def text(v):
            return v.decode() if isinstance(v, bytes) else str(v)
        with h5py.File(io.BytesIO(raw), "r") as f:
            where = dict(f["where"].attrs)
            what = dict(f["dataset1/data1/what"].attrs)
            data = f["dataset1/data1/data"][:]
        crs = CRS.from_proj4(text(where["projdef"]))
        (x0,), (y0,) = warp_points("EPSG:4326", crs, [float(where["UL_lon"])], [float(where["UL_lat"])])
        dx, dy = float(where["xscale"]), float(where["yscale"])
        x0, y0 = round(x0 / dx) * dx, round(y0 / dy) * dy   # the corner sits on the grid, up to rounding
        gain, offset = float(what.get("gain", 1.0)), float(what.get("offset", 0.0))
        nodata, undetect = what.get("nodata"), what.get("undetect")
        dbz = (data * gain + offset).astype(np.float32)
        if undetect is not None:
            dbz[data == undetect] = DRY
        if nodata is not None:
            dbz[data == nodata] = NO_DATA
        dbz[~np.isfinite(dbz)] = DRY
        h, w = data.shape
        transform = from_origin(x0, y0, dx, dy)
        bounds = rasterio.coords.BoundingBox(x0, y0 - h * dy, x0 + w * dx, y0)
        return dbz, transform, crs, bounds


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

    def fetch(self, url):
        return urllib.request.urlopen(url, timeout=120).read()

    def read(self, raw):
        raw = gzip.decompress(raw)
        with tempfile.NamedTemporaryFile(suffix=".grib2") as f:  # GDAL's GRIB driver wants a real file
            f.write(raw)
            f.flush()
            with rasterio.open(f.name) as src:
                band = src.read(1)
                dbz = np.where(band <= -998, NO_DATA, np.where(band <= -98, DRY, band)).astype(np.float32)
                return dbz, src.transform, "EPSG:4326", src.bounds


class Eccc:
    """Environment and Climate Change Canada national radar (1 km, every 6 minutes), from the GeoMet
    map service. It only gives pictures, coloured in 14 rain-rate classes, so each colour is turned
    back into reflectivity (Marshall-Palmer, Z = 200 R^1.6, at the class's middle rain rate).
    A second layer gives the radars' coverage."""
    name = "ECCC"
    wms = "https://geo.weather.gc.ca/geomet?service=WMS&version=1.3.0"
    # tiles at ZMAX that hold Canada: 146 W to 50 W, 41 N to 70 N
    grid = (6, 14, 17, 10)
    # class colour -> rain rate class (mm/h), lowest first
    classes = [((153, 204, 255), 0.1, 1), ((0, 153, 255), 1, 2), ((0, 255, 102), 2, 4), ((0, 204, 0), 4, 8),
               ((0, 153, 0), 8, 12), ((0, 102, 0), 12, 16), ((255, 255, 0), 16, 24), ((255, 204, 0), 24, 32),
               ((255, 153, 0), 32, 50), ((255, 102, 0), 50, 64), ((255, 0, 0), 64, 100), ((255, 0, 153), 100, 125),
               ((153, 51, 204), 125, 200), ((102, 0, 153), 200, 312)]

    def __init__(self):
        self.coverage = None

    def list(self, now):
        xml = urllib.request.urlopen(f"{self.wms}&request=GetCapabilities&layer=RADAR_1KM_RRAI", timeout=60).read().decode()
        m = re.search(r'<Dimension name="time"[^>]*>([^/<]+)/([^/<]+)/PT(\d+)M</Dimension>', xml)
        if not m:
            return {}
        start, end = (dt.datetime.strptime(v, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc) for v in m.group(1, 2))
        out, t = {}, start
        while t <= end:
            out[t] = f"{t:%Y-%m-%dT%H:%M:%SZ}"
            t += dt.timedelta(minutes=int(m.group(3)))
        return out

    def _get(self, layer, style, extra=""):
        tx0, ty0, nx, ny = self.grid
        size = 256 * PX
        bbox = f"{-HALF + tx0 * size},{HALF - (ty0 + ny) * size},{-HALF + (tx0 + nx) * size},{HALF - ty0 * size}"
        url = (f"{self.wms}&request=GetMap&layers={layer}&styles={style}&crs=EPSG:3857&bbox={bbox}"
               f"&width={nx * 256}&height={ny * 256}&format=image/png&transparent=true{extra}")
        raw = urllib.request.urlopen(url, timeout=120).read()
        return np.asarray(Image.open(io.BytesIO(raw)).convert("RGBA"))

    def fetch(self, when):
        return self._get("RADAR_1KM_RRAI", "Radar-Rain_Dis-14colors", f"&time={when}")

    def prepare(self):
        # the inverse coverage layer is half-transparent grey where no radar sees
        self.coverage = self._get("RADAR_COVERAGE_RRAI.INV", "")[:, :, 3] < 64

    def read(self, img):
        if self.coverage is None:
            self.prepare()
        rgb, alpha = img[:, :, :3].astype(np.int32), img[:, :, 3]
        dbz = np.where(self.coverage, DRY, NO_DATA).astype(np.float32)
        for colour, lo, hi in self.classes:
            near = (np.abs(rgb - np.array(colour)).sum(axis=2) <= 24) & (alpha > 128)
            dbz[near] = 10 * np.log10(200 * (lo * hi) ** 0.8)
        tx0, ty0, nx, ny = self.grid
        transform = from_origin(-HALF + tx0 * 256 * PX, HALF - ty0 * 256 * PX, PX, PX)
        # bounds a metre inside the grid, so the grid comes out the same
        bounds = rasterio.coords.BoundingBox(-HALF + tx0 * 256 * PX + 1, HALF - (ty0 + ny) * 256 * PX + 1,
                                             -HALF + (tx0 + nx) * 256 * PX - 1, HALF - ty0 * 256 * PX - 1)
        return dbz, transform, "EPSG:3857", bounds


SOURCES = [Opera(), Mrms("CONUS"), Mrms("ALASKA"), Mrms("HAWAII"), Mrms("CARIB"), Eccc()]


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


RAWS = {}


def build_slot(t):
    """Makes one frame's tiles from every source's picture for slot t (runs in a worker process)."""
    pal = palette()
    tiles, used, seen_by, grids = {}, [], {}, {}
    for s in SOURCES:
        raw = RAWS.get((t, s.name))
        if raw is None:
            continue
        try:
            dbz, transform, crs, bounds = s.read(raw)
        except Exception as e:  # one broken file must not stop the others
            print(s.name, t, "failed:", e, file=sys.stderr)
            continue
        grids[s.name] = grid_for(bounds, crs)
        out = to_mercator(dbz, transform, crs, grids[s.name])
        seen = out > (NO_DATA + DRY) / 2
        seen_by[s.name] = (np.packbits(seen), seen.shape)
        idx = np.where(out < MIN_DBZ, 0, 1 + np.clip((out - MIN_DBZ) / (70 - MIN_DBZ) * 254, 0, 254)).astype(np.uint8)
        cut_tiles(idx, grids[s.name], tiles)
        used.append(s.name)
    stamp = f"{t:%Y%m%dT%H%M}"
    for (z, x, y), tile in tiles.items():
        os.makedirs(f"{OUT}/t/{stamp}/{z}/{x}", exist_ok=True)
        with open(f"{OUT}/t/{stamp}/{z}/{x}/{y}.png", "wb") as fh:
            fh.write(tile_png(tile, pal))
    return t, used, len(tiles), seen_by, grids


def main():
    now = dt.datetime.now(dt.timezone.utc)
    def listing(s):
        try:
            return s.list(now)
        except Exception as e:  # one service that is down or slow must not stop the others
            print(s.name, "list failed:", e, file=sys.stderr)
            return {}

    avail = {s.name: listing(s) for s in SOURCES}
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

    # pick each source's picture for each slot, then download them all at once
    picks = {}
    for t in slots:
        for s in SOURCES:
            near = [u for u in avail[s.name] if t - dt.timedelta(minutes=6) <= u <= t]
            if near:
                picks[(t, s.name)] = avail[s.name][max(near)]
    by_name = {s.name: s for s in SOURCES}

    def get(item):
        (t, name), key = item
        try:
            return (t, name), by_name[name].fetch(key)
        except Exception as e:  # one missing file must not stop the others
            print(name, t, "download failed:", e, file=sys.stderr)
            return (t, name), None

    with concurrent.futures.ThreadPoolExecutor(12) as pool:
        raws = dict(pool.map(get, picks.items()))

    global RAWS
    RAWS = raws
    for s in SOURCES:  # one-off downloads, before the work is shared out
        try:
            getattr(s, "prepare", lambda: None)()
        except Exception as e:
            print(s.name, "prepare failed:", e, file=sys.stderr)
    # one process per slot (the reprojection and tile cutting use the processor, not the network)
    grids, covered = {}, {}
    frames, files = [], 0
    with concurrent.futures.ProcessPoolExecutor(os.cpu_count(), mp_context=multiprocessing.get_context("fork")) as pool:
        for t, used, n, seen_by, grids_by in pool.map(build_slot, slots):
            grids.update(grids_by)
            for name, (packed, shape) in seen_by.items():
                seen = np.unpackbits(packed, count=shape[0] * shape[1]).reshape(shape).astype(bool)
                covered[name] = seen if name not in covered else covered[name] | seen
            files += n
            stamp = f"{t:%Y%m%dT%H%M}"
            if used:
                frames.append({"t": int(t.timestamp() * 1000), "id": stamp})
            print(stamp, "+".join(used) or "nothing", n, "tiles", file=sys.stderr)

    # A source with no picture in these two hours (its service is down) but one in the last two days:
    # its area goes in a separate "paused" grid, so the app can say "temporarily unavailable" there
    # instead of "not covered". The main coverage grid keeps only what the frames really show.
    paused, paused_since = {}, {}
    for s in SOURCES:
        if s.name in covered or not avail[s.name]:
            continue
        newest = max(avail[s.name])
        if now - newest > dt.timedelta(hours=48):
            continue
        try:
            dbz, transform, crs, bounds = s.read(s.fetch(avail[s.name][newest]))
            grids[s.name] = grid_for(bounds, crs)
            paused[s.name] = to_mercator(dbz, transform, crs, grids[s.name]) > (NO_DATA + DRY) / 2
            paused_since[s.name] = int(newest.timestamp() * 1000)
            print(s.name, "paused since", newest, file=sys.stderr)
        except Exception as e:
            print(s.name, "paused coverage failed:", e, file=sys.stderr)

    # coverage grids over all regions: one character per CELL x CELL block of ZMAX pixels, "1" where radar sees
    gx0 = min(g[0] for g in grids.values()) * 256
    gy0 = min(g[1] for g in grids.values()) * 256
    gx1 = max((g[0] + g[2]) for g in grids.values()) * 256
    gy1 = max((g[1] + g[3]) for g in grids.values()) * 256
    gx0, gy0 = gx0 - gx0 % CELL, gy0 - gy0 % CELL

    def cell_grid(masks):
        cov = np.zeros(((gy1 - gy0 + CELL - 1) // CELL, (gx1 - gx0 + CELL - 1) // CELL))
        for name, seen in masks.items():
            tx0, ty0, _, _ = grids[name]
            h, w = seen.shape
            frac = seen[: h - h % CELL, : w - w % CELL].reshape(h // CELL, CELL, w // CELL, CELL).mean(axis=(1, 3))
            r, c = (ty0 * 256 - gy0) // CELL, (tx0 * 256 - gx0) // CELL
            cov[r:r + frac.shape[0], c:c + frac.shape[1]] = np.maximum(cov[r:r + frac.shape[0], c:c + frac.shape[1]], frac)
        return cov >= 0.3

    live = cell_grid(covered)
    down = cell_grid(paused) & ~live
    def rows(grid):
        return ["".join("1" if c else "0" for c in row) for row in grid]
    index = {
        "generated": int(now.timestamp() * 1000),
        "stepMinutes": STEP_MIN,
        "tiles": "t/{id}/{z}/{x}/{y}.png",
        "minZoom": ZMIN,
        "maxZoom": ZMAX,
        "frames": frames,
        "coverage": {"zoom": ZMAX, "x0": int(gx0), "y0": int(gy0), "cell": CELL, "rows": rows(live)},
        # same layout as coverage: areas whose radar service is down for now (empty when all work)
        "paused": {"zoom": ZMAX, "x0": int(gx0), "y0": int(gy0), "cell": CELL, "rows": rows(down) if down.any() else [],
                   "since": paused_since},
        "credit": "EUMETNET OPERA radar composite (CC BY 4.0), modified; NOAA MRMS; Environment and Climate Change Canada",
    }
    with open(f"{OUT}/index.json", "w") as f:
        json.dump(index, f, separators=(",", ":"))
    print(len(frames), "frames,", files, "tiles,", os.path.getsize(f"{OUT}/index.json"), "bytes index", file=sys.stderr)


if __name__ == "__main__":
    main()
