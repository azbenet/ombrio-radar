"""
Builds worldwide forecast maps (rain, temperature, wind; every 3 hours, for the next day and a half) from the
ECMWF open data: IFS high-resolution forecast, 0.25 degrees, CC BY 4.0, a new run every 6 hours.

  build_forecast.py newest          prints "run=<YYYYMMDDHH>" of the newest complete run (for GITHUB_OUTPUT)
  build_forecast.py <run> <folder>  adds that run to <folder>:
      forecast.json                    like index.json; "t" is the start of the period of "stepMinutes"
      f/<run>_<hour>/{z}/{x}/{y}.png   rain, mean of the period: tiles as those of the radar
                                       (a missing tile means no rain)
      f/<run>_<hour>/t/{z}/{x}/{y}.png temperature 2 m above the ground at "t": grey level = degrees C + 100
      f/<run>_<hour>/w/{z}/{x}/{y}.png wind 10 m above the ground at "t": red = eastward, green = northward
                                       speed, both in m/s + 128
      The temperature and wind tiles are data, not pictures: the app gives them their colours.

The run before stays in the folder, for phones that still hold its frame list.
"""
import concurrent.futures
import datetime as dt
import io
import json
import multiprocessing
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.request

import numpy as np

ZMIN, ZMAX = 2, 4       # a pixel at zoom 4 is a third of a model cell
STEP = 3                # hours
FIRST, LAST = 6, 42     # hours after the run: it is published about 7 hours late, the next one 6 hours later
ZDATA = 3               # zoom of the temperature and wind tiles (two thirds of a model cell)
LOW, STEP_DBZ = 4., 1.   # about 0.06 mm/h; dBZ from one colour to the next
# ECMWF's own replicas of its open data
HOSTS = ["https://storage.googleapis.com/ecmwf-open-data", "https://ecmwf-forecasts.s3.eu-central-1.amazonaws.com"]


def get(path, span=None):
    """Bytes of a file, from the first replica that gives it."""
    error = None
    for attempt in range(3):
        for host in HOSTS:
            headers = {"Range": f"bytes={span[0]}-{span[1]}"} if span else {}
            try:
                with urllib.request.urlopen(urllib.request.Request(f"{host}/{path}", headers=headers), timeout=30) as r:
                    data = r.read()
                if span and len(data) != span[1] - span[0] + 1:
                    raise OSError(f"{len(data)} bytes instead of {span[1] - span[0] + 1}")
                return data
            except (OSError, urllib.error.URLError) as e:
                error = e
        if isinstance(error, urllib.error.HTTPError) and error.code == 404:
            break
        time.sleep(2 * 2 ** attempt)
    raise error


def name(run, hour):
    return f"{run:%Y%m%d}/{run:%H}z/ifs/0p25/oper/{run:%Y%m%d%H}0000-{hour}h-oper-fc"


def newest(now):
    run = now.replace(minute=0, second=0, microsecond=0) - dt.timedelta(hours=now.hour % 6 + 6)
    for _ in range(5):
        try:
            if b'"tp"' in get(name(run, LAST) + ".index"):
                return run
        except OSError as e:
            print(run, e, file=sys.stderr)
        run -= dt.timedelta(hours=6)
    sys.exit("no forecast run found")


UNITS = {"tp": "m", "2t": "K", "10u": "m s**-1", "10v": "m s**-1"}


def fields(run, hour):
    """param -> its values, 721 x 1440, north to south from 180 W. "tp": metres of rain and melted snow
    since the start of the run."""
    entries = [json.loads(line) for line in get(name(run, hour) + ".index").decode().splitlines() if line]
    return {p: field(run, hour, next(x for x in entries if x["param"] == p and x["levtype"] == "sfc")) for p in UNITS}


