# -*- coding: utf-8 -*-
"""ALFRED(FRED 시점별 자료)에서 수정 전 값을 받는다 (1회성 검증용).

CPIAUCSL: 값이 바뀐 시점별 전체 기록(output_type=1).
NFCI: 주간 발표일마다 그날 알려진 최신 값과 52주 전 값(그날 기준).
키는 FRED_KEY 환경변수로만 받고, 주소·응답 원문·오류에 남기지 않는다.
"""
import csv, json, os, time, urllib.request
from datetime import date, timedelta
from pathlib import Path
FKEY = os.environ.get('FRED_KEY', '').strip()
OUT = Path('ecos_out'); OUT.mkdir(exist_ok=True)
UA = {'User-Agent': 'Mozilla/5.0 (market-risk history check)'}
fails = []
def safe(m):
    s = str(m)
    return s.replace(FKEY, '***') if FKEY else s
def get(path, **q):
    q.update(api_key=FKEY, file_type='json')
    url = 'https://api.stlouisfed.org/fred/' + path + '?' + '&'.join('%s=%s' % kv for kv in q.items())
    for i in range(5):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read())
        except Exception as e:
            err = e; time.sleep(2 + 3 * i)
    raise RuntimeError(safe(err))
def cpi():
    rows = []; off = 0
    while True:
        j = get('series/observations', series_id='CPIAUCSL', realtime_start='1776-07-04',
                realtime_end='9999-12-31', output_type=1, limit=100000, offset=off)
        obs = j.get('observations', [])
        rows += [(o['date'], o['value'], o['realtime_start'], o['realtime_end']) for o in obs]
        if len(obs) < 100000: break
        off += 100000
    with open(OUT / 'alfred_CPIAUCSL.csv', 'w', newline='') as f:
        w = csv.writer(f); w.writerow(['date', 'value', 'realtime_start', 'realtime_end']); w.writerows(rows)
    print('CPI 시점별 행', len(rows))
def nfci():
    vd = []; off = 0
    while True:
        j = get('series/vintagedates', series_id='NFCI', limit=10000, offset=off)
        v = j.get('vintage_dates', []); vd += v
        if len(v) < 10000: break
        off += 10000
    out = []
    for i, v in enumerate(vd):
        d = date.fromisoformat(v)
        try:
            j = get('series/observations', series_id='NFCI', realtime_start=v, realtime_end=v,
                    observation_start=(d - timedelta(days=420)).isoformat())
        except Exception as e:
            fails.append('NFCI %s: %s' % (v, safe(e)[:100])); continue
        obs = [(o['date'], o['value']) for o in j.get('observations', []) if o['value'] not in ('.', '')]
        if not obs: continue
        ld, lv = obs[-1]; ldd = date.fromisoformat(ld)
        tgt = ldd - timedelta(days=364)
        back = min(obs, key=lambda x: abs((date.fromisoformat(x[0]) - tgt).days))
        if abs((date.fromisoformat(back[0]) - tgt).days) > 21: back = (None, None)
        out.append((v, ld, lv, back[0], back[1]))
        time.sleep(0.55)
    with open(OUT / 'alfred_NFCI_rt.csv', 'w', newline='') as f:
        w = csv.writer(f); w.writerow(['vintage', 'latest_date', 'latest', 'back_date', 'back']); w.writerows(out)
    print('NFCI 발표일', len(vd), '저장', len(out))
if not FKEY:
    fails.append('FRED_KEY 없음')
else:
    for fn in (cpi, nfci):
        try: fn()
        except Exception as e: fails.append('%s: %s' % (fn.__name__, safe(e)[:160]))
(OUT / 'fails_alfred.txt').write_text('\n'.join(fails) + '\n', encoding='utf-8')
print('실패 %d건' % len(fails))
