# ombrio-radar

Rain-radar frames for the Ombrio weather app, rebuilt every 5 minutes by GitHub Actions
and served from GitHub Pages:

- `index.json` – frame list (`t` = UTC time in ms, `id`), tile URL pattern, zoom range, a coarse coverage grid, a `paused` grid in the same layout (areas whose radar service is down for now, with `since` = last picture per source; `rows` is empty when all work) and `credit`
- `t/<YYYYMMDDTHHMM>/{z}/{x}/{y}.png` – transparent 256-px Web-Mercator tiles, zoom 2–6, the last 2 hours every 10 minutes
  (tiles without rain are left out: a missing tile means dry or no coverage)

## Data sources and licences

**United States, southern Canada, Alaska, Hawaii, Caribbean:** NOAA/NSSL **Multi-Radar Multi-Sensor (MRMS)**
merged reflectivity composite, from the NOAA Open Data Dissemination program (public domain).
The CONUS composite includes Canadian radars near the border.

**Canada:** Data Source: **Environment and Climate Change Canada** – national radar composite (precipitation rate,
from the MSC GeoMet service), under the Environment and Climate Change Canada Data Servers End-use Licence.
The rain-rate colours are turned back into reflectivity for our own colour scale.

**Europe:** Contains data from the **EUMETNET OPERA** radar composite (maximum reflectivity, DBZH),
licensed under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).
The data was **modified**: reprojected to Web-Mercator, resampled to about 3 km and coloured.
EUMETNET and the national weather services give no guarantee for the data; it must not be used for safety-critical decisions.