def field(run, hour, e):
    import eccodes
    g = eccodes.codes_new_from_message(get(name(run, hour) + ".grib2", (e["_offset"], e["_offset"] + e["_length"] - 1)))
    try:
        def key(k):
            return eccodes.codes_get(g, k)
        shape = key("Nj"), key("Ni")
        # anything else would put the rain in the wrong place
        assert shape == (721, 1440) and key("units") == UNITS[e["param"]], (shape, key("units"))
        assert key("latitudeOfFirstGridPointInDegrees") == 90 and key("jScansPositively") == 0
        assert key("validityDate") * 100 + key("validityTime") // 100 == int(f"{run + dt.timedelta(hours=hour):%Y%m%d%H}")
        west = key("longitudeOfFirstGridPointInDegrees")
        return np.roll(eccodes.codes_get_values(g).reshape(shape), round((west - 180) * 4), axis=1)
    finally:
        eccodes.codes_release(g)


def colours():
    """The radar's colours, 64 shades (enough, and half the size), with a soft edge: from nothing at LOW dBZ.
    The tiles are shown two to four times enlarged, where a hard edge would show its points."""
    from build_radar import STOPS
    first = STOPS[0]
    stops = [(LOW, (*first[1][:3], 0)), (first[0] + 1, first[1])] + STOPS[1:]
    xs = [s[0] for s in stops]
    rgba = [np.interp(LOW + np.arange(64) * STEP_DBZ, xs, [s[1][k] for s in stops]) for k in range(4)]
    return np.stack(rgba, 1).round().astype(np.uint8)


def cut(rate):
    """((z, x, y) -> 256 x 256 palette indexes) of the squares with rain; rate in mm/h."""
    field = np.sqrt(np.concatenate([rate, rate[:, :1]], 1))   # the root gives rounder shapes between the points
    tiles = {}
    for z in range(ZMIN, ZMAX + 1):
        n = 256 * 2 ** z
        px = (np.arange(n) + .5) / n
        x = px * 1440
        y = (90 - np.degrees(np.arctan(np.sinh(np.pi * (1 - 2 * px))))) * 4
        x0, y0 = x.astype(int), y.astype(int)
        fx, fy = x - x0, (y - y0)[:, None]
        rows = field[y0] * (1 - fy) + field[y0 + 1] * fy
        r = (rows[:, x0] * (1 - fx) + rows[:, x0 + 1] * fx) ** 2
        dbz = 10 * np.log10(200 * np.maximum(r, 1e-6) ** 1.6)
        idx = np.clip(np.round((dbz - LOW) / STEP_DBZ), 0, 63).astype(np.uint8)
        for ty in range(2 ** z):
            for tx in range(2 ** z):
                tile = idx[ty * 256:ty * 256 + 256, tx * 256:tx * 256 + 256]
                if tile.any():
                    tiles[(z, tx, ty)] = tile
    return tiles


def cut_data(bands):
    """((z, x, y) -> PNG) of whole numbers 0..255, one array for grey tiles or three for coloured ones."""
    from PIL import Image
    bands = [np.concatenate([b, b[:, :1]], 1) for b in bands]
    out = {}
    for z in [ZDATA]:
        n = 256 * 2 ** z
        px = (np.arange(n) + .5) / n
        x = px * 1440
        y = (90 - np.degrees(np.arctan(np.sinh(np.pi * (1 - 2 * px))))) * 4
        x0, y0 = x.astype(int), y.astype(int)
        fx, fy = x - x0, (y - y0)[:, None]
        grids = []
        for b in bands:
            rows = b[y0] * (1 - fy) + b[y0 + 1] * fy
            v = np.round(rows[:, x0] * (1 - fx) + rows[:, x0 + 1] * fx)
            grids.append(np.clip(v, 0, 255).astype(np.uint8))
        whole = Image.fromarray(grids[0] if len(grids) == 1 else np.stack(grids, -1))
        for ty in range(2 ** z):
            for tx in range(2 ** z):
                buf = io.BytesIO()
                whole.crop((tx * 256, ty * 256, tx * 256 + 256, ty * 256 + 256)).save(buf, "PNG", compress_level=9)
                out[(z, tx, ty)] = buf.getvalue()
    return out


