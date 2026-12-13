# ombrio-radar

Rain-radar frames for the Ombrio weather app, rebuilt every 10 minutes by GitHub Actions
and served from GitHub Pages:

- `index.json` – frame list (`t` = UTC time in ms, `id`), tile URL pattern, zoom range, a coarse coverage grid and `credit`
- `t/<YYYYMMDDTHHMM>/{z}/{x}/{y}.png` – transparent 256-px Web-Mercator tiles, zoom 2–6, the last 2 hours every 10 minutes
  (tiles without rain are left out: a missing tile means dry or no coverage)

## Data source and licence

Contains data from the **EUMETNET OPERA** radar composite (maximum reflectivity, DBZH),
licensed under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).
The data was **modified**: reprojected to Web-Mercator, resampled to about 3 km and coloured.
EUMETNET and the national weather services give no guarantee for the data; it must not be used for safety-critical decisions.
