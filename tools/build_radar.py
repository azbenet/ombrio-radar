"""
Builds the rain-radar frames for Ombrio from the EUMETNET OPERA maximum-reflectivity composite
(CC BY 4.0, open S3 bucket, a new composite every 5 minutes).

Output (in ./site):
  index.json          frame list, image bounds and credit
  f/<UTC time>.png    one transparent PNG per frame, Web-Mercator, coloured by dBZ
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
RES = 3000.0           # metres per pixel in Web-Mercator (about 2 km on the ground in mid-Europe)
MIN_DBZ = 8.0          # below this it is drizzle-level noise: left transparent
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


def main():
    now = dt.datetime.now(dt.timezone.utc)
    keys = list_keys(now - dt.timedelta(days=1)) + list_keys(now)
    by_time = {frame_time(k): k for k in keys}
    if not by_time:
        sys.exit("no composites found")
    latest = max(by_time)
    wanted = [t for t in sorted(by_time) if t > latest - dt.timedelta(minutes=HISTORY_MIN + 1)
              and (latest - t).total_seconds() / 60 % STEP_MIN == 0]

    os.makedirs(f"{OUT}/f", exist_ok=True)
    pal = palette()
    frames, bounds = [], None
    for t in wanted:
        raw = urllib.request.urlopen(f"{BUCKET}/{by_time[t]}", timeout=120).read()
        with rasterio.MemoryFile(raw) as mem, mem.open() as src:
            dbz = src.read(1)
            dbz = np.where((dbz < -1e5) | np.isnan(dbz), -100.0, dbz).astype(np.float32)
            if bounds is None:
                west, south, east, north = transform_bounds(src.crs, "EPSG:3857", *src.bounds)
                width, height = int((east - west) / RES), int((north - south) / RES)
                dst_tr = from_origin(west, north, RES, RES)
                bounds = transform_bounds("EPSG:3857", "EPSG:4326", west, north - height * RES, west + width * RES, north)
            out = np.full((height, width), -100.0, np.float32)
            reproject(dbz, out, src_transform=src.transform, src_crs=src.crs, src_nodata=None,
                      dst_transform=dst_tr, dst_crs="EPSG:3857", dst_nodata=-100.0, resampling=Resampling.max)
        idx = np.where(out < MIN_DBZ, 0, 1 + np.clip((out - MIN_DBZ) / (70 - MIN_DBZ) * 254, 0, 254)).astype(np.uint8)
        img = Image.fromarray(idx, "P")
        img.putpalette(pal[:, :3].flatten().tolist())
        img.info["transparency"] = bytes(pal[:, 3].tolist())
        name = f"f/{t:%Y%m%dT%H%M}.png"
        img.save(f"{OUT}/{name}", optimize=True, transparency=bytes(pal[:, 3].tolist()))
        frames.append({"t": int(t.timestamp() * 1000), "url": name})
        print(name, os.path.getsize(f"{OUT}/{name}") // 1024, "KB", file=sys.stderr)

    w, s, e, n = bounds
    index = {
        "generated": int(now.timestamp() * 1000),
        "stepMinutes": STEP_MIN,
        "bounds": {"west": w, "south": s, "east": e, "north": n},
        "frames": frames,
        "credit": "EUMETNET OPERA radar composite (CC BY 4.0), modified",
    }
    with open(f"{OUT}/index.json", "w") as f:
        json.dump(index, f, separators=(",", ":"))
    print(json.dumps({k: v for k, v in index.items() if k != "frames"}), len(frames), "frames", file=sys.stderr)


if __name__ == "__main__":
    main()