def write_frame(folder, start, end):
    """The tiles of the period between two times of the forecast."""
    from build_radar import tile_png
    rate = np.maximum(end["tp"] - start["tp"], 0) * 1000 / STEP
    wet = float((rate > .1).mean())
    warm, east, north = start["2t"] - 273.15, start["10u"], start["10v"]
    if not (np.isfinite(rate).all() and .02 < wet < .5):
        raise ValueError(f"implausible rain in {folder}: {wet:.3f} of the points")
    if not (-95 < warm.min() < 0 < 20 < warm.max() < 62 and 5 < np.hypot(east, north).max() < 90):
        raise ValueError(f"implausible temperature or wind in {folder}")

    def write(path, png):
        os.makedirs(os.path.dirname(f"{folder}/{path}"), exist_ok=True)
        with open(f"{folder}/{path}", "wb") as fh:
            fh.write(png)

    pal, tiles = colours(), cut(rate)
    for (z, x, y), tile in tiles.items():
        write(f"{z}/{x}/{y}.png", tile_png(tile, pal))
    for layer, bands in (("t", [warm + 100]), ("w", [east + 128, north + 128, np.zeros_like(east)])):
        for (z, x, y), png in cut_data(bands).items():
            write(f"{layer}/{z}/{x}/{y}.png", png)
    print(folder, len(tiles), "rain tiles", f"{wet:.2f}", file=sys.stderr)


def build(run, out):
    stamp = f"{run:%Y%m%d%H}"
    try:
        with open(f"{out}/forecast.json") as fh:
            if json.load(fh)["run"] == stamp:
                print("already built", stamp, file=sys.stderr)
                return
    except (OSError, ValueError, KeyError):
        pass
    hours = list(range(FIRST, LAST + 1, STEP))
    with concurrent.futures.ThreadPoolExecutor(3) as pool:
        data = dict(zip(hours, pool.map(lambda h: fields(run, h), hours)))
    stamps = [f"{stamp}_{h:03d}" for h in hours[:-1]]
    # one process per period
    with concurrent.futures.ProcessPoolExecutor(os.cpu_count(), mp_context=multiprocessing.get_context("fork")) as pool:
        list(pool.map(write_frame, [f"{out}/f/{s}" for s in stamps], [data[h] for h in hours], [data[h] for h in hours[1:]]))
    frames = [{"t": int((run + dt.timedelta(hours=h)).timestamp() * 1000), "id": s} for h, s in zip(hours, stamps)]
    size = 256 * 2 ** ZMAX
    with open(f"{out}/forecast.json", "w") as fh:
        json.dump({
            "generated": int(time.time() * 1000), "run": stamp, "stepMinutes": STEP * 60,
            "tiles": "f/{id}/{z}/{x}/{y}.png", "minZoom": ZMIN, "maxZoom": ZMAX, "frames": frames,
            "layers": {
                "temperature": {"tiles": "f/{id}/t/{z}/{x}/{y}.png", "minZoom": ZDATA, "maxZoom": ZDATA},
                "wind": {"tiles": "f/{id}/w/{z}/{x}/{y}.png", "minZoom": ZDATA, "maxZoom": ZDATA},
            },
            "coverage": {"zoom": ZMAX, "x0": 0, "y0": 0, "cell": size, "rows": ["1"]},
            "credit": "ECMWF IFS open data (CC BY 4.0), modified",
        }, fh, separators=(",", ":"))
    # this run and the one before it stay
    runs = sorted({d[:10] for d in os.listdir(f"{out}/f")})
    for d in os.listdir(f"{out}/f"):
        if re.fullmatch(r"\d{10}_\d{3}", d) and d[:10] in runs[:-2]:
            shutil.rmtree(f"{out}/f/{d}")


if __name__ == "__main__":
    if sys.argv[1] == "newest":
        print(f"run={newest(dt.datetime.now(dt.timezone.utc)):%Y%m%d%H}")
    else:
        build(dt.datetime.strptime(sys.argv[1], "%Y%m%d%H").replace(tzinfo=dt.timezone.utc), sys.argv[2])
