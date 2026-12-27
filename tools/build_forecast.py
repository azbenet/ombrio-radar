"""
Builds the worldwide rain-forecast frames (mean of every 3 hours, for the next day and a half) from the
ECMWF open data: IFS high-resolution forecast, 0.25 degrees, CC BY 4.0, a new run every 6 hours.

  build_forecast.py newest          prints "run=<YYYYMMDDHH>" of the newest complete run (for GITHUB_OUTPUT)
  build_forecast.py <run> <folder>  adds that run to <folder>:
      forecast.json                    like index.json; "t" is the start of the period of "stepMinutes"
      f/<run>_<hour>/{z}/{x}/{y}.png   tiles as those of the radar (a missing tile means no rain)

The run before stays in the folder, for phones that still hold its frame list.
"""
import concurrent.futures
import datetime as dt
import json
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


def rain_until(run, hour):
    """Metres of rain and melted snow from the start of the run, 721 x 1440, north to south from 180 W."""
    import eccodes
    entries = [json.loads(line) for line in get(name(run, hour) + ".index").decode().splitlines() if line]
    e = next(x for x in entries if x["param"] == "tp" and x["levtype"] == "sfc")
    g = eccodes.codes_new_from_message(get(name(run, hour) + ".grib2", (e["_offset"], e["_offset"] + e["_length"] - 1)))
    try:
        def key(k):
            return eccodes.codes_get(g, k)
        shape = key("Nj"), key("Ni")
        # anything else would put the rain in the wrong place
        assert shape == (721, 1440) and key("units") == "m", (shape, key("units"))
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


def build(run, out):
    from build_radar import tile_png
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
        total = dict(zip(hours, pool.map(lambda h: rain_until(run, h), hours)))
    pal, frames = colours(), []
    for a, b in zip(hours, hours[1:]):
        rate = np.maximum(total[b] - total[a], 0) * 1000 / STEP
        wet = float((rate > .1).mean())
        if not (np.isfinite(rate).all() and .02 < wet < .5):
            sys.exit(f"implausible rain in {a}-{b} h: {wet:.3f} of the points")
        frame, tiles = f"{stamp}_{a:03d}", cut(rate)
        for (z, x, y), tile in tiles.items():
            os.makedirs(f"{out}/f/{frame}/{z}/{x}", exist_ok=True)
            with open(f"{out}/f/{frame}/{z}/{x}/{y}.png", "wb") as fh:
                fh.write(tile_png(tile, pal))
        frames.append({"t": int((run + dt.timedelta(hours=a)).timestamp() * 1000), "id": frame})
        print(frame, len(tiles), "tiles", f"{wet:.2f}", file=sys.stderr)
    size = 256 * 2 ** ZMAX
    with open(f"{out}/forecast.json", "w") as fh:
        json.dump({
            "generated": int(time.time() * 1000), "run": stamp, "stepMinutes": STEP * 60,
            "tiles": "f/{id}/{z}/{x}/{y}.png", "minZoom": ZMIN, "maxZoom": ZMAX, "frames": frames,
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
