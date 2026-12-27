# ombrio-radar

Rain-radar frames for the Ombrio weather app, rebuilt every 5 minutes by GitHub Actions
and served from GitHub Pages:

- `index.json` – frame list (`t` = UTC time in ms, `id`), tile URL pattern, zoom range, a coarse coverage grid, a `paused` grid in the same layout (areas whose radar service is down for now, with `since` = last picture per source; `rows` is empty when all work) and `credit`
- `t/<YYYYMMDDTHHMM>/{z}/{x}/{y}.png` – transparent 256-px Web-Mercator tiles, zoom 2–6, the last 2 hours every 10 minutes
  (tiles without rain are left out: a missing tile means dry or no coverage)
- `forecast.json` and `f/<run>_<hour>/{z}/{x}/{y}.png` – worldwide rain **forecast** (not radar), rebuilt every 6 hours by
  `tools/build_forecast.py`: the same format and colours at zoom 2–4, each frame the mean of the 3 hours (`stepMinutes`)
  that start at `t`. `layers` gives the tile patterns of the temperature (`t`: grey level = °C + 100) and the wind
  (`w`: red = eastward, green = northward speed, m/s + 128) at `t`: plain data, coloured by the app
- `alerts/<cc>.json` (`jp`, `ar`, `nz`, `th`) – the official weather warnings in force in Japan, Argentina, New Zealand and Thailand,
  rebuilt every 10 minutes by `tools/build_alerts.py`: `generated` (ms), `source`, `license` and `alerts`, each with
  `id`, `sender`, `event`, `headline`, `description`, `instruction`, `severity` (`minor`…`extreme`), `onset`/`expires`/`sent`
  (ms or null) and either `polygons` (flat `[lat, lon, …]` rings, simplified to about 1 km) or, for Japan, `areas`
  (JMA municipality codes of the warning XML). The app downloads its country's file and finds the place on the phone.
  `alerts/<cc>.state.json` only helps the next run download new messages alone.

## Data sources and licences

### Warnings

**Japan:** Source: **Japan Meteorological Agency (気象庁)** – disaster prevention information XML (気象特別警報・警報・注意報).
Edited by Ombrio: the warnings in force are gathered per municipality and re-encoded as JSON.

**Argentina:** **Servicio Meteorológico Nacional (SMN)** CAP alerts, licensed under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).
Modified: outlines simplified, only the warnings in force kept.

**Thailand:** **Thai Meteorological Department (TMD)** CAP alerts (public domain).

**New Zealand:** **MetService** (Meteorological Service of New Zealand Limited) public CAP alerts,
licensed under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). Outlines simplified; the warning text is passed on unmodified.

### Radar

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

### Forecast maps

**World:** Contains **ECMWF** open data: IFS forecast, total precipitation, 2 m temperature and 10 m wind, © European Centre for Medium-Range Weather
Forecasts (ECMWF), accessed via Google Cloud and Amazon Web Services, licensed under
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).
The data was **modified**: rain turned into 3-hour means, values rounded, reprojected to Web-Mercator, interpolated and coloured.
ECMWF accepts no liability for errors or omissions in the data, their availability, or any loss arising from their use.
