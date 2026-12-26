# -*- coding: utf-8 -*-
"""ECOS 원값 이력과 EWY·코스피 일별 가격을 CSV로 받는다 (1회성 검증용).

키는 환경변수 ECOS_KEY로만 받는다. 키가 들어간 주소와 응답 원문은
출력하지 않는다. 오류 메시지에서도 키를 지운다.
"""
import csv, json, os, sys, time, urllib.request
from pathlib import Path

KEY = os.environ.get('ECOS_KEY', '').strip()
FKEY = os.environ.get('FRED_KEY', '').strip()
OUT = Path('ecos_out'); OUT.mkdir(exist_ok=True)
UA = {'User-Agent': 'Mozilla/5.0 (market-risk history check)'}

def safe(msg):
    s = str(msg)
    for k in (KEY, FKEY):
        if k: s = s.replace(k, '***')
    return s

def fred(sid):
    # 최신 확정본. 기업이익(CP)은 나중에 고쳐지므로 그 시점 값과 다를 수 있다.
    url = ('https://api.stlouisfed.org/fred/series/observations?series_id=%s&api_key=%s'
           '&file_type=json&observation_start=1940-01-01' % (sid, FKEY))
    j = json.loads(get(url))
    return [(o['date'], o['value'], o.get('realtime_start')) for o in j.get('observations', [])]

def get(url, timeout=60):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()

def ecos(code, cyc, s0, s1, item, chunk=None):
    rows = []
    spans = [(s0, s1)] if not chunk else chunk
    for a, b in spans:
        url = ('https://ecos.bok.or.kr/api/StatisticSearch/%s/json/kr/1/100000/%s/%s/%s/%s/%s'
               % (KEY, code, cyc, a, b, item))
        j = json.loads(get(url))
        blk = j.get('StatisticSearch')
        if blk is None:
            res = j.get('RESULT', {})
            raise RuntimeError('ECOS %s 응답 없음: %s %s' % (code, res.get('CODE'), res.get('MESSAGE')))
        part = blk.get('row', [])
        total = int(blk.get('list_total_count') or len(part))
        if total > len(part):
            raise RuntimeError('ECOS %s 행 잘림 %d/%d' % (code, len(part), total))
        rows += part
        time.sleep(0.5)
    out = [(r.get('TIME'), r.get('DATA_VALUE'), r.get('ITEM_NAME1'), r.get('UNIT_NAME'))
           for r in rows]
    return out

def write(name, header, rows):
    with open(OUT / name, 'w', newline='', encoding='utf-8') as f:
        w = csv.writer(f); w.writerow(header); w.writerows(rows)
    print('%s: %d행, %s ~ %s' % (name, len(rows), rows[0][0] if rows else '-', rows[-1][0] if rows else '-'))

def yahoo(sym):
    url = ('https://query1.finance.yahoo.com/v8/finance/chart/%s?period1=0&period2=9999999999'
           '&interval=1d&events=split' % urllib.request.quote(sym))
    j = json.loads(get(url))
    res = j['chart']['result'][0]
    ts = res['timestamp']; cl = res['indicators']['quote'][0]['close']
    adj = (res['indicators'].get('adjclose') or [{}])[0].get('adjclose') or [None] * len(ts)
    out = []
    for t, c, a in zip(ts, cl, adj):
        if c is None: continue
        d = time.strftime('%Y-%m-%d', time.gmtime(t + res.get('meta', {}).get('gmtoffset', 0)))
        out.append((d, c, a))
    return out

def stooq(sym):
    txt = get('https://stooq.com/q/d/l/?s=%s&i=d' % sym).decode('utf-8', 'replace')
    rows = list(csv.reader(txt.splitlines()))
    if not rows or rows[0][:1] != ['Date']:
        raise RuntimeError('stooq %s 형식 다름' % sym)
    return [(r[0], float(r[4]), None) for r in rows[1:] if len(r) > 4 and r[4]]

fails = []
if not KEY:
    fails.append('ECOS_KEY 없음')
else:
    for name, args in [
        ('ecos_ca_301Y013.csv', ('301Y013', 'M', '198001', '203012', '000000')),
        ('ecos_house_901Y062_P63A.csv', ('901Y062', 'M', '198601', '203512', 'P63A')),
    ]:
        try:
            write(name, ['time', 'value', 'item', 'unit'], ecos(*args))
        except Exception as e:
            fails.append('%s: %s' % (name, safe(e)))
    for name, args in [
        ('ecos_krstock_902Y002_KOR.csv', ('902Y002', 'M', '197001', '203012', 'KOR')),
        ('ecos_krcpi_901Y009_0.csv', ('901Y009', 'M', '196501', '203012', '0')),
        ('ecos_corp_721Y001_7020000.csv', ('721Y001', 'M', '198001', '203012', '7020000')),
        ('ecos_ktb3_721Y001_5020000.csv', ('721Y001', 'M', '198001', '203012', '5020000')),
        ('ecos_export_403Y001_AA.csv', ('403Y001', 'M', '197001', '203012', '*AA')),
    ]:
        try:
            write(name, ['time', 'value', 'item', 'unit'], ecos(*args))
        except Exception as e:
            fails.append('%s: %s' % (name, safe(e)))
    try:
        spans = [('%d0101' % y, '%d1231' % (y + 9)) for y in range(1981, 2031, 10)]
        write('ecos_usdkrw_731Y001_daily.csv', ['time', 'value', 'item', 'unit'],
              ecos('731Y001', 'D', None, None, '0000001', chunk=spans))
    except Exception as e:
        fails.append('usdkrw: %s' % safe(e))

if FKEY:
    for sid in ('CP', 'CPIAUCSL'):
        try:
            write('fred_%s.csv' % sid, ['date', 'value', 'realtime_start'], fred(sid))
        except Exception as e:
            fails.append('fred %s: %s' % (sid, safe(e)[:160]))
else:
    fails.append('FRED_KEY 없음')

for name, ysym, ssym in [('px_EWY.csv', 'EWY', 'ewy.us'), ('px_KS11.csv', '^KS11', '^kospi'),
                         ('px_IXIC.csv', '^IXIC', '^ndq'), ('px_GC.csv', 'GC=F', 'gc.f'), ('px_HG.csv', 'HG=F', 'hg.f'),
                         ('px_N225.csv', '^N225', '^nkx'), ('px_GDAXI.csv', '^GDAXI', '^dax'),
                         ('px_FTSE.csv', '^FTSE', '^ukx'), ('px_HSI.csv', '^HSI', '^hsi'),
                         ('px_EEM.csv', 'EEM', 'eem.us'), ('px_STOXX50E.csv', '^STOXX50E', '^stx'),
                         ('px_SI.csv', 'SI=F', 'si.f'), ('px_CL.csv', 'CL=F', 'cl.f')]:
    got = None
    for src, fn, s in [('yahoo', yahoo, ysym), ('stooq', stooq, ssym)]:
        try:
            got = fn(s); print('%s: %s에서 받음' % (name, src)); break
        except Exception as e:
            fails.append('%s(%s): %s' % (name, src, safe(e)[:120]))
    if got:
        write(name, ['date', 'close', 'adjclose'], got)

(OUT / 'fails.txt').write_text('\n'.join(fails) + '\n', encoding='utf-8')
print('실패 %d건' % len(fails))
for f in fails: print(' -', f)
