"""Rainfall for the CeylonPulse Flood Monitor: measured gauge totals and a model forecast grid.

    python scripts/build_flood_rain.py          (hourly in feeds.yml, wrapped by health.py)

Writes data/flood-rain.json with two clearly separate parts:
  gauges    MEASURED. NBRO automatic rain gauges (National Building Research Organisation, ~250 stations):
            rainfall in the last 24 h and the time of each gauge's last data. Read from NBRO's public map
            (rainfall.nbro.gov.lk). If NBRO can't be reached, the RISE Sri Lanka copy of the same network.
  forecast  MODEL. ECMWF IFS hourly precipitation via Open-Meteo for the grid cells in
            ref/flood-rain-grid.json (built by the site's tools/flood/build_flood_network.py): model estimate
            for the past 24 h and forecast totals for the next 24 h and 48 h. Refreshed when older than 3 h
            (about 3,000 Open-Meteo calls a day, within the free limit).
Nothing here is a warning. The site never mixes the two parts or presents the forecast as measured.
"""
import datetime as dt, html, json, os, re, subprocess, sys, time, urllib.parse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, 'data', 'flood-rain.json')
GRID = os.path.join(ROOT, 'ref', 'flood-rain-grid.json')
NBRO = 'http://www.rainfall.nbro.gov.lk:8080/mapforweb/JS/map/map_show.js'
RISE = 'https://risesrilanka.org/api/rainfall'
OPEN_METEO = 'https://api.open-meteo.com/v1/forecast'
MODEL = 'ecmwf_ifs'
UA = 'Mozilla/5.0 (CeylonPulse data service; +https://tekdruid.com/CeylonPulse/)'
COLOMBO = dt.timezone(dt.timedelta(hours=5, minutes=30))
FORECAST_MAX_AGE_H = 3
SCHEMA = 1


def get(url, tries=3, timeout=60):
    for i in range(tries):
        r = subprocess.run(['curl', '-sSL', '--fail', '--compressed', '-m', str(timeout), '-A', UA, url], capture_output=True)
        if r.returncode == 0 and r.stdout:
            return r.stdout.decode('utf-8', errors='replace')
        print(f'  retry {i + 1} {url[:90]}: {r.stderr.decode(errors="replace").strip()[:120]}')
        time.sleep(5 * (i + 1))
    return None


now = lambda: dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
iso = lambda d: d.isoformat().replace('+00:00', 'Z')
num = lambda s: None if s in (None, '', '-') else float(s)

MARKER = re.compile(r'L\.marker\(\[\s*([\d.\-]+)\s*,\s*([\d.\-]+)\s*\][^)]*\)\.bindPopup\("(.*?)"\)', re.S)


def parse_nbro(js):
    """NBRO map script: one L.marker per gauge with a popup holding name, id, 24 h total and last data time."""
    out = []
    for lat, lon, pop in MARKER.findall(js):
        text = html.unescape(re.sub(r'<br\s*/?>', '\n', pop))
        text = re.sub(r'<[^>]+>', '', text)
        head = re.match(r'\s*(.+?)\s*\((\w+)\)', text)
        mm24 = re.search(r'24H\s*:\s*([\d.]+)', text)
        last = re.search(r'Last data\s*:\s*(\d\d-\d\d-\d{4} \d\d:\d\d:\d\d [AP]M)', text)
        if not head:
            continue
        label = head.group(1)
        name, _, district = label.partition(' - ')
        observed = None
        if last:
            observed = iso(dt.datetime.strptime(last.group(1), '%d-%m-%Y %I:%M:%S %p').replace(tzinfo=COLOMBO).astimezone(dt.timezone.utc))
        out.append({'id': head.group(2), 'name': name.strip(), 'district': district.strip() or None,
                    'lat': float(lat), 'lon': float(lon), 'mm24': num(mm24.group(1)) if mm24 else None, 'observedAt': observed})
    return out


