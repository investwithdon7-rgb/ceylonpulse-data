"""GloFAS river-flow outlook for the Flood Monitor -> data/flood-outlook.json

GloFAS v4 (Copernicus Emergency Management Service) daily river discharge, served by Open-Meteo's flood API, for the
model river cells matched to CeylonPulse gauges (ref/glofas-cells.json, a copy of the site's data/flood/glofas-cells.json,
built by tools/flood/build_glofas_cells.py). One request for all cells; refreshed when the file is older than 3 hours
(GloFAS itself updates once a day). The page reads this file instead of every visitor calling Open-Meteo.
A model forecast: never a measurement and never a warning.
"""
import datetime as dt, json, os, subprocess, sys, time, urllib.parse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REF = os.path.join(ROOT, 'ref', 'glofas-cells.json')
OUT = os.path.join(ROOT, 'data', 'flood-outlook.json')
API = 'https://flood-api.open-meteo.com/v1/flood'
VARS = 'river_discharge,river_discharge_median,river_discharge_p25,river_discharge_p75,river_discharge_min,river_discharge_max'
MAX_AGE_H = 3


def now():
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def main():
    if os.path.exists(OUT):
        prev = json.load(open(OUT, encoding='utf-8'))
        age = (now() - dt.datetime.fromisoformat(prev['generated'].replace('Z', '+00:00'))).total_seconds() / 3600
        if age < MAX_AGE_H:
            print(f'flood-outlook: kept ({age:.1f} h old)')
            return 0
    cells = json.load(open(REF, encoding='utf-8'))['stations']
    ids = list(cells)
    q = urllib.parse.urlencode({'latitude': ','.join(str(cells[i]['lat']) for i in ids),
                                'longitude': ','.join(str(cells[i]['lon']) for i in ids),
                                'daily': VARS, 'past_days': 14, 'forecast_days': 30})
    body = None
    for attempt in range(3):
        r = subprocess.run(['curl', '-s', '--fail', '-m', '90', f'{API}?{q}'], capture_output=True)
        if r.returncode == 0 and r.stdout:
            body = json.loads(r.stdout)
            break
        time.sleep(10 * (attempt + 1))
    if body is None:
        print('flood-outlook: Open-Meteo flood API unavailable; kept previous file')
        return 0
    body = body if isinstance(body, list) else [body]
    if len(body) != len(ids):
        print(f'flood-outlook: expected {len(ids)} cells, got {len(body)}; kept previous file')
        return 0
    out = {'generated': now().isoformat().replace('+00:00', 'Z'),
           'source': 'GloFAS v4 river discharge (Copernicus Emergency Management Service) via Open-Meteo flood API',
           'note': 'Model forecast of river flow (m3/s) at the model cell matched to each gauge. Not a measurement, not a warning.',
           'cells': {i: b['daily'] for i, b in zip(ids, body)}}
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    json.dump(out, open(OUT, 'w', encoding='utf-8'), separators=(',', ':'))
    print(f'flood-outlook: {len(ids)} cells, {len(body[0]["daily"]["time"])} days')
    return 0


if __name__ == '__main__':
    sys.exit(main())
