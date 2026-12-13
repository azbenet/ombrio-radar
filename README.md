# ombrio-radar

Rain-radar frames for the Ombrio weather app, rebuilt every 10 minutes by GitHub Actions
and served from GitHub Pages:

- `index.json` – frame list (`t` = UTC time in ms, `url`), image `bounds` (west, south, east, north) and `credit`
- `f/<YYYYMMDDTHHMM>.png` – one transparent Web-Mercator PNG per frame (the last 2 hours, every 10 minutes)

## Data source and licence

Contains data from the **EUMETNET OPERA** radar composite (maximum reflectivity, DBZH),
licensed under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).
The data was **modified**: reprojected to Web-Mercator, resampled to about 3 km and coloured.
EUMETNET and the national weather services give no guarantee for the data; it must not be used for safety-critical decisions.
