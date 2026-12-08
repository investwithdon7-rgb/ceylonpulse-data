"""River gauge observations for the CeylonPulse Flood Monitor, plus our own archive.

    python scripts/build_flood_obs.py          (hourly in feeds.yml, wrapped by health.py)

Writes
  data/flood-obs.json                  last 72 h of every Irrigation Department gauge reading and the
                                       latest RiverNet sensor readings (the site's fallback when the
                                       live sources can't be reached from a browser)
  archive/flood-obs/YYYY-MM-DD.json    every reading we have seen, by Sri Lanka date (append only)

Sources, in order of preference (nothing else is ever substituted for a measurement):
  1. Irrigation Department ArcGIS layer gauges_2_view (official; max 1000 rows per request, so paged)
  2. RISE Sri Lanka /api/gauges: a verbatim scrape of the same layer (same field names, no geometry,
     no browser CORS). Used only when (1) fails; readings are tagged so the page can say so.
  Units come from the official station register (hydrostations). Nagalagam Street is in feet.
  RIVERNET.LK sensors are separate instruments with their own datum: kept apart, never merged.
Station ids match the site: irr:<basin-slug>:<gauge-slug>, rn:<unitId>.
"""
import datetime as dt, json, os, re, subprocess, sys, time, urllib.parse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA, ARCH = os.path.join(ROOT, 'data'), os.path.join(ROOT, 'archive', 'flood-obs')
ARC = 'https://services3.arcgis.com/J7ZFXmR8rSmQ3FGf/arcgis/rest/services'
RISE = 'https://risesrilanka.org/api/gauges'
RIVERNET = 'https://api.rivernet.lk/api/overview/latest-status-paginated?deviceType=river_level&page='
UA = 'Mozilla/5.0 (CeylonPulse data service; +https://tekdruid.com/CeylonPulse/)'
WINDOW_H = 72
COLOMBO = dt.timezone(dt.timedelta(hours=5, minutes=30))
SCHEMA = 1


def get_json(url, tries=3, timeout=60):
    for i in range(tries):
        r = subprocess.run(['curl', '-sSL', '--fail', '--compressed', '-m', str(timeout), '-A', UA, url], capture_output=True)
        if r.returncode == 0 and r.stdout:
            try:
                return json.loads(r.stdout)
            except ValueError:
                err = 'not JSON'
        else:
            err = r.stderr.decode(errors='replace').strip()
        print(f'  retry {i + 1} {url[:80]}: {err[:120]}')
        time.sleep(5 * (i + 1))
    return None


slug = lambda s: re.sub(r'[^a-z0-9]+', '-', (s or '').strip().lower()).strip('-')
num = lambda v: None if v is None or v == '' else float(v)
iso = lambda ms: dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def official_rows():
    where = urllib.parse.quote(f"CreationDate > CURRENT_TIMESTAMP - INTERVAL '{WINDOW_H}' HOUR")
    rows = []
    for off in range(0, 10000, 1000):
        d = get_json(f'{ARC}/gauges_2_view/FeatureServer/0/query?where={where}&outFields=basin,gauge,water_level,'
                     f'rain_fall,CreationDate,alertpull,minorpull,majorpull&orderByFields=CreationDate+DESC'
                     f'&resultOffset={off}&resultRecordCount=1000&returnGeometry=true&outSR=4326&f=json')
        if not d or 'error' in d:
            return None
        for f in d.get('features', []):
            a, g = f['attributes'], f.get('geometry') or {}
            rows.append({**a, 'lat': g.get('y'), 'lon': g.get('x')})
        if not d.get('exceededTransferLimit'):
            return rows
    return rows


def rise_rows():
    d = get_json(RISE)
    if not d or not isinstance(d.get('records'), list):
        return None
    cutoff = time.time() * 1000 - WINDOW_H * 3600 * 1000
    rows = []
    for a in d['records']:
        try:
            t = dt.datetime.fromisoformat(a['CreationDate']).timestamp() * 1000
        except (KeyError, TypeError, ValueError):
            continue
        if t >= cutoff:
            rows.append({**a, 'CreationDate': int(t), 'lat': None, 'lon': None})
    return rows


# Units confirmed on 8 Dec 2026 by the station register, LankaTwin and waterlevels.lk (published unit).
# Applied whenever the register can't be read, so a feet gauge is never silently labelled metres.
KNOWN_UNITS = {'nagalagam-street': 'ft'}


def units():
    d = get_json(f'{ARC}/hydrostations/FeatureServer/0/query?where=1%3D1&outFields=station,Unit&f=json')
    feats = (d or {}).get('features') or []     # an ArcGIS error comes back as 200 + {"error": ...}
    if not feats:
        return dict(KNOWN_UNITS), 'known-units list (station register unreachable)'
    return ({**KNOWN_UNITS, **{slug(f['attributes']['station']): (f['attributes'].get('Unit') or 'm').strip() for f in feats}},
            'Irrigation Department station register')