def gauges():
    js = get(NBRO)
    rows = parse_nbro(js) if js else []
    if len(rows) >= 50:
        return {'via': 'nbro', 'source': 'National Building Research Organisation rainfall network', 'url': 'http://www.rainfall.nbro.gov.lk/',
                'fetched': iso(now()), 'stations': rows}
    print('  NBRO map unavailable or unreadable; trying the RISE copy of the same network')
    raw = get(RISE)
    try:
        d = json.loads(raw) if raw else {}
    except ValueError:
        d = {}
    rows = [{'id': s['id'], 'name': s.get('name'), 'district': s.get('district'), 'lat': s.get('lat'), 'lon': s.get('lon'),
             'mm24': s.get('rain_24h_mm'), 'observedAt': (s.get('observed_at_utc') or '').replace('+00:00', 'Z') or None}
            for s in d.get('stations', []) if s.get('lat') and s.get('id')]
    if len(rows) >= 50:
        return {'via': 'rise-mirror', 'source': 'NBRO rainfall network via RISE Sri Lanka', 'url': RISE, 'fetched': iso(now()), 'stations': rows}
    return None


def forecast(prev):
    """Model rainfall per grid cell. Kept from the previous run when that is under FORECAST_MAX_AGE_H old."""
    if prev and prev.get('fetched'):
        age = (now() - dt.datetime.fromisoformat(prev['fetched'].replace('Z', '+00:00'))).total_seconds() / 3600
        if age < FORECAST_MAX_AGE_H:
            print(f'  forecast kept ({age:.1f} h old)')
            return prev
    cells = json.load(open(GRID, encoding='utf-8'))['cells']
    t0 = now().replace(minute=0, second=0)
    past24, next24, next48 = [], [], []
    for i in range(0, len(cells), 100):
        chunk = cells[i:i + 100]
        q = urllib.parse.urlencode({'latitude': ','.join(str(c[0]) for c in chunk), 'longitude': ','.join(str(c[1]) for c in chunk),
                                    'hourly': 'precipitation', 'models': MODEL, 'past_days': 1, 'forecast_days': 3, 'timezone': 'GMT'})
        raw = get(f'{OPEN_METEO}?{q}')
        try:
            d = json.loads(raw) if raw else None
        except ValueError:
            d = None
        if not d:
            return None
        for loc in (d if isinstance(d, list) else [d]):
            h = loc['hourly']
            ts = [dt.datetime.fromisoformat(x).replace(tzinfo=dt.timezone.utc) for x in h['time']]
            pr = h['precipitation']
            def total(a, b):
                vals = [p for t, p in zip(ts, pr) if a <= t < b]
                return round(sum(v for v in vals if v is not None), 1) if vals and any(v is not None for v in vals) else None
            past24.append(total(t0 - dt.timedelta(hours=24), t0))
            next24.append(total(t0, t0 + dt.timedelta(hours=24)))
            next48.append(total(t0, t0 + dt.timedelta(hours=48)))
    return {'model': 'ECMWF IFS (open data) via Open-Meteo', 'modelId': MODEL, 'fetched': iso(now()), 'validFrom': iso(t0),
            'cells': len(cells), 'past24': past24, 'next24': next24, 'next48': next48,
            'note': 'past24 is a model estimate, not a measurement; next24/next48 are forecasts.'}


def main():
    prev = json.load(open(OUT, encoding='utf-8')) if os.path.exists(OUT) else {}
    g = gauges()
    f = forecast(prev.get('forecast'))
    if not g and not f:
        print('flood-rain: all sources failed; keeping previous file')
        sys.exit(0)
    payload = {'schema': SCHEMA, 'generated': iso(now()),
               'gauges': g or {**(prev.get('gauges') or {}), 'keptAfterError': iso(now())},
               'forecast': f or {**(prev.get('forecast') or {}), 'keptAfterError': iso(now())}}
    tmp = OUT + '.tmp'
    json.dump(payload, open(tmp, 'w', encoding='utf-8'), ensure_ascii=False, separators=(',', ':'))
    os.replace(tmp, OUT)
    print(f"flood-rain: gauges {g and g['via']} {len(g['stations']) if g else 0}; forecast {'new' if f and f is not prev.get('forecast') else 'kept' if f else 'failed'}")
    if not g or not f:
        print('flood-rain: a source failed; keeping previous data for it')


if __name__ == '__main__':
    main()