def irrigation():
    via, rows = 'official', official_rows()
    if not rows:
        print('  official layer failed; trying the RISE mirror of the same layer')
        via, rows = 'rise-mirror', rise_rows()
    if not rows:
        return None, {'via': None, 'error': 'official layer and RISE mirror both unavailable'}
    unit_of, unit_src = units()
    out = {}
    for a in rows:
        if not a.get('gauge') or not a.get('CreationDate'):
            continue
        sid = f"irr:{slug(a.get('basin'))}:{slug(a['gauge'])}"
        st = out.setdefault(sid, {'name': a['gauge'].strip(), 'basin': (a.get('basin') or '').strip(),
                                  'unit': unit_of.get(slug(a['gauge']), 'm'), 'r': {}})
        # thresholds and position from the newest row (rows arrive newest first)
        for k, src in (('alert', 'alertpull'), ('minor', 'minorpull'), ('major', 'majorpull'), ('lat', 'lat'), ('lon', 'lon')):
            st.setdefault(k, a.get(src))
        st['r'][int(a['CreationDate'])] = [int(a['CreationDate']), num(a.get('water_level')), num(a.get('rain_fall'))]
    for st in out.values():
        st['r'] = sorted(st['r'].values())
    newest = max(r[0] for st in out.values() for r in st['r'])
    meta = {'via': via, 'rows': len(rows), 'stations': len(out), 'newestObservation': iso(newest), 'units': unit_src}
    return out, meta


def rivernet():
    devs, page, last = [], 1, 1
    while page <= min(last, 10):
        d = get_json(RIVERNET + str(page))
        if not d or 'results' not in d:
            return None, {'error': 'RiverNet unavailable'}
        last = d['results']['pagination']['last_page']
        devs += d['results']['data']
        page += 1
    out = {}
    for x in devs:
        l = x.get('latest') or {}
        local = l.get('datetime')
        t = int(dt.datetime.fromisoformat(local.replace(' ', 'T')).replace(tzinfo=COLOMBO).timestamp() * 1000) if local else None
        th = {a['alertLabel']: num(a['alertValue']) for a in x.get('alerts') or [] if a.get('alertFor') == 'river_level'}
        out[f"rn:{x['unitId']}"] = {'name': x.get('location'), 'region': x.get('region'), 't': t,
                                    'level': num(l.get('latestLevel')), 'prev30': num(l.get('before30mLevel')),
                                    'unit': l.get('latestLevelUnit') or 'm', **th}
    ts = [v['t'] for v in out.values() if v['t']]
    return out, {'via': 'official', 'sensors': len(out), 'newestObservation': iso(max(ts)) if ts else None}


def archive(irr, rn):
    """Append readings to one file per Sri Lanka date; never rewrite past readings."""
    os.makedirs(ARCH, exist_ok=True)
    by_day = {}
    for sid, st in (irr or {}).items():
        for t, level, rain in st['r']:
            day = dt.datetime.fromtimestamp(t / 1000, COLOMBO).date().isoformat()
            by_day.setdefault(day, {'irrigation': {}, 'rivernet': {}})['irrigation'].setdefault(sid, {})[t] = [t, level, rain]
    for sid, s in (rn or {}).items():
        if s['t'] and s['level'] is not None:
            day = dt.datetime.fromtimestamp(s['t'] / 1000, COLOMBO).date().isoformat()
            by_day.setdefault(day, {'irrigation': {}, 'rivernet': {}})['rivernet'].setdefault(sid, {})[s['t']] = [s['t'], s['level']]
    added = 0
    for day, new in by_day.items():
        path = os.path.join(ARCH, f'{day}.json')
        old = json.load(open(path, encoding='utf-8')) if os.path.exists(path) else {'schema': SCHEMA, 'day': day, 'irrigation': {}, 'rivernet': {}}
        for kind in ('irrigation', 'rivernet'):
            for sid, recs in new[kind].items():
                have = {r[0]: r for r in old[kind].get(sid, [])}
                before = len(have)
                for t, r in recs.items():
                    have.setdefault(t, r)        # first value seen for a timestamp is kept
                added += len(have) - before
                old[kind][sid] = sorted(have.values())
        tmp = path + '.tmp'
        json.dump(old, open(tmp, 'w', encoding='utf-8'), ensure_ascii=False, separators=(',', ':'))
        os.replace(tmp, path)
    return added


def main():
    irr, irr_meta = irrigation()
    rn, rn_meta = rivernet()
    if not irr and not rn:
        print('flood-obs: all sources failed; keeping previous file')
        sys.exit(0)
    path = os.path.join(DATA, 'flood-obs.json')
    prev = json.load(open(path, encoding='utf-8')) if os.path.exists(path) else {}
    payload = {
        'schema': SCHEMA, 'generated': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z'),
        'windowHours': WINDOW_H,
        'sources': {'irrigation': irr_meta, 'rivernet': rn_meta},
        # a failed source keeps its previous block, clearly dated, rather than vanishing
        'irrigation': irr if irr else prev.get('irrigation', {}),
        'rivernet': rn if rn else prev.get('rivernet', {}),
    }
    if not irr:
        payload['sources']['irrigation']['keptFrom'] = (prev.get('sources') or {}).get('irrigation', {}).get('newestObservation')
    if not rn:
        payload['sources']['rivernet']['keptFrom'] = (prev.get('sources') or {}).get('rivernet', {}).get('newestObservation')
    tmp = path + '.tmp'
    json.dump(payload, open(tmp, 'w', encoding='utf-8'), ensure_ascii=False, separators=(',', ':'))
    os.replace(tmp, path)
    added = archive(irr, rn)
    print(f"flood-obs: irrigation {irr_meta}; rivernet {rn_meta}; archive +{added} readings")
    if not irr or not rn:
        print('flood-obs: a source failed; keeping previous data for it')


if __name__ == '__main__':
    main()
