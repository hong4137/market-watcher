#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
NDX 감시 파이프라인 v0.2 — 칸별 종합 상황판
설계 철학(사용자 지시): 완전한 예측기가 아니라, 각 칸(원인 카테고리)의 관련 계기를
펼쳐놓고 사람이 종합 판단하는 상황판. 예측식이 있는 칸은 판정을, 없는 칸은 계기와
공백 사실을 그대로 명시한다. 문턱·산식은 연구 폴더 확정 자산 그대로(수정 금지).
"""
import csv, json, os, io, sys, time, urllib.request
from datetime import datetime, date, timedelta

D = 'docs/data'
FRED = os.environ.get('FRED_API_KEY', '')
NTFY = os.environ.get('NTFY_TOPIC', '')
UA = {'User-Agent': 'Mozilla/5.0 (watch-bot; research pipeline)'}

def get(url, timeout=40):
    req = urllib.request.Request(url, headers=UA)
    return urllib.request.urlopen(req, timeout=timeout).read().decode('utf-8', 'ignore')

def load_csv(path):
    if not os.path.exists(path): return []
    with open(path, encoding='utf-8-sig') as f:
        return list(csv.DictReader(f))

_load_csv_raw = load_csv
ASOF = None  # 정정 12호(2026-10-24): 처리일(today) 이후 관측치 절단 — 백필 시 미래값 유입 차단
def load_csv(path):
    rows = _load_csv_raw(path)
    pp = path.replace(os.sep, '/')
    if ASOF and ('/ext' in pp or pp.endswith('treasury.csv')) and not any(k in pp for k in ('earnings', 'fomc')):  # 캘린더(미래 일정 파일)는 절단 제외
        rows = [r for r in rows if (r.get('Date') or r.get('date') or r.get('report_date') or '') <= ASOF]
    return rows

def save_csv(path, rows, cols):
    allcols = list(cols)
    for r in rows:
        for k in r:
            if k and k not in allcols: allcols.append(k)
    with open(path, 'w', newline='', encoding='utf-8-sig') as f:
        w = csv.DictWriter(f, fieldnames=allcols, extrasaction='ignore', restval='')
        w.writeheader(); w.writerows(rows)

def upsert(path, datecol, valcol, pairs, overwrite=False):
    rows = load_csv(path)
    bymap = {r[datecol]: r for r in rows}
    for d_, v_ in pairs:
        if d_ in bymap:
            if overwrite: bymap[d_][valcol] = v_
        else:
            rows.append({datecol: d_, valcol: v_}); bymap[d_] = rows[-1]
    rows.sort(key=lambda r: r[datecol])
    save_csv(path, rows, [datecol, valcol])
    return rows

log = []
def note(m): log.append(m); print(m)

# 실행 시각 기준 미국 동부 날짜(UTC-4 고정: 겨울철엔 04~05시 UTC에만 하루 앞서며 그 시각엔 전일 봉이 이미 확정).
ET_TODAY = (datetime.utcnow() - timedelta(hours=4)).strftime('%Y-%m-%d')
# 미국 증시 휴장일(NYSE) — 만기 표기·신선도 경보용. 연 1회 수동 갱신.
US_HOLIDAYS = {'2026-01-01', '2026-01-19', '2026-02-16', '2026-04-03', '2026-05-25', '2026-06-19', '2026-07-03',
               '2026-09-07', '2026-11-26', '2026-12-25',
               '2027-01-01', '2027-01-18', '2027-02-15', '2027-03-26', '2027-05-31', '2027-06-18', '2027-07-05',
               '2027-09-06', '2027-11-25', '2027-12-24'}
def is_trading_day(t): return t.weekday() < 5 and t.isoformat() not in US_HOLIDAYS
# ==== 원천 이중화 (2026-12-25 사용자 승인) — 본원천이 비면 제2 원천으로 채우고, 둘 다 있으면 서로 맞춰 본다 ====
SRC_FILLED = []     # 제2 원천으로 임시 보충한 값 {'sym','date','val','src'}
SRC_MISMATCH = []   # 본원천과 제2 원천이 허용치를 넘게 어긋난 값
CNBC_SYM = {'SMH': 'SMH', '^MOVE': '.MOVE', 'DX-Y.NYB': '.DXY', 'CL=F': '@CL.1'}
def _recent_days(n):
    _e = date.fromisoformat(ET_TODAY)
    return [x.isoformat() for x in (_e - timedelta(days=k_) for k_ in range(n, 0, -1)) if is_trading_day(x)]
def fred_csv(sid, days=40):
    """FRED 그래프 CSV(키 불필요, 공식). {날짜: 값} — 결측('.')은 건너뛴다."""
    _s0 = (date.fromisoformat(ET_TODAY) - timedelta(days=days)).isoformat(); out = {}
    for ln in get(f'https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}&cosd={_s0}').splitlines()[1:]:
        p_ = ln.split(',')
        try: out[p_[0][:10]] = float(p_[1])
        except Exception: pass
    return out
def cnbc_daily(csym, days=40):
    """CNBC 시계열 일봉(키 불필요, 비공식 — 야후와 독립된 제2 원천). 거래일·실행일 이전 봉만. 석 달 대조 일치(2026-12-25 점검)."""
    _e = date.fromisoformat(ET_TODAY); _a = (_e - timedelta(days=days)).strftime('%Y%m%d') + '000000'; _b = _e.strftime('%Y%m%d') + '000000'
    j = json.loads(get(f'https://ts-api.cnbc.com/harmony/app/bars/{urllib.request.quote(csym)}/1D/{_a}/{_b}/unadjusted/EST5EDT.json'))
    out = {}
    for x in j['barData']['priceBars']:
        t = x['tradeTime']; d0 = f'{t[:4]}-{t[4:6]}-{t[6:8]}'
        if d0 < ET_TODAY and is_trading_day(date.fromisoformat(d0)) and x.get('close'): out[d0] = round(float(x['close']), 3)
    return out
def xcheck(name, prim, sec, tol, pn, sn, absolute=False):
    """최근 10거래일 중 두 원천에 모두 있는 날을 비교. tol: 상대 오차(기본) 또는 절대 차이(absolute)."""
    for d0 in _recent_days(14)[-10:]:
        if d0 in prim and d0 in sec:
            a, b = float(prim[d0]), float(sec[d0])
            if (abs(a - b) if absolute else (abs(b / a - 1) if a else 0)) > tol:
                SRC_MISMATCH.append({'name': name, 'date': d0, 'primary': a, 'secondary': b, 'p_src': pn, 's_src': sn})
def add_trading_days(iso, n):
    t = date.fromisoformat(iso)
    while n > 0:
        t += timedelta(days=1)
        if is_trading_day(t): n -= 1
    return t.isoformat()

# ============ 1. 수집 (원천별 독립 격리) ============
# NDX — FRED 공식(겹치는 날짜 정정 덮어쓰기)
try:
    j = json.loads(get(f'https://api.stlouisfed.org/fred/series/observations?series_id=NASDAQ100&api_key={FRED}&file_type=json&observation_start=2026-05-01'))
    pairs = [(o['date'], round(float(o['value']), 2)) for o in j['observations'] if o['value'] != '.']
    ndx_rows = upsert(f'{D}/ndx_daily.csv', 'Date', 'Close', pairs, overwrite=True)
    note(f"NDX(FRED) ok ~{pairs[-1][0]}")
except Exception as e:
    ndx_rows = load_csv(f'{D}/ndx_daily.csv'); note(f"NDX 실패: {e}")

# NDX 보조 원천(야후 ^NDX) — 정정 13호(2026-11-03): FRED가 아직 게시하지 않은 '확정 마감일'만 잠정 보충.
# 실행 시각(ET) 당일은 장중 부분값이므로 제외. FRED 도착 시 위 upsert(overwrite=True)가 공식값으로 덮어씀.
NDX_PROV = []
NDX_LOW = {}  # 장중 저점(야후 일봉 저가) — 종가 기준 사건 정의가 못 잡는 '장중 급락 뒤 회복'을 기록만 한다(2026-12-05)
try:
    _fl = max(r['Date'] for r in ndx_rows)
    _et_today = ET_TODAY
    _yj = json.loads(get('https://query1.finance.yahoo.com/v8/finance/chart/%5ENDX?range=1mo&interval=1d'))
    _yr = _yj['chart']['result'][0]
    _yp = [(datetime.utcfromtimestamp(t).strftime('%Y-%m-%d'), round(c, 2))
           for t, c in zip(_yr['timestamp'], _yr['indicators']['quote'][0]['close']) if c]
    try:
        NDX_LOW = {datetime.utcfromtimestamp(t).strftime('%Y-%m-%d'): lo_ for t, lo_ in zip(_yr['timestamp'], _yr['indicators']['quote'][0]['low']) if lo_}
    except Exception:
        NDX_LOW = {}
    _new = [(d0, c) for d0, c in _yp if _fl < d0 < _et_today]
    if _new:
        ndx_rows = upsert(f'{D}/ndx_daily.csv', 'Date', 'Close', _new); NDX_PROV = [d0 for d0, _ in _new]
        note(f"NDX(야후 잠정) +{len(_new)} ~{_new[-1][0]} — FRED 미게시분, FRED 도착 시 공식값으로 정정")
except Exception as e:
    note(f"NDX 보조 원천 실패: {e}")

# VIX — Cboe 공식
try:
    txt = get('https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv')
    pairs = []
    for r in csv.DictReader(io.StringIO(txt)):
        d0 = r.get('DATE') or list(r.values())[0]
        try:
            m, dd, y = d0.split('/'); pairs.append((f'{y}-{int(m):02d}-{int(dd):02d}', float(r.get('CLOSE') or list(r.values())[-1])))
        except Exception: pass
    # 오류 수정(2026-12-25, 빗나감 장부 M-015): 첫 값을 굳히지 않고 최근 60일을 덮어쓴다 — Cboe가 사후에 고친 값(11/27~12/2 4일)을 따라가지 못했음.
    # 실행 당일(ET) 행은 장중 값일 수 있어 저장하지 않는다(정정 14호와 같은 원칙).
    vix_rows = upsert(f'{D}/vix.csv', 'Date', 'Close', [(d0, c) for d0, c in pairs[-60:] if d0 < ET_TODAY], overwrite=True)
    note(f"VIX(Cboe) ok ~{pairs[-1][0]}")
except Exception as e:
    vix_rows = load_csv(f'{D}/vix.csv'); note(f"VIX 실패: {e}")
# VIX 제2 원천(2026-12-25): FRED VIXCLS — Cboe에 없는 최근 거래일을 채우고, 둘 다 있는 날은 교차 검증
try:
    _fv = fred_csv('VIXCLS'); _vh = {r['Date'] for r in vix_rows}
    _add = [(d0, _fv[d0]) for d0 in _recent_days(10) if d0 not in _vh and d0 in _fv]
    if _add:
        vix_rows = upsert(f'{D}/vix.csv', 'Date', 'Close', _add)
        SRC_FILLED.extend({'sym': 'VIX', 'date': d0, 'val': c, 'src': 'FRED'} for d0, c in _add)
        note('VIX 공백 보충(FRED): ' + ', '.join(f'{d0} {c}' for d0, c in _add))
    xcheck('VIX', {r['Date']: r['Close'] for r in vix_rows if r.get('Close') not in (None, '')}, _fv, 0.005, 'Cboe', 'FRED')
except Exception as e:
    note(f"VIX 제2 원천(FRED) 실패: {str(e)[:60]}")

# 야후 계열 — SMH·MOVE·DXY·WTI (실패 시 결측 허용)
YH_FILL_SYMS = {'SMH', '^MOVE', 'DX-Y.NYB'}   # 60분봉 보충 대상(WTI 제외)
def yahoo(sym, path, rng='6mo'):
    # 정정 14호(2026-11-11): 실행 당일(ET) 봉은 장중 부분값이므로 저장하지 않고, 지난 날짜는 확정 종가로 덮어쓴다.
    # (종전: 당일 봉을 overwrite 없이 저장 → 장중 실행 시점 값이 굳음. SMH 42일·MOVE 23일·DXY 35일·WTI 52일 불일치 실측)
    j = json.loads(get(f'https://query1.finance.yahoo.com/v8/finance/chart/{urllib.request.quote(sym)}?range={rng}&interval=1d'))
    res = j['chart']['result'][0]
    pairs = [(datetime.utcfromtimestamp(t).strftime('%Y-%m-%d'), round(c, 3))
             for t, c in zip(res['timestamp'], res['indicators']['quote'][0]['close']) if c]
    pairs = [(d0, c) for d0, c in pairs if d0 < ET_TODAY]
    # 공백 보충 + 교차 검증 (2026-12-24 도입, 12-25 개정 — 빗나감 장부 M-014): 야후 일봉 → CNBC 일봉 → 야후 60분봉(최후 수단).
    # 일봉이 나중에 채워지면 위 overwrite가 확정 종가로 덮어쓴다. 보충한 날은 SRC_FILLED에 남겨 로그·상태·알림에 표시한다.
    _need = [d0 for d0 in _recent_days(7) if d0 not in {x for x, _ in pairs}]
    _cn = {}
    if sym in CNBC_SYM:
        try: _cn = cnbc_daily(CNBC_SYM[sym])
        except Exception as e: note(f"{sym} 제2 원천(CNBC) 실패: {str(e)[:60]}")
    if _cn:
        xcheck(sym, dict(pairs), _cn, 0.005, '야후', 'CNBC')
        _add = [(d0, _cn[d0]) for d0 in _need if d0 in _cn]
        if _add:
            pairs = sorted(pairs + _add); _need = [d0 for d0 in _need if d0 not in _cn]
            SRC_FILLED.extend({'sym': sym, 'date': d0, 'val': c, 'src': 'CNBC 일봉'} for d0, c in _add)
            note(f"{sym} 일봉 공백 보충(CNBC 일봉): " + ', '.join(f'{d0} {c}' for d0, c in _add))
    if _need and sym in YH_FILL_SYMS:
        try:
            _h = json.loads(get(f'https://query1.finance.yahoo.com/v8/finance/chart/{urllib.request.quote(sym)}?range=1mo&interval=60m'))['chart']['result'][0]
            _off = _h['meta'].get('gmtoffset', 0) or 0; _lastc = {}
            for t, c in zip(_h['timestamp'], _h['indicators']['quote'][0]['close']):
                if c: _lastc[datetime.utcfromtimestamp(t + _off).strftime('%Y-%m-%d')] = c   # 거래소 현지 날짜의 마지막 봉
            _add = [(d0, round(_lastc[d0], 3)) for d0 in _need if d0 in _lastc]
            if _add:
                pairs = sorted(pairs + _add)
                SRC_FILLED.extend({'sym': sym, 'date': d0, 'val': c, 'src': '야후 60분봉(잠정)'} for d0, c in _add)
                note(f"{sym} 일봉 공백 보충(야후 60분봉 마지막 값, 잠정): " + ', '.join(f'{d0} {c}' for d0, c in _add))
        except Exception as e:
            note(f"{sym} 일봉 공백 보충 실패: {e}")
    return upsert(path, 'Date', 'Close', pairs, overwrite=True)

ysrc = {'SMH': (f'{D}/smh_daily.csv', 'smh'), '^MOVE': (f'{D}/move.csv', 'move'),
        'DX-Y.NYB': (f'{D}/dxy.csv', 'dxy'), 'CL=F': (f'{D}/wti.csv', 'wti')}
ydata = {}
for sym, (path, name) in ysrc.items():
    try:
        ydata[name] = yahoo(sym, path); note(f"{name}(야후) ok ~{ydata[name][-1]['Date']}")
    except Exception as e:
        ydata[name] = load_csv(path); note(f"{name} 실패(결측 허용): {e}")

# 재무부 금리 — 공식 CSV (당해년도 전체)
try:
    yr = date.today().year
    # 오류 수정(2026-12-04): 재무부 사이트 개편으로 종전 주소(daily-treasury-rates.csv/{yr}/all)가 12/1부터 404 →
    # 연도별 보관 파일로 교체, 실패하면 '이번 달' 파일로 보충. 열 이름('Date'·'2 Yr'·'10 Yr')과 값은 종전과 동일.
    _TB = 'https://home.treasury.gov/resource-center/data-chart-center/interest-rates'
    _tparts = []
    for _tu in (f'{_TB}/daily-treasury-rate-archives/par-yield-curve-rates-{yr}.csv',
                f'{_TB}/current-month/par-yield-curve/csv/current-month.csv'):
        try:
            _tt = get(_tu).lstrip('\ufeff')
            if _tt.lstrip().lower().startswith('date'): _tparts.append(_tt)
        except Exception as e_t:
            note(f"재무부 원천 일부 실패({_tu.rsplit('/', 1)[-1]}): {e_t}")
    if not _tparts: raise Exception('재무부 수익률 파일을 받지 못함(두 주소 모두 실패)')
    trows = load_csv(f'{D}/treasury.csv'); bymap = {r['Date']: r for r in trows}
    for r in (r_ for _tt in _tparts for r_ in csv.DictReader(io.StringIO(_tt))):
        try:
            m, dd, y = r['Date'].split('/'); iso = f'{y}-{int(m):02d}-{int(dd):02d}'
            y2, y10 = r.get('2 Yr'), r.get('10 Yr')
            if y2 and y10:
                if iso in bymap: bymap[iso].update({'Y2': y2, 'Y10': y10})
                else:
                    trows.append({'Date': iso, 'Y2': y2, 'Y10': y10}); bymap[iso] = trows[-1]
        except Exception: pass
    trows.sort(key=lambda r: r['Date'])
    save_csv(f'{D}/treasury.csv', trows, ['Date', 'Y2', 'Y10'])
    note(f"재무부 ok ~{trows[-1]['Date']}")
except Exception as e:
    trows = load_csv(f'{D}/treasury.csv'); note(f"재무부 실패: {e}")
# 재무부 금리 제2 원천(2026-12-25): FRED DGS2·DGS10 — 재무부에 없는 최근 거래일을 채우고(재무부가 뒤에 게시하면 그 값이 덮어씀), 둘 다 있는 날은 교차 검증
try:
    _f2 = fred_csv('DGS2'); _f10 = fred_csv('DGS10'); _th = {r['Date'] for r in trows}
    _add = [d0 for d0 in _recent_days(10) if d0 not in _th and d0 in _f2 and d0 in _f10]
    if _add:
        trows.extend({'Date': d0, 'Y2': f'{_f2[d0]:.2f}', 'Y10': f'{_f10[d0]:.2f}'} for d0 in _add)
        trows.sort(key=lambda r: r['Date']); save_csv(f'{D}/treasury.csv', trows, ['Date', 'Y2', 'Y10'])
        SRC_FILLED.extend({'sym': '재무부 금리', 'date': d0, 'val': f'{_f2[d0]:.2f}/{_f10[d0]:.2f}', 'src': 'FRED'} for d0 in _add)
        note('재무부 금리 공백 보충(FRED): ' + ', '.join(_add))
    xcheck('2년 금리', {r['Date']: r['Y2'] for r in trows if r.get('Y2')}, _f2, 0.015, '재무부', 'FRED', absolute=True)
    xcheck('10년 금리', {r['Date']: r['Y10'] for r in trows if r.get('Y10')}, _f10, 0.015, '재무부', 'FRED', absolute=True)
except Exception as e:
    note(f"재무부 금리 제2 원천(FRED) 실패: {str(e)[:60]}")

# EPU — policyuncertainty.com 전 역사(1985~)
try:
    txt = get('https://www.policyuncertainty.com/media/All_Daily_Policy_Data.csv')
    epu_hist = []
    for r in csv.DictReader(io.StringIO(txt)):
        try: epu_hist.append((f"{int(r['year'])}-{int(r['month']):02d}-{int(r['day']):02d}", float(r['daily_policy_index'])))
        except Exception: pass
    save_csv(f'{D}/epu.csv', [{'Date': a, 'EPU': b} for a, b in epu_hist[-120:]], ['Date', 'EPU'])
    if len(epu_hist) > 10000:
        save_csv(f'{D}/ext/epu_full.csv', [{'Date': a, 'Close': b} for a, b in epu_hist], ['Date', 'Close'])
    note(f"EPU ok ~{epu_hist[-1][0]} (역사 {len(epu_hist)}일)")
except Exception as e:
    _ef = _load_csv_raw(f'{D}/ext/epu_full.csv')
    if len(_ef) > 10000:
        epu_hist = [(r['Date'], float(r['Close'])) for r in _ef]; note(f"EPU 실패(보존된 전 역사 {len(_ef)}일 사용): {e}")
    else:
        epu_hist = [(r['Date'], float(r['EPU'])) for r in load_csv(f'{D}/epu.csv')]; note(f"EPU 실패(120일 파일 — 백분위 신뢰 낮음): {e}")

# DIX/GEX — squeezemetrics 전 역사
try:
    txt = get('https://squeezemetrics.com/monitor/static/DIX.csv')
    dix_hist = []
    for r in csv.DictReader(io.StringIO(txt)):
        try: dix_hist.append((r['date'], float(r['dix']), float(r['gex'])))
        except Exception: pass
    save_csv(f'{D}/dix.csv', [{'Date': a, 'DIX': b, 'GEX': c} for a, b, c in dix_hist[-120:]], ['Date', 'DIX', 'GEX'])
    note(f"DIX ok ~{dix_hist[-1][0]}")
except Exception as e:
    dix_hist = [(r['Date'], float(r['DIX']), float(r['GEX'])) for r in load_csv(f'{D}/dix.csv')]; note(f"DIX 실패: {e}")

# COT — CFTC 공식(주간)
try:
    js = json.loads(get("https://publicreporting.cftc.gov/resource/gpe5-46if.json?cftc_contract_market_code=209742&$order=report_date_as_yyyy_mm_dd%20DESC&$limit=4"))
    rows = load_csv(f'{D}/cot_tff_nq_lev.csv'); have = {r['report_date'] for r in rows}
    da = load_csv(f'{D}/cot_tff_nq_dealer_am.csv'); have2 = {r['report_date'] for r in da}
    for e in js:
        d0 = e['report_date_as_yyyy_mm_dd'][:10]
        if d0 not in have:
            rows.append({'report_date': d0, 'lev_long': e['lev_money_positions_long'], 'lev_short': e['lev_money_positions_short']})
        if d0 not in have2:
            da.append({'report_date': d0, 'dealer_long': e['dealer_positions_long_all'], 'dealer_short': e['dealer_positions_short_all'],
                       'am_long': e['asset_mgr_positions_long'], 'am_short': e['asset_mgr_positions_short']})
    rows.sort(key=lambda r: r['report_date']); da.sort(key=lambda r: r['report_date'])
    save_csv(f'{D}/cot_tff_nq_lev.csv', rows, ['report_date', 'lev_long', 'lev_short'])
    save_csv(f'{D}/cot_tff_nq_dealer_am.csv', da, ['report_date', 'dealer_long', 'dealer_short', 'am_long', 'am_short'])
    cot_rows = rows; note(f"COT ok ~{rows[-1]['report_date']}")
except Exception as e:
    cot_rows = load_csv(f'{D}/cot_tff_nq_lev.csv'); da = load_csv(f'{D}/cot_tff_nq_dealer_am.csv'); note(f"COT 실패: {e}")

# FINRA 메가캡 SVR
MEGA = {'AAPL', 'MSFT', 'NVDA', 'AMZN', 'TSLA', 'GOOGL', 'META'}
try:
    svr_rows = load_csv(f'{D}/svr_megacap.csv'); have = {r['date'] for r in svr_rows}
    added = 0
    for back in range(1, 15):
        t = date.today() - timedelta(days=back)
        if t.weekday() >= 5: continue
        iso = t.isoformat()
        if iso in have: continue
        try:
            txt = get(f'https://cdn.finra.org/equity/regsho/daily/CNMSshvol{iso.replace("-", "")}.txt')
            s = tot = 0.0
            for line in txt.splitlines():
                p = line.split('|')
                if len(p) >= 5 and p[1] in MEGA:
                    try: s += float(p[2]); tot += float(p[4])
                    except Exception: pass
            if tot > 0: svr_rows.append({'date': iso, 'svr': round(s / tot, 4)}); added += 1
        except Exception: pass
    svr_rows.sort(key=lambda r: r['date'])
    if added: save_csv(f'{D}/svr_megacap.csv', svr_rows, ['date', 'svr'])
    note(f"FINRA SVR +{added} ~{svr_rows[-1]['date'] if svr_rows else '없음'}")
except Exception as e:
    svr_rows = load_csv(f'{D}/svr_megacap.csv'); note(f"FINRA 실패: {e}")

# Equity P/C — Cboe CDN
try:
    pc_rows = load_csv(f'{D}/equity_pc_bydate.csv'); have = {r['date'] for r in pc_rows}
    added = 0
    for back in range(1, 15):
        t = date.today() - timedelta(days=back)
        if t.weekday() >= 5: continue
        iso = t.isoformat()
        if iso in have: continue
        try:
            j = json.loads(get(f'https://cdn.cboe.com/data/us/options/market_statistics/daily/{iso}_daily_options'))
            v = next((x['value'] for x in j.get('ratios', []) if x['name'] == 'EQUITY PUT/CALL RATIO'), None)
            if v: pc_rows.append({'date': iso, 'equity_pc': v, 'source': 'cdn.cboe.com'}); added += 1
        except Exception: pass
    pc_rows.sort(key=lambda r: r['date'])
    if added: save_csv(f'{D}/equity_pc_bydate.csv', pc_rows, ['date', 'equity_pc', 'source'])
    note(f"P/C +{added} ~{pc_rows[-1]['date']}")
except Exception as e:
    pc_rows = load_csv(f'{D}/equity_pc_bydate.csv'); note(f"P/C 실패: {e}")

# GDELT 일별 뉴스 톤 (2026-11-08 추가, 미검증·관찰): SF연준 감성의 1주 지연 보완 후보. 런당 1요청(제한 1회/5초)
gdelt7 = None
try:
    _gp = f'{D}/ext45/gdelt_tone.csv'; _grows = load_csv(_gp)
    try:
        # 2026-12-29(M-017): 429(요청 과다) 거절이 잦아 간격을 두고 최대 3번 시도한다. 거절 안내문(JSON 아님)도 실패로 보고 다시 시도.
        _gj = None; _gtry = 0; _gerr = None
        for _gw in (0, 8, 20):
            if _gw: time.sleep(_gw)
            _gtry += 1
            try:
                _gj = json.loads(get('https://api.gdeltproject.org/api/v2/doc/doc?query=%22stock%20market%22&mode=timelinetone&timespan=30d&format=json'))
                break
            except Exception as _ge:
                _gerr = _ge; _gj = None
        if _gj is None: raise _gerr
        _pairs = [(x['date'][:4] + '-' + x['date'][4:6] + '-' + x['date'][6:8], round(float(x['value']), 3)) for x in _gj['timeline'][0]['data']]
        _pairs = [x for x in _pairs if x[0] < datetime.utcnow().strftime('%Y-%m-%d')]  # 진행 중인 날 제외(정정 14호 동형)
        _grows = upsert(_gp, 'Date', 'Close', _pairs, overwrite=True); note(f"GDELT 톤 ok ~{_pairs[-1][0]}" + (f" ({_gtry}번째 시도)" if _gtry > 1 else ''))
    except Exception as e:
        note(f"GDELT 톤 수집 실패(기존 파일 사용, 3번 시도): {str(e)[:60]}")
    _gd = sorted((r['Date'], float(r['Close'])) for r in _grows if r.get('Close'))
    if len(_gd) >= 7: gdelt7 = round(sum(x[1] for x in _gd[-7:]) / 7, 2)
except Exception as e:
    note(f'GDELT 처리 실패: {e}')

# ============ 2. 계기 계산 (확정 산식 그대로) ============
ndx = {r['Date']: float(r['Close']) for r in ndx_rows}
dates = sorted(ndx); idx = {d0: i for i, d0 in enumerate(dates)}
vix = {r['Date']: float(r['Close']) for r in vix_rows}
svr = {r['date']: float(r['svr']) for r in svr_rows}
pc = {r['date']: float(r['equity_pc']) for r in pc_rows}
cot = sorted((r['report_date'], int(r['lev_short']) - int(r['lev_long'])) for r in cot_rows)
dealer = sorted((r['report_date'], int(r['dealer_long']) - int(r['dealer_short'])) for r in da)
tre = {r['Date']: (float(r['Y2']), float(r['Y10'])) for r in trows if r.get('Y2')}
ys = {n: {r['Date']: float(r['Close']) for r in ydata[n]} for n in ydata}

# 정정 12호(2026-10-24, 오류 수정): FRED 최신일 하루만 처리하던 구조 → 스코어카드 미기입 거래일을
# 오래된 순으로 처리(백필). 잔여가 있으면 종료 코드 10으로 호출자(daily.yml 루프)에 재실행 신호.
_sc0 = _load_csv_raw(f'{D}/daily_scorecard.csv'); _done = {r['date'] for r in _sc0}
_start = min(_done) if _done else dates[-1]
_pending = [d0 for d0 in dates if d0 >= _start and d0 not in _done]
today = _pending[0] if _pending else dates[-1]; i = idx[today]
BACKLOG = max(len(_pending) - 1, 0)
ASOF = today
if _pending: note(f'백필: 미처리 {len(_pending)}일 중 {today} 처리 (잔여 {BACKLOG})')
# as-of 절단 — 모든 계기가 today 기준 값만 보도록 (미래 관측치 제거)
ndx = {k: x for k, x in ndx.items() if k <= today}
vix = {k: x for k, x in vix.items() if k <= today}
svr = {k: x for k, x in svr.items() if k <= today}
pc = {k: x for k, x in pc.items() if k <= today}
# 오류 수정(2026-11-11): COT는 화요일 기준·금요일 발표 — report_date ≤ today로 자르면 백필 때 발표 전 보고서가 보임.
# 처리일−3일로 자르면 실시간(익일 10:40 UTC 실행) 가용 범위와 같다. 엔 COT(ext/jpy_cot)도 동일 적용.
_cot_cut = (date.fromisoformat(today) - timedelta(days=3)).isoformat()
cot = [c for c in cot if c[0] <= _cot_cut]
dealer = [c for c in dealer if c[0] <= _cot_cut]
tre = {k: x for k, x in tre.items() if k <= today}
ys = {n: {k: x for k, x in s_.items() if k <= today} for n, s_ in ys.items()}
epu_hist = [e_ for e_ in epu_hist if e_[0] <= today]
dix_hist = [e_ for e_ in dix_hist if e_[0] <= today]
ret1 = 100 * (ndx[today] / ndx[dates[i-1]] - 1)
cum3 = 100 * (ndx[today] / ndx[dates[i-3]] - 1) if i >= 3 else 0.0
event = abs(ret1) >= 2 or abs(cum3) >= 5
lo_pct = round(100 * (NDX_LOW[today] / ndx[dates[i-1]] - 1), 2) if (today in NDX_LOW and i >= 1) else None
dip_recovered = bool(lo_pct is not None and lo_pct <= -3 and ret1 > -2)  # 장중 −3% 이하였으나 종가는 사건 문턱 위 — 기록·표시만, 판정 아님
if dip_recovered: note(f'장중 급락·종가 회복: 장중 저점 {lo_pct:+.2f}% → 종가 {ret1:+.2f}% (사건 아님, 기록만)')
v = vix.get(today)
vk = sorted(vix)

def chgs(series, n=1):
    """일반 시계열의 최근 n스텝 변화(마지막 값 기준). 데이터 지연 허용 — 최신일 기준."""
    ks = sorted(series)
    if len(ks) < n + 1: return None, None
    return ks[-1], round(series[ks[-1]] - series[ks[-1-n]], 3)

def pctile(win, x): return round(100 * sum(1 for y in win if y <= x) / len(win))

def vix_1y(d0):
    if d0 not in vix: return None
    k = vk.index(d0)
    return None if k < 252 else pctile([vix[vk[j]] for j in range(k-251, k+1)], vix[d0])

def vix_jump(d0):
    if d0 not in vix: return None
    k = vk.index(d0)
    if k < 1: return None
    rels = [vix[vk[j]] / vix[vk[j-1]] - 1 for j in range(1, len(vk))]
    return round(100 * sum(1 for r in rels if r <= vix[d0] / vix[vk[k-1]] - 1) / len(rels), 1)

def smh_gap(d0):
    smh = ys.get('smh', {})
    k = idx.get(d0)
    if k is None or k < 1: return None
    p = dates[k-1]
    if d0 in smh and p in smh:
        return round(100 * (smh[d0] / smh[p] - 1) - 100 * (ndx[d0] / ndx[p] - 1), 2)
    return None

def nsp_f():
    if len(cot) < 52: return None
    return pctile([c[1] for c in cot[-52:]], cot[-1][1])

def svr_rel(d0):
    if d0 not in svr: return None
    sd = sorted(svr); k = sd.index(d0)
    return None if k < 20 else pctile([svr[sd[j]] for j in range(k-20, k)], svr[d0])

def dd60(d0):
    k = idx[d0]
    if k < 60: return None
    return round(100 * (ndx[d0] / max(ndx[dates[j]] for j in range(k-59, k+1)) - 1), 2)

def chg_of(series, d0, n):
    ks = sorted(series);
    if d0 not in series: return None
    k = ks.index(d0)
    return None if k < n else round(series[d0] - series[ks[k-n]], 3)

def pchg_of(series, d0, n=1):
    ks = sorted(series)
    if d0 not in series: return None
    k = ks.index(d0)
    return None if k < n else round(100 * (series[d0] / series[ks[k-n]] - 1), 2)

def day_pchg(series, d0):
    # 오류 수정(2026-12-24, 빗나감 장부 M-014): 처리일과 직전 거래일 값이 모두 있을 때만 당일 변화를 낸다.
    # 원천 공백(야후 일봉 12/22 null) 때 전날 변화나 이틀치 변화가 당일 값으로 실리던 것을 막는다. 정상일 값은 pchg_of와 같다.
    k = idx.get(d0)
    if k is None or k < 1 or d0 not in series or dates[k-1] not in series: return None
    return pchg_of(series, d0)

# 개별 계기
y2 = {d0: a for d0, (a, b) in tre.items()}; y10 = {d0: b for d0, (a, b) in tre.items()}
t_last = sorted(tre)[-1] if tre else None
epu_last = epu_hist[-1] if epu_hist else None
epu_pct = pctile([x for _, x in epu_hist], epu_last[1]) if epu_hist else None
epu_1y = pctile([x for _, x in epu_hist[-365:]], epu_last[1]) if epu_hist and len(epu_hist) >= 180 else epu_pct

# ==== 45단계 신정의: 폭발 진입(EPU·MOVE) + 카드19 3중 일치 (등록: P13, 2026-08-27) ====
def _burst_feats(vals, recent_k=14):
    nn = len(vals)
    if nn < 600: return None, None, False
    ma22 = [sum(vals[i-21:i+1])/22 if i >= 21 else None for i in range(nn)]
    def _pw(i, w, arr, x):
        lo = max(0, i-w+1); win = [y for y in arr[lo:i+1] if y is not None]
        return 100.0*sum(1 for y in win if y <= x)/len(win) if len(win) >= max(30, w//3) and x is not None else None
    lp = [_pw(i, 504, ma22, ma22[i]) for i in range(nn)]
    sd = [(sum((x-sum(vals[i-21:i+1])/22)**2 for x in vals[i-21:i+1])/22)**0.5 if i >= 21 else None for i in range(nn)]
    dp = [_pw(i, 252, sd, sd[i]) if i >= 252 else None for i in range(nn)]
    def _er(arr):
        for i in range(max(1, nn-recent_k), nn):
            if arr[i] is not None and arr[i-1] is not None and arr[i] >= 95 and arr[i-1] < 95: return True
        return False
    return lp[-1], dp[-1], (_er(lp) or _er(dp))
epu_lv = epu_dp = mv_lv = mv_dp = sent_p = None; epu_burst = mv_burst = False
try:
    if epu_hist: epu_lv, epu_dp, epu_burst = _burst_feats([x for _, x in epu_hist])
except Exception as e: note(f'EPU 폭발 계산 실패: {e}')
try:
    _mvf = {r['Date']: float(r['Close']) for r in load_csv(f'{D}/ext/move_full.csv')}
    if ys.get('move'): _mvf.update(ys['move'])
    mv_lv, mv_dp, mv_burst = _burst_feats([_mvf[k] for k in sorted(_mvf)], recent_k=10)
except Exception as e: note(f'MOVE 폭발 계산 실패: {e}')
try:
    _sfh = {r['Date']: float(r['Close']) for r in load_csv(f'{D}/ext/sf_sentiment.csv')}
    sent_p, _, _ = _burst_feats([_sfh[k] for k in sorted(_sfh)])
except Exception as e: note(f'감성 계산 실패: {e}')
_ndl_ = sorted(ndx)
mom22 = 100*(ndx[_ndl_[-1]]/ndx[_ndl_[-23]]-1) if len(_ndl_) >= 23 else None
c19_noise = bool(epu_burst or mv_burst)
c19_cap = mom22 is not None and mom22 <= -5
c19_sent = sent_p is not None and sent_p <= 50
c19_all = c19_noise and c19_cap and c19_sent
# FOMC 캘린더 자동 태깅 (46단계)
try:
    _fomc = {r['Date'] for r in load_csv(f'{D}/ext/fomc_dates.csv')}
    _y_, _m_, _d_ = map(int, today.split('-'))
    _prev = (date(_y_, _m_, _d_) - timedelta(days=1)).isoformat()
    fomc_flag = '결정일 당일' if today in _fomc else ('결정일 익일' if _prev in _fomc else None)
except Exception:
    fomc_flag = None
c19_str = ('폭발' if c19_noise else '소음무') + '·' + ('항복' if c19_cap else '가격무') + '·' + ('침울' if c19_sent else '톤무')
epu_burst_val = max([x for x in (epu_lv, epu_dp) if x is not None], default=None)

# ==== 카드20: 실적 캘린더 필터 (P14, 등록 2026-08-29) ====
try:
    _earn_rows = load_csv(f'{D}/ext45/earnings_mag7.csv')
    _y2, _m2, _d2 = map(int, today.split('-'))
    _t0 = date(_y2, _m2, _d2)
    earn7 = sorted({r['ticker'] for r in _earn_rows if _t0 < date(*map(int, r['date'].split('-'))) <= _t0 + timedelta(days=7)})
except Exception as e:
    earn7 = None; note(f'실적 캘린더 실패: {e}')
mom22_prev = 100*(nv_prev := ndx[_ndl_[-2]], nv_prev/ndx[_ndl_[-24]]-1)[1] if len(_ndl_) >= 24 else None
cap_entry = (mom22 is not None and mom22_prev is not None and mom22 <= -5 and mom22_prev > -5)
c20_hold = c19_cap and earn7 is not None and len(earn7) > 0
dix_last = dix_hist[-1] if dix_hist else None
sr = svr_rel(sorted(svr)[-1]) if svr else None
pc_last = sorted(pc)[-1] if pc else None
np_ = nsp_f()
dn = dealer[-1][1] if dealer else None
sg = smh_gap(today)
v1y = vix_1y(today); vj = vix_jump(today)
move_d, move_c5 = (sorted(ys['move'])[-1], chg_of(ys['move'], sorted(ys['move'])[-1], 5)) if ys.get('move') else (None, None)
# ---- 추가 열(2026-11-08, 관찰·표시 전용): VXN·기간구조·SMH 당일% — 48·53단계 정합. 문턱 없음 ----
vxn_v = t9_v = vterm_v = vxn_gap = smh_ret = None
try:
    _vxn = {r['Date']: float(r['Close']) for r in load_csv(f'{D}/ext/vxn.csv')}
    _v9d = {r['Date']: float(r['Close']) for r in load_csv(f'{D}/ext/vix9d.csv')}
    _v3m = {r['Date']: float(r['Close']) for r in load_csv(f'{D}/ext/vix3m.csv')}
    def _la(s_):
        ks_ = sorted(s_); return s_[ks_[-1]] if ks_ else None
    vxn_v = _la(_vxn); _v9v = _la(_v9d); _v3v = _la(_v3m)
    if v:
        t9_v = round(_v9v / v, 3) if _v9v else None
        vterm_v = round(v / _v3v, 3) if _v3v else None
        vxn_gap = round(vxn_v - v, 2) if vxn_v is not None else None
    _sm = ys.get('smh', {}); _sk = sorted(_sm)
    smh_ret = day_pchg(_sm, today)   # 오류 수정(2026-12-24): 파일의 마지막 두 행이 아니라 처리일 기준
except Exception as e:
    note(f'추가 열 계산 실패: {e}')

# ============ 3. 칸별 패널 ============
def gauge(name, val, read, state='na'):
    return {'name': name, 'val': val, 'read': read, 'state': state}
def st(cond_warn, cond_hot=False, missing=False):
    if missing: return 'na'
    return 'hot' if cond_hot else ('warn' if cond_warn else 'ok')

y2c1 = chg_of(y2, today, 1)   # 오류 수정(2026-11-11): 당일 관측 없으면(채권 휴장) None — 전일 변화를 당일로 표시하지 않음
y2c5 = chg_of(y2, t_last, 5) if t_last else None
y10c1 = chg_of(y10, today, 1)
y10c5 = chg_of(y10, t_last, 5) if t_last else None
dxc1 = day_pchg(ys['dxy'], today) if ys.get('dxy') else None   # 오류 수정(2026-12-24): 처리일 값이 없으면 None
wtc1 = day_pchg(ys['wti'], today) if ys.get('wti') else None
drawdown = dd60(today)

# L2′ 탐사 게이지: MOVE × 커브(10Y−3M) 결합 백분위 (2020~ 전 역사 순위 곱, in-sample 탐사 등급)
mc_pct = None
try:
    mf = {r['Date']: float(r['Close']) for r in load_csv(f'{D}/ext/move_full.csv')}
    y3 = {r['Date']: float(r['Close']) for r in load_csv(f'{D}/ext/y3m.csv')}
    y10f = {r['Date']: float(r['Close']) for r in load_csv(f'{D}/ext/y10_full.csv')}
    def _asof(s, d0, back=10):
        y_, m_, dd_ = map(int, d0.split('-')); t_ = date(y_, m_, dd_)
        for b in range(back):
            k = (t_ - timedelta(days=b)).isoformat()
            if k in s: return s[k]
        return None
    hist = []
    for d0 in sorted(k for k in y10f if k >= '2020-01-01'):
        a = _asof(mf, d0); c1, c2 = y10f.get(d0), _asof(y3, d0)
        if a is not None and c1 is not None and c2 is not None:
            hist.append((d0, a, c1 - c2))
    if len(hist) > 300:
        mvv = [x[1] for x in hist]; cvv = [x[2] for x in hist]
        rm = sorted(mvv); rc = sorted(cvv)
        import bisect
        pr_m = [bisect.bisect_right(rm, v) / len(rm) for v in mvv]
        pr_c = [bisect.bisect_right(rc, v) / len(rc) for v in cvv]
        prod = [(pm - 0.5) * (pc - 0.5) for pm, pc in zip(pr_m, pr_c)]
        sp = sorted(prod)
        mc_pct = round(100 * bisect.bisect_right(sp, prod[-1]) / len(sp))
        note(f"MOVE×커브 게이지 ok ~{hist[-1][0]} 백분위 {mc_pct}")
except Exception as e:
    note(f"MOVE×커브 게이지 실패: {e}")

# ---- D칸 신용 조기경보 게이지 (32c, 관찰 등급 — 사전등록 전 판정 자산 아님) ----
kink_v = None; standoff = None
try:
    _b4 = {r['Date']: float(r['Close']) for r in load_csv(f'{D}/ext/bill4w.csv')}
    _t3 = {r['Date']: float(r['Close']) for r in load_csv(f'{D}/ext/tb3m.csv')}
    _k4 = sorted(_b4); _k3 = sorted(_t3)
    if _k4 and _k3: kink_v = round(_b4[_k4[-1]] - _t3[_k3[-1]], 2)
    _tg = {r['Date']: float(r['Close']) for r in load_csv(f'{D}/ext/tga.csv')}
    _kt = sorted(_tg)
    if len(_kt) > 14:
        _tg13 = 100 * (_tg[_kt[-1]] / _tg[_kt[-14]] - 1)
        # 셧다운형: 예산 데드라인(9/30·CR 만료) ±30일 (등록서 P12 정의). 9/30 이전 CR로 해소된 해는
        # 실효 데드라인 = CR 만료일로 대체 — 수동 갱신 (정정 11호, 2026-10-04 사용자 승인)
        FISCAL_DEADLINES = {2026: ['2026-12-11']}  # FY27 CR 9/2 서명 → 12/11까지 자금
        _td = date.fromisoformat(today[:10])
        _dls = [date.fromisoformat(s) for y in (_td.year - 1, _td.year)
                for s in FISCAL_DEADLINES.get(y, [f'{y}-09-30'])]
        _budget_win = any(abs((_td - d).days) <= 30 for d in _dls)
        if _tg13 <= -40:
            standoff = 'ON(한도형 — TGA 급감)'
        elif _budget_win:
            standoff = 'ON(셧다운형 — 예산 데드라인 창)'
        else:
            standoff = 'OFF'
except Exception as e:
    note(f'킹크 게이지 실패: {e}')
bei_curve_v = None
try:
    _b5 = {r['Date']: float(r['Close']) for r in load_csv(f'{D}/ext/bei5y.csv')}
    _b10 = {r['Date']: float(r['Close']) for r in load_csv(f'{D}/ext/bei10y.csv')}
    _k5 = sorted(_b5); _k10 = sorted(_b10)
    if _k5 and _k10: bei_curve_v = round(_b10[_k10[-1]] - _b5[_k5[-1]], 2)
except Exception as e:
    note(f'BEI커브 게이지 실패: {e}')
cred_spread = None; cred_state = None; hy22 = None; ocr22 = None; bdc_r66 = None; clo_r22 = None; nfci_lev_v = None; lev_state = None; pff_r22 = None; jpy5 = None; jcot_pct = None
try:
    _jp = {r['Date']: float(r['Close']) for r in load_csv(f'{D}/ext/usdjpy.csv')}
    _jk = sorted(_jp)
    if len(_jk) > 6: jpy5 = round(100 * (_jp[_jk[-1]] / _jp[_jk[-5]] - 1), 2)
    _jc = {r['Date']: float(r['Close']) for r in load_csv(f'{D}/ext/jpy_cot.csv') if r['Date'] <= _cot_cut}
    _ck = sorted(_jc)
    if len(_ck) > 60:
        _hist = [_jc[k] for k in _ck[-52:]]
        jcot_pct = round(100 * sum(1 for x in _hist if x <= _jc[_ck[-1]]) / len(_hist))
except Exception as e:
    note(f'캐리 게이지 실패: {e}')
try:
    _pf = {r['Date']: float(r['Close']) for r in load_csv(f'{D}/ext/pff.csv')}
    _lq = {r['Date']: float(r['Close']) for r in load_csv(f'{D}/ext/lqd.csv')}
    def _p22b(s):
        ks = sorted(s)
        return 100 * (s[ks[-1]] / s[ks[-16]] - 1) if len(ks) > 16 else None
    _x = _p22b(_pf); _y = _p22b(_lq)
    if _x is not None and _y is not None: pff_r22 = round(_x - _y, 2)
except Exception as e:
    note(f'PFF 게이지 실패: {e}')
try:
    _lv = {r['Date']: float(r['Close']) for r in load_csv(f'{D}/ext/nfci_lev.csv')}
    _cr2 = {r['Date']: float(r['Close']) for r in load_csv(f'{D}/ext/nfci_credit.csv')}
    _k1 = sorted(_lv); _k2 = sorted(_cr2)
    if _k1 and _k2:
        nfci_lev_v = round(_lv[_k1[-1]], 2)
        lev_state = '느슨한 신용+과잉 레버리지 (취약 배경)' if (nfci_lev_v >= 0.1 and _cr2[_k2[-1]] <= nfci_lev_v) else '보통'
except Exception as e:
    note(f'NFCI 게이지 실패: {e}')
try:
    _arc = {r['Date']: float(r['Close']) for r in load_csv(f'{D}/ext/arcc.csv')}
    _spq = {r['Date']: float(r['Close']) for r in load_csv(f'{D}/ext/spx.csv')}
    def _p66(s):
        ks = sorted(s)
        return 100 * (s[ks[-1]] / s[ks[-46]] - 1) if len(ks) > 46 else None
    _a = _p66(_arc); _s = _p66(_spq)
    if _a is not None and _s is not None: bdc_r66 = round(_a - _s, 1)
    _ja = {r['Date']: float(r['Close']) for r in load_csv(f'{D}/ext/jaaa.csv')}
    _jb = {r['Date']: float(r['Close']) for r in load_csv(f'{D}/ext/jbbb.csv')}
    def _p22(s):
        ks = sorted(s)
        return 100 * (s[ks[-1]] / s[ks[-16]] - 1) if len(ks) > 16 else None
    _x = _p22(_jb); _y = _p22(_ja)
    if _x is not None and _y is not None: clo_r22 = round(_x - _y, 2)
except Exception as e:
    note(f'BDC 게이지 실패: {e}')
try:
    _baa = {r['Date']: float(r['Close']) for r in load_csv(f'{D}/ext/baa_full.csv')}
    for r in load_csv(f'{D}/ext/baa.csv'): _baa[r['Date']] = float(r['Close'])
    _aaa = {r['Date']: float(r['Close']) for r in load_csv(f'{D}/ext/aaa_full.csv')}
    for r in load_csv(f'{D}/ext/aaa.csv'): _aaa[r['Date']] = float(r['Close'])
    _sp = {d0: _baa[d0] - _aaa[d0] for d0 in _baa if d0 in _aaa}
    _sd = sorted(_sp)
    if len(_sd) > 300:
        cred_spread = round(_sp[_sd[-1]], 2)
        _vals = [_sp[d0] for d0 in _sd]
        _ma200 = sum(_vals[-200:]) / 200
        _ma200_prev = sum(_vals[-266:-66]) / 200 if len(_vals) >= 266 else _ma200
        _med = sorted(_vals)[len(_vals) // 2]
        _slope = _ma200 - _ma200_prev
        if cred_spread > _ma200 and _slope > 0.02:
            cred_state = '초입 경보 (수준 낮음·상승 전환)' if cred_spread < _med else '전환 후기'
        else:
            cred_state = '비점등'
    _hy = {r['Date']: float(r['Close']) for r in load_csv(f'{D}/ext/hy_oas.csv')}
    _hs = sorted(_hy)
    if len(_hs) > 30: hy22 = round(_hy[_hs[-1]] - _hy[_hs[-16]], 2)
    _oc = {r['Date']: float(r['Close']) for r in load_csv(f'{D}/ext/ofr_credit.csv')}
    _os = sorted(_oc)
    if len(_os) > 30: ocr22 = round(_oc[_os[-1]] - _oc[_os[-16]], 2)
except Exception as e:
    note(f'신용 경보 게이지 실패: {e}')

# ---- B칸 분할 게이지 (2026-08-09 사용자 판정: B1 거시지표 / B2 침체공포) ----
cyc_gap = None; cu22v = None
try:
    _tre2 = {r['Date']: float(r['Y2']) for r in load_csv(f'{D}/treasury.csv') if r.get('Y2')}
    _efr2 = {r['Date']: float(r['Close']) for r in load_csv(f'{D}/ext/effr.csv')}
    def _asofP(s, d0, back=14):
        yy0, mm0, dd0 = map(int, d0.split('-')); t0 = date(yy0, mm0, dd0)
        for b in range(back):
            k = (t0 - timedelta(days=b)).isoformat()
            if k in s: return s[k]
        return None
    _a = _asofP(_tre2, today); _b = _asofP(_efr2, today)
    if _a is not None and _b is not None: cyc_gap = round(_a - _b, 2)
    _cop = {r['Date']: float(r['Close']) for r in load_csv(f'{D}/ext/copper.csv')}
    _gld = {r['Date']: float(r['Close']) for r in load_csv(f'{D}/ext/gold.csv')}
    _c1 = _asofP(_cop, today); _g1 = _asofP(_gld, today)
    _d30 = (date(*map(int, today.split('-'))) - timedelta(days=30)).isoformat()
    _c0 = _asofP(_cop, _d30); _g0 = _asofP(_gld, _d30)
    if all(x is not None for x in (_c1, _g1, _c0, _g0)) and _g1 and _g0:
        cu22v = round(100 * ((_c1 / _g1) / (_c0 / _g0) - 1), 1)
except Exception as e:
    note(f'B분할 게이지 실패: {e}')

# ---- D칸 위험 근접도 (32m — 직전 원형 문턱 동결, 관찰 등급) ----
prox_hits = None; prox_tot = None; prox_list = ''
try:
    _ld = lambda nm: {r['Date']: float(r['Close']) for r in load_csv(f'{D}/ext/{nm}.csv')}
    def _last(s): ks = sorted(s); return s[ks[-1]] if ks else None
    def _chN(s, n):
        ks = sorted(s)
        return (s[ks[-1]] - s[ks[-n]]) if len(ks) > n else None
    _checks = []
    _lv2 = _ld('nfci_lev'); _cr3 = _ld('nfci_credit')
    _v = _last(_lv2); _c = _last(_cr3)
    if _v is not None: _checks.append(('레버', _v >= -0.08))
    if _v is not None and _c is not None: _checks.append(('G', (_c - _v) <= 0.05))
    _b2 = _ld('baa_full'); _a2 = _ld('aaa_full')
    try:
        for r in load_csv(f'{D}/ext/baa.csv'): _b2[r['Date']] = float(r['Close'])
        for r in load_csv(f'{D}/ext/aaa.csv'): _a2[r['Date']] = float(r['Close'])
    except Exception: pass
    _spd = {d0: _b2[d0] - _a2[d0] for d0 in _b2 if d0 in _a2}
    _s66 = _chN(_spd, 45)
    if _s66 is not None: _checks.append(('스프66Δ', _s66 >= -0.03))
    _o22 = _chN(_ld('ofr_credit'), 16)
    if _o22 is not None: _checks.append(('OFR22Δ', _o22 >= 0.01))
    if bdc_r66 is not None: _checks.append(('BDC', bdc_r66 <= -2.96))
    if pff_r22 is not None: _checks.append(('PFF', pff_r22 <= -0.14))
    if jcot_pct is not None: _checks.append(('엔COT', jcot_pct <= 41.35))
    _cp2 = _ld('cp3m'); _tb2 = _ld('tb3m')
    _x = _last(_cp2); _y = _last(_tb2)
    if _x is not None and _y is not None: _checks.append(('CP', (_x - _y) >= 0.14))
    _dp = _ld('deposits'); _dk = sorted(_dp)
    if len(_dk) > 14: _checks.append(('예금', 100 * (_dp[_dk[-1]] / _dp[_dk[-14]] - 1) <= 1.36))
    _mvv = move_d and ys['move'][move_d]
    if _mvv: _checks.append(('MOVE', _mvv >= 79.16))
    prox_hits = sum(1 for _, b in _checks if b); prox_tot = len(_checks)
    prox_list = '·'.join(n for n, b in _checks if b)
    _wood_names = {'레버', 'G', '엔COT', '예금'}
    prox_wood = sum(1 for n, b in _checks if b and n in _wood_names)
    prox_fire = sum(1 for n, b in _checks if b and n not in _wood_names)
    prox_wt = sum(1 for n, _ in _checks if n in _wood_names)
    prox_ft = sum(1 for n, _ in _checks if n not in _wood_names)
except Exception as e:
    note(f'근접도 실패: {e}')

panels = {
 'A': {'title': 'A 통화정책 (86건)', 'grammar': '서프라이즈 용량 반응 — 2Y 당일 변화가 출력과 단조(#019). 큰 |2Y당일|이 곧 사건 용량.',
   'g': [gauge('2Y 당일 변화(pp)', y2c1, '±0.10 이상이면 서프라이즈 급', st(y2c1 is not None and abs(y2c1) >= 0.10, missing=y2c1 is None)),
         gauge('2Y 5일 변화(pp)', y2c5, '누적 재가격 방향', 'na' if y2c5 is None else 'ok')]},
 'B1': {'title': 'B1 거시지표 (45건)', 'grammar': '사이클 지배(카드11) — 지표 내용(핫/쿨/호조/둔화)보다 사이클 위치가 1개월을 결정. 긴축기 상승사건 전패급. 10일 체크포인트 정합 89%. 2022 적재 명기, 홀드아웃 카운트 중(P8 포함).',
   'g': [gauge('Y2−EFFR 사이클 게이지(pp)', cyc_gap, '≤+0.25 완화·종점(지표 사건 우호) / >+0.25 긴축(경계)', st(cyc_gap is not None and cyc_gap > 0.25, missing=cyc_gap is None)),
         gauge('2Y 당일 변화(pp)', y2c1, 'A칸과 계기 공유', 'na' if y2c1 is None else 'ok')]},
 'B2': {'title': 'B2 침체공포 (23건)', 'grammar': '재가격 문법 — 사이클 규칙 무효(오히려 역행: 긴축기에 기준선보다 우위). 구리/금 급락 후 사건=항복 국면(카드8), L3 부호 반전(+0.45 역독).',
   'g': [gauge('구리/금 22일 변화(%)', cu22v, '큰 음수(이미 급락)면 침체 재가격 완료 — 사건 시 반등 우세', 'na' if cu22v is None else 'ok'),
         gauge('10Y 당일 변화(pp)', y10c1, '장기 재가격', 'na' if y10c1 is None else 'ok')]},
 'C': {'title': 'C 지정학·충격 (78건)', 'grammar': '에너지·통화형=달러 용량계(상관 0.69)·유가 보조. 보건형=VIX 경로만. 방향 비대칭: 고조 달러 0.57 / 완화 방출 0.33(#080).',
   'g': [gauge('달러 당일 %', dxc1, '급등(+0.5↑)=고조 용량 — 하락은 무해(완화·방출 신호)', st(dxc1 is not None and dxc1 >= 0.5, missing=dxc1 is None)),
         gauge('WTI 당일 %', wtc1, '보조 용량계', st(wtc1 is not None and abs(wtc1) >= 3, missing=wtc1 is None)),
         gauge('뉴스 톤 GDELT 7일 평균 [미검증]', gdelt7, "GDELT 일별 톤('stock market' 기사, 음수=부정). SF연준 감성 지연 보완 후보 — 상관 검증 전 참고만", 'na'),
         gauge('EPU 폭발 게이지', epu_burst_val, f'수준p {epu_lv and round(epu_lv)}·산포p {epu_dp and round(epu_dp)} (2년/1년 이동창) — 95+ 진입=폭발. 단독 중립, 카드19 성분', st(epu_burst_val is not None and epu_burst_val >= 95, missing=epu_burst_val is None)),
         gauge('카드19: 소음·톤·항복 3중', c19_str, f'EPU∪MOVE 폭발 {"ON" if c19_noise else "off"} / mom22 {("%+.1f%%" % mom22) if mom22 is not None else "—"} / 감성p {sent_p and round(sent_p)} — 3중 일치=매수 문법(1개월 +9.9%·2개월 +16.3%, 2018+ 11에피소드 91%). P13 카운트', st(c19_all, missing=mom22 is None))]},
 'D': {'title': 'D 신용·시스템 (5건)', 'grammar': '표본 5건 — 식 검증 불가. 봉인 관찰(32단계): 2020년대 신용 사건 5/5가 한 달 양수(정책 즉시 개입 시대), 항복 축은 VIX가 아니라 MOVE·OFR(SVB는 VIX 23에 MOVE 170), 저VIX 경고·10일 체크포인트 이식 불가.',
   'g': [gauge('MOVE', move_d and ys['move'][move_d], '채권 발작 온도계', st(move_d is not None and ys['move'][move_d] >= 120, missing=move_d is None)),
         gauge('MOVE 5일 변화', move_c5, '급등=시스템 경계', 'na' if move_c5 is None else 'ok'),
         gauge('신용 스프레드 (BAA−AAA)', cred_spread, f'사이클 상태: {cred_state or "계산 불가"} — 방향성 관찰 전용(32f 유의 미달 9%·에피소드 의존): 저점 상승 전환의 역사 명중 2000·01·18·22 / 실패 1998·2005', 'na' if cred_spread is None else ('warn' if (cred_state or '').startswith('초입') else 'ok')),
         gauge('하이일드 스프레드 22일 변화(pp)', hy22, '급확대=신용 재가격 진행(②③상한 경계) — 사모신용 사각 주의', st(hy22 is not None and hy22 >= 0.4, missing=hy22 is None)),
         gauge('OFR 신용 서브지수 22일 변화', ocr22, '+0.3 이상이며 VIX 평온하면 2007형 괴리 관찰', st(ocr22 is not None and ocr22 >= 0.3, missing=ocr22 is None)),
         gauge('BDC 상대강도 66일 (ARCC−SPX, %p)', bdc_r66, '사모신용의 공개 시가평가 — 감별 전용(타이밍 예측 기각): ≤−8이면 사모신용 스트레스 진행. 신용 사건 시 진원지 판독(2007·2015·2025 점등 / GE·헝다 비점등)', st(bdc_r66 is not None and bdc_r66 <= -8, missing=bdc_r66 is None)),
         gauge('CLO 메자닌 상대 22일 (JBBB−JAAA, %p)', clo_r22, '레버리지론 하위등급 약세 = 사모신용 인접 스트레스 (감별 보조)', st(clo_r22 is not None and clo_r22 <= -1, missing=clo_r22 is None)),
         gauge('위험 2층: 장작(배경)×불씨(발화)', prox_hits is not None and f'장작 {prox_wood}/{prox_wt} · 불씨 {prox_fire}/{prox_ft}', f'현황판 전용(32p: 단순 MOVE·VIX 조합보다 못함 — 꼬리 농축 주장 철회, 정정 8호). 장작=느린 취약성 / 불씨=빠른 재가격의 분해 표시. 유일 생존 단서는 순서 조건(장작 60일 선행 후 발화 — 탐사, P9 대기). 점등: {prox_list or "없음"}', st(prox_hits is not None and prox_wood >= 3 and prox_fire >= 3, missing=prox_hits is None)),
         gauge('엔 캐리 게이지 (USDJPY 5일 %)', jpy5, '큰 음수=엔 급등=캐리 청산 진행(동시·감별 전용, 상시 예측 실격). 항복 동반(VIX≥25) 시 3개월 +16.2%/83% — 역사적 매수 구간. 저VIX의 조용한 엔 급등은 고점 경고 단서(2000·2002·2023-07)', st(jpy5 is not None and jpy5 <= -3, missing=jpy5 is None)),
         gauge('엔 투기 포지션 52주 백분위', jcot_pct, '≤10 순숏 극단=캐리 취약 배경(타이밍 아닌 규모 증폭 조건 — 2024-07 백분위 1% 한 달 뒤 대청산)', st(jcot_pct is not None and jcot_pct <= 10, missing=jcot_pct is None)),
         gauge('은행 우선주 상대 22일 (PFF−LQD, %p)', pff_r22, '은행판 강도 감별(사건 시 전용, 상시 무정보): ≤−10 시스템급(2008형) / −5~0 국지 / 양수 무해(NYCB형)', st(pff_r22 is not None and pff_r22 <= -5, missing=pff_r22 is None)),
         gauge('NFCI 레버리지 서브지수', nfci_lev_v, f'방향성 관찰 전용(32f 블록 플라시보 유의 미달 11%): {lev_state or "?"} — 역사적으로 이 배경의 3개월이 기준선보다 약했음(우연 범위와 겹침). 국면 게이지와 독립축인 점만 확정', st(nfci_lev_v is not None and (lev_state or '').startswith('느슨'), missing=nfci_lev_v is None))]},
 'E': {'title': 'E 빅테크 실적·섹터 (51건)', 'grammar': '카드14(33단계): 실적 사건의 1개월은 실적이 아니라 인플레 제약 환경이 결정. 긴축기엔 실적 랠리도 fake(38%). 시즌 첫 사건만 정보. 긴축기 1개월 랠리는 2개월째 역전(14%).',
   'g': [gauge('smh_gap (SMH−NDX)', sg, '큰 음수=반도체발. 동시 판독 전용(전조 아님)', st(sg is not None and abs(sg) >= 2, cond_hot=sg is not None and sg <= -3, missing=sg is None)),
         gauge('BEI 커브 (10Y−5Y 기대인플레, pp)', bei_curve_v, '역전(≤0)=인플레 제약 극심 — 실적 사건 시 1개월 열위 15%(카드14 1단, P10 카운트). 정상권(+0.1↑)은 무정보 — 판정 금지', st(bei_curve_v is not None and bei_curve_v <= 0, missing=bei_curve_v is None)),
         gauge('카드20: 실적 캘린더 필터', ('보류: ' + '·'.join(earn7)) if (earn7 and c19_cap) else (f'임박 {len(earn7)}건' if earn7 else ('청정' if earn7 == [] else None)), f'7일 내 빅테크 실적 {earn7 if earn7 else "없음"} — 항복 상태에서 임박이면 항복 매수 보류(임박 −3.6% vs 청정 +5.0%, 46c: 열위는 상대적·2022 의존 명기). 항복+청정이면 P14 카운트', st(bool(c20_hold), missing=earn7 is None))]},
 'F': {'title': 'F 무역·재정·정책 (44건)', 'grammar': '자책골 3형(카드15~17): 관세=반응함수(RF 실적)가 생사 / 재정=데드라인 대치 매수+킹크 / 규제·수출통제=무출구 만성화 소화. 상세는 사건 시 카드.',
   'g': [gauge('구리/금 22일 (카드8·15 병용, %)', cu22v, '큰 음수=정책 충격 재가격 완료(관세 타격 시 매수 축 — 반응함수 무관 생존)', 'na' if cu22v is None else 'ok'),
         gauge('재정 대치 스위치 (TGA 13주)', standoff, '한도형 대치의 기계 신호. ON이면 아래 킹크를 매일 판독(P12)', st(standoff is not None and str(standoff).startswith('ON'), missing=standoff is None)),
         gauge('국채 킹크 (4주−3개월, pp)', kink_v, '대치 스위치 ON에서 ≥+0.20 점등 = 디폴트 공포 가격 절정 = 이후 1개월 우호(+8.1%/95%, P12 카운트). 스위치 OFF면 무시', st(kink_v is not None and standoff is not None and str(standoff).startswith('ON') and kink_v >= 0.2, missing=kink_v is None)),
         gauge('EPU 폭발 게이지', epu_burst_val, 'C칸과 공유 — 95+ 진입=폭발(카드19 성분)', 'na' if epu_burst_val is None else 'ok')]},
 'G': {'title': 'G 기술적·수급 (21건)', 'grammar': '카드18: 뉴스 없는 급등은 fake 우세(−19pp, 방향성 관찰) — 추격 금지. 무촉매 급등은 신고가권 전용 현상. 진원 감별: P/C 과열=모멘텀 / NSP 과밀=스퀴즈 / 숏감마=감마.',
   'g': [gauge('SVR 20일 상대', sr, '≤20 저공매도 / ≥80 숏 과밀(#049)', st(sr is not None and (sr <= 20 or sr >= 80), missing=sr is None)),
         gauge('Equity P/C', pc.get(pc_last), '≤0.55 과열 낙관(#066)', st(pc_last is not None and pc[pc_last] <= 0.55, missing=pc_last is None)),
         gauge('NSP 52주 백분위', np_, '≥80 과밀 — 딜러 순숏 국면에선 휴면(#082)', 'na' if np_ is None else ('warn' if (np_ >= 80 and dn is not None and dn > 0) else 'ok')),
         gauge('딜러 순포지션', dn, '양수 복귀=NSP 부활 조건(#082)', st(dn is not None and dn < 0, missing=dn is None)),
         gauge('DIX', dix_last and dix_last[1], '높을수록 다크풀 매집', 'na' if dix_last is None else 'ok')]},
 'REGIME': {'title': '공통 국면', 'grammar': 'VER #001: VIX≥28 하락 사건 → 1개월 반등 재측정 74%(28~35 68%·35+ 86%, 에피소드 첫날 67%=기준선 — 49단계). 저VIX 하락은 P1(후보 등급): 아래 결합백분위 ≥80이면 약세 기울기.',
   'g': [gauge('VIX', v, '≥28 국면 / ≥35 확진(#072)', st(v is not None and v >= 28, cond_hot=v is not None and v >= 35, missing=v is None)),
         gauge('VIX 1년 백분위', v1y, '≥90 상대 공포 국면(#083)', st(v1y is not None and v1y >= 90, missing=v1y is None)),
         gauge('VIX 상대급변 백분위', vj, '≥95 급변(#083 A2)', st(vj is not None and vj >= 95, missing=vj is None)),
         gauge('VXN · VIX9D/VIX [관찰]', (f'{vxn_v} · {t9_v}' if vxn_v is not None else None), 'NDX 고유 공포(VXN)와 단기 공포 가격(T9≥1=백워데이션). 53단계 관찰: VIX 28 진입일 T9≥1.10이면 22일 내 VIX 35 도달 6/7 — 판정 아님', 'na'),
         gauge('60일 고점 대비(%)', drawdown, '깊을수록 항복 국면(#033)', st(drawdown is not None and drawdown <= -10, missing=drawdown is None)),
         gauge('MOVE×커브 결합백분위 [탐사]', mc_pct,
               '저VIX 체제 전용 하방 게이지(L2′) — P1 후보 등급(홀드아웃 1차 합격): 하락 사건 시 ≥80이면 약세 기울기. 상시판(≥90 경계)은 P7 시험 중. VIX≥28 국면에선 무효',
               'na' if mc_pct is None else ('warn' if (mc_pct >= 90 and (v is None or v < 28)) else 'ok'))]},
}

# ============ 4. 1개월 기울기 (2026-11-26 사용자 승인 개편) ============
# 종전: 검증 등급 자산(#001)이 있을 때만 판정, 그 외 '판정 불가/자산 없음'.
# 개편: 사건마다 '기울기 + 등급 + 과거 확률'을 표시한다. 등급 = VER(검증)·CAND(후보: 사전등록 1차 합격)·OBS(관찰: 참고).
#       모든 기울기는 대장 AUTO 행의 lean 열에 적립되어 22거래일 뒤 lean_hit로 자동 채점된다. 문턱(28·35·80·20·+0.25)은 기존 자산 그대로.
GRADE_KO = {'VER': '검증 등급', 'CAND': '후보 등급', 'OBS': '관찰 등급'}
def lean_call(event, ret1, v, mc_pct, cyc_gap, ep_first, sent_p):
    """expect: '+' = 22거래일 뒤 양수 기대 / '-' = 음수 기대 / '' = 기울기 없음"""
    if not event:
        return {'stance': 'NONE', 'label': '무사건 — 판정 없음', 'grade': '', 'expect': '',
                'why': '사건 문턱(±2%/3일 ±5%) 미달. 칸별 계기는 상황 파악용.', 'plain': ''}
    if ret1 < 0:
        if v is not None and v >= 28:
            hi = v >= 35
            tone = ''; tone_p = ''
            if sent_p is not None:
                if sent_p <= 20:
                    tone = f' · 톤 침울(감성p {round(sent_p)}) 동반 = 항복 확인(50단계 관찰: 97%, 독립 3에피소드)'
                    tone_p = ' 뉴스 분위기도 침울해 항복 신호가 겹칩니다(이 경우 과거 97%, 다만 독립 사례는 3묶음뿐).'
                else:
                    tone = f' · 톤 멀쩡(감성p {round(sent_p)}) = 항복 미확인(50단계 관찰: 60%)'
                    tone_p = ' 뉴스 분위기는 아직 멀쩡해 항복 확인이 덜 됐습니다(이 경우 과거 60%).'
            return {'stance': 'BOUNCE', 'label': '반등 우세', 'grade': 'VER', 'expect': '+',
                    'why': (f"VER #001: VIX {v:.1f} ≥28 하락 사건 — 1개월 반등 재측정 {'86%(VIX 35+ 구간, n=28)' if hi else '68%(VIX 28~35 구간, n=50)'}"
                            f" · VIX≥28 전체 74%(n=78, 49단계 — 원 문구 84~94%는 과대)"
                            + (' · 에피소드 첫날(직전 20거래일 내 VIX≥28 없음)은 67% = 기준선 수준 — 즉시 매수 금지' if ep_first else ' · 에피소드 진행 중(첫날 아님)')
                            + tone),
                    'plain': (f"공포지수 {v:.0f}에서 나온 하락입니다. 과거 이 구간에서는 한 달 뒤 오른 비율이 {'86' if hi else '68'}%였습니다(공포지수 28 이상 전체로는 74%)."
                              + (' 다만 공포 국면에 막 들어선 첫날은 67%로 평소와 비슷해 서두를 이유가 없습니다.' if ep_first else '')
                              + tone_p)}
        if v is not None and mc_pct is not None and mc_pct >= 80:
            return {'stance': 'BEAR_LEAN', 'label': '약세 기울기', 'grade': 'CAND', 'expect': '-',
                    'why': (f"P1(후보 등급, 2026-11-26 승인): VIX {v:.1f} <28 하락 + MOVE×커브 결합백분위 {mc_pct} ≥80 — 1개월 양수율 <50% 주장."
                            " 홀드아웃 1차 합격(대상 5건 중 채점 3건 전부 음수: −6.7·−7.5·−7.6%), 2차 시험 진행 중."
                            " 한계: 1차 표본이 단일 에피소드(2026-10~11 AI 디레이팅)에 몰림"),
                    'plain': (f"공포지수는 낮은데({v:.0f}) 채권시장 스트레스가 상위권({mc_pct})인 상태에서 나온 하락입니다. 이 조합은 한 달 뒤가 약했습니다."
                              " 미리 등록해 둔 규칙이 실전 첫 시험을 통과했습니다(채점된 3번 모두 한 달 뒤 하락)."
                              " 한 차례 더 시험 중이고, 지금까지 사례가 한 시기에 몰려 있다는 한계가 있습니다.")}
        if v is not None and mc_pct is not None and mc_pct <= 20:
            return {'stance': 'SAFE_LEAN', 'label': '회복 기울기', 'grade': 'OBS', 'expect': '+',
                    'why': f"P1 안전 쪽 주장(관찰 등급 — 홀드아웃 미채점): VIX {v:.1f} <28 하락 + 결합백분위 {mc_pct} ≤20 — 1개월 양수율 ≥70% 주장",
                    'plain': f"공포지수도 낮고({v:.0f}) 채권시장도 평온한({mc_pct}) 상태의 하락입니다. 이 조합은 한 달 뒤 회복이 우세했습니다. 실전 채점 전이라 참고용입니다."}
        return {'stance': 'NO_CALL', 'label': '판정 불가 — 계기 중립', 'grade': '', 'expect': '',
                'why': f"하락 사건이나 VIX {v if v else '결측'} <28(#001 적용 밖)이고 결합백분위 {mc_pct}가 P1 양쪽 문턱(≥80·≤20) 사이 — 어느 등급 자산도 방향을 주장하지 않음.",
                'plain': '공포지수가 낮은 상태의 하락이고 채권 게이지도 중간이라, 계기가 어느 쪽도 가리키지 않습니다.'}
    if cyc_gap is not None and cyc_gap > 0.25:
        return {'stance': 'FADE_LEAN', 'label': '되돌림 기울기', 'grade': 'OBS', 'expect': '-',
                'why': (f"관찰 등급: 긴축기(Y2−EFFR {cyc_gap:+.2f} > +0.25) 상승 사건 — 긴축 국면의 한 달 뒤 기준선은 양수 40%(−1.61%), 완화기 72%(+2.38%)(카드11, 2022 표본 의존)."
                        " 무촉매 급등이면 카드18 fake 44%. 판정급 아님 — 추격 금지 쪽 참고"),
                'plain': "시장이 추가 금리 인상을 가격에 넣고 있는 시기에 나온 급등입니다. 이런 국면에서는 한 달 뒤 오른 비율이 40%로 낮았습니다. 참고용 기울기이며, 추격 매수를 서두르지 말라는 뜻입니다."}
    if cyc_gap is not None:
        return {'stance': 'HOLD_LEAN', 'label': '지속 기울기', 'grade': 'OBS', 'expect': '+',
                'why': f"관찰 등급: 완화·종점기(Y2−EFFR {cyc_gap:+.2f} ≤ +0.25) 상승 사건 — 이 국면의 한 달 뒤 기준선은 양수 72%(+2.38%)(카드11). 판정급 아님",
                'plain': "금리 인상이 끝났거나 인하기에 나온 급등입니다. 이런 국면에서는 한 달 뒤 72%가 올랐습니다. 참고용 기울기입니다."}
    return {'stance': 'NO_ASSET', 'label': '상승 사건 — 기울기 없음', 'grade': '', 'expect': '',
            'why': '사이클 게이지 결측 — 상승 사건의 기울기를 낼 수 없음.', 'plain': '상승 쪽 큰 변동인데 금리 사이클 계기가 비어 있어 기울기를 내지 못했습니다.'}

# ==== 기울기 성적판 — 국면 단위 (2026-12-05 사용자 승인) ====
# 같은 기울기의 사건이 20거래일 안에 이어지면 한 국면. 국면 성적 = 첫 사건의 22거래일 뒤 부호(lean_hit).
# '실전' 국면 = 첫 사건이 당시 화면에 표시된 것(소급 표식 없음). 소급 국면은 따로 세고 실전 성적에 넣지 않는다.
LEAN_EP_GAP = 20
def lean_board(led_rows, nd_sorted):
    pos = {d0: k for k, d0 in enumerate(nd_sorted)}
    by = {}
    for r_ in sorted((r_ for r_ in led_rows if r_.get('card') in ('AUTO', 'SYNTH_R2') and r_.get('lean')), key=lambda r_: r_.get('date', '')):
        p_ = r_['lean'].split('|')
        if len(p_) < 3 or p_[2] not in ('+', '-'): continue
        by.setdefault(p_[0], []).append((r_['date'], p_, r_.get('lean_hit') or ''))
    board = {}
    for st_, L_ in by.items():
        eps = []
        for d0, p_, h_ in L_:
            if eps and d0 in pos and eps[-1]['last'] in pos and pos[d0] - pos[eps[-1]['last']] <= LEAN_EP_GAP:
                eps[-1]['n'] += 1; eps[-1]['last'] = d0
            else:
                eps.append({'first': d0, 'last': d0, 'n': 1, 'retro': (len(p_) > 3 and p_[3] == '소급'), 'hit': h_})
        real = [e_ for e_ in eps if not e_['retro']]; retro = [e_ for e_ in eps if e_['retro']]
        board[st_] = {'grade': L_[-1][1][1], 'events': len(L_), 'episodes': len(eps),
                      'real_eps': len(real), 'real_scored': sum(1 for e_ in real if e_['hit'] in ('Y', 'N')), 'real_hits': sum(1 for e_ in real if e_['hit'] == 'Y'),
                      'retro_eps': len(retro), 'retro_scored': sum(1 for e_ in retro if e_['hit'] in ('Y', 'N')), 'retro_hits': sum(1 for e_ in retro if e_['hit'] == 'Y'),
                      'eps': eps}
    return board
def lean_record(b_):
    """화면 병기용 한 줄. 실전과 소급을 섞지 않는다."""
    if not b_: return '실전 기록 없음(첫 사례)'
    t_ = f"실전 {b_['real_eps']}국면 · 채점 {b_['real_scored']} · 적중 {b_['real_hits']}" if b_['real_eps'] else '실전 국면 없음'
    if b_['retro_eps']: t_ += f" (별도: 소급 {b_['retro_eps']}국면 · 채점 {b_['retro_scored']} · 적중 {b_['retro_hits']})"
    return t_
def lean_exit(b_):
    """관찰 등급 퇴출선(등록 2026-12-05): 실전 국면 채점 8개 중 적중 2개 이하, 또는 첫 5개 전패 → 헤드라인에서 내린다."""
    return bool(b_) and ((b_['real_scored'] >= 5 and b_['real_hits'] == 0) or (b_['real_scored'] >= 8 and b_['real_hits'] <= 2))

# ==== 발효 중인 기울기와 상태 (55단계·원장 #094, 2026-12-08 사용자 승인) ====
# 사건의 기울기는 사건일 포함 22거래일 동안 '발효'로 본다. 날마다 발효 목록으로 상태를 4분류(침묵 / +만 / -만 / 충돌)해 화면에 한 줄로 보인다.
# 과거 성적은 55단계 표본 내(2020-01~2026-06) 수치 — 검증이 아니라 참고값. 문턱·등급은 기존 그대로.
# 종합 기울기(SYNTH_R2, 관찰 등급) = 발효 중 최고 등급(VER>CAND>OBS)의 방향, 같은 등급이 양쪽이면 최신. 헤드라인에 올리지 않고 대장에 적립만 한다.
LEAN_LIVE = 22
LEAN_GW = {'VER': 3, 'CAND': 2, 'OBS': 1}
LEAN_STATE_KO = {'침묵': '살아 있는 기울기 없음', '+만': '상승 쪽만', '-만': '하락 쪽만', '충돌': '엇갈림'}
LEAN_BASE = {'침묵': (74, 65, 17), '+만': (74, 68, 19), '-만': (26, 50, 12), '충돌': (58, 64, 14)}  # (모든 날 양수율, 상태 첫날 양수율, 국면 수) · 평소 66%
def lean_state(led_rows, nd_sorted, asof_d):
    pos = {d0: k for k, d0 in enumerate(nd_sorted)}; t_ = pos.get(asof_d)
    fo = []
    if t_ is not None:
        for r_ in sorted((r_ for r_ in led_rows if r_.get('card') == 'AUTO' and r_.get('lean')), key=lambda r_: r_.get('date', '')):
            p_ = r_['lean'].split('|'); j_ = pos.get(r_.get('date', ''))
            if len(p_) < 3 or p_[2] not in ('+', '-') or j_ is None or not (0 <= t_ - j_ < LEAN_LIVE): continue
            e_ = j_ + LEAN_LIVE - 1   # 발효 마지막 거래일의 위치
            fo.append({'date': r_['date'], 'stance': p_[0], 'grade': p_[1], 'expect': p_[2],
                       'until': nd_sorted[e_] if e_ < len(nd_sorted) else add_trading_days(nd_sorted[-1], e_ - (len(nd_sorted) - 1))})
    def _judge(L_):
        if not L_: return '침묵', ''
        sg_ = {x['expect'] for x in L_}
        top_ = max(LEAN_GW.get(x['grade'], 0) for x in L_)
        return ('충돌' if len(sg_) == 2 else ('+만' if '+' in sg_ else '-만')), [x for x in L_ if LEAN_GW.get(x['grade'], 0) == top_][-1]['expect']
    st_, r2_ = _judge(fo)
    nxt = None
    for k_ in range(1, LEAN_LIVE + 1):   # 새 사건이 없다고 가정할 때 상태가 처음 바뀌는 날
        f_ = add_trading_days(asof_d, k_)
        s2_, q2_ = _judge([x for x in fo if x['until'] >= f_])
        if s2_ != st_:
            nxt = {'date': f_, 'state': s2_, 'state_ko': LEAN_STATE_KO[s2_], 'r2': q2_, 'base_all': LEAN_BASE[s2_][0]}; break
    b_ = LEAN_BASE[st_]
    return {'asof': asof_d, 'state': st_, 'state_ko': LEAN_STATE_KO[st_], 'r2': r2_, 'in_force': fo,
            'base': {'all': b_[0], 'run': b_[1], 'runs': b_[2], 'norm': 66}, 'next': nxt}

# 에피소드 첫날 = 직전 20거래일 안에 VIX≥28 종가가 없었던 날(49단계 병합 규칙). 종전 '전일 VIX<28' 정의는 같은 국면 안의 재돌파도 첫날로 셌음.
ep_first = not any((vix.get(d0) or 0) >= 28 for d0 in dates[max(0, i-20):i])
monthly = lean_call(event, ret1, v, mc_pct, cyc_gap, ep_first, sent_p)
try:
    _lb0 = lean_board(load_csv(f'{D}/forward_count_ledger.csv'), sorted(ndx))
    if monthly.get('grade'):
        _b0 = _lb0.get(monthly['stance'])
        monthly['record'] = lean_record(_b0)
        monthly['lean_rec'] = f"{monthly['stance']}|{monthly['grade']}|{monthly['expect']}"
        if monthly['grade'] == 'OBS' and lean_exit(_b0):
            note(f"기울기 강등: {monthly['stance']} — 실전 {_b0['real_scored']}국면 중 적중 {_b0['real_hits']}")
            monthly['lean_rec'] += '|강등'   # 기록·채점은 계속(회복 여부를 보려고). 화면 헤드라인에서만 내린다
            monthly = {**monthly, 'stance': 'NO_CALL', 'label': '판정 불가 — 참고 기울기만', 'grade': '', 'expect': '', 'demoted_from': monthly['stance'],
                       'why': f"관찰 등급 '{monthly['label']}'은 실전 성적 미달로 헤드라인에서 내림(퇴출선: 8국면 중 적중 2 이하 또는 첫 5국면 전패 — 현재 {_b0['real_scored']}국면 중 {_b0['real_hits']}). 원문: " + monthly['why'],
                       'plain': f"이 상황에 쓰던 참고 기울기('{monthly['label']}')는 실전에서 {_b0['real_scored']}번 중 {_b0['real_hits']}번만 맞아 화면 전망에서 내렸습니다. 기록과 채점은 계속합니다."}
except Exception as e:
    note(f'기울기 성적판 실패: {e}')

# ==== 사건일 정직한 종합 (47단계: 검증 계기 → 3축 서술. 판정 아님·판독 보조) ====
if event:
    try:
        _mv_abs = ys['move'][move_d] if (move_d and ys.get('move')) else None
        danger = []
        if _mv_abs is not None and _mv_abs >= 120: danger.append(f'채권 발작(MOVE {_mv_abs:.0f})')
        if standoff is not None and str(standoff).startswith('ON'): danger.append('재정 대치 스위치 ON')
        if mc_pct is not None and (v is None or v < 28) and mc_pct >= 90: danger.append(f'저변동 하방 게이지 {mc_pct}')
        if jcot_pct is not None and jpy5 is not None and jcot_pct <= 10 and jpy5 <= -3: danger.append('엔 캐리 청산 진행')
        if c20_hold: danger.append(f'빅테크 실적 임박({len(earn7)}건) — 매수 보류 조건')
        rec = []
        if v is not None and v >= 28: rec.append(f'VIX {v:.0f} 항복 국면(#001 재측정 74~86%)')
        if c19_all: rec.append('카드19 3중 일치(2개월 +16.3%/91%)')
        if c19_cap and earn7 == [] and not c19_all: rec.append('청정 항복(실적 무·P14형 +5.0%/81%)')
        if ret1 < 0 and _mv_abs is not None and _mv_abs < 120 and (mv_lv or 0) < 80: rec.append(f'채권 무발작(MOVE {_mv_abs:.0f}) — 시스템 위험 아님')
        if cu22v is not None and cu22v <= -3: rec.append(f'구리/금 {cu22v}% 재가격 완료')
        if cyc_gap is not None and cyc_gap <= 0.25: rec.append(f'완화 사이클(Y2−EFFR {cyc_gap:+.2f})')
        if kink_v is not None and standoff is not None and str(standoff).startswith('ON') and kink_v >= 0.2: rec.append(f'킹크 {kink_v:+.2f} 공포 절정(P12 +8.1%/95%)')
        if ret1 < 0:
            if c19_all: stance = '판정급 매수 국면(카드19) — P13 카운트 대상.'
            elif v is not None and v >= 28: stance = '반등 우세(#001, 검증 등급) — 단 에피소드 첫날이면 즉시 매수 금지.'
            elif monthly.get('stance') == 'BEAR_LEAN': stance = '약세 기울기(P1 후보 등급) — 한 달 뒤 약세 쪽. 경고의 소화를 확인하기 전 관망.'
            elif danger: stance = '경계 우세 — 위 경고의 소화를 확인하기 전 관망.'
            elif len(rec) >= 2: stance = '회복 여지 우세 — 단 판정급 신호 미달, 확신 매수는 아님.'
            elif rec: stance = '약한 회복 여지 — 관망.'
            else: stance = '판독 근거 부족 — 관망.'
        else:
            stance = f"{monthly.get('label')}({GRADE_KO.get(monthly.get('grade'), '등급 없음')}) — 원인 미상이면 카드18(무촉매 fake 44%·추격 금지) 우선, 실적·정책발이면 해당 칸 문법."
        monthly['synth'] = ('하락 연쇄 경고: ' + ('없음 — 공포에 동조할 근거 없음' if not danger else f'{len(danger)}건 ({", ".join(danger)})')
                            + ' / 회복 근거: ' + (', '.join(rec) if rec else '없음')
                            + (f' / 문맥: FOMC {fomc_flag}' if fomc_flag else '')
                            + (f', 뉴스 톤 백분위 {round(sent_p)}' if sent_p is not None else '')
                            + ' → 종합: ' + stance)
    except Exception as e:
        note(f'종합 서술 실패: {e}')

# ============ 5. 출력·채점·푸시 ============
# ==== VER 국면 감시 일정표 (2026-11-08 추가 — 52·53단계 관찰. 판정 아님, 매일 표시) ====
try:
    _vd = [d0 for d0 in dates[max(0, i-22):i+1] if (vix.get(d0) or 0) >= 28]
    if _vd:
        _entry = _vd[0]; _k = dates.index(_entry); _nday = i - _k
        _peak = max((vix.get(d0) or 0) for d0 in dates[_k:i+1])
        _chg = 100 * (ndx[today] / ndx[_entry] - 1)
        _led = load_csv(f'{D}/forward_count_ledger.csv')
        _cps = []
        for r_ in _led:
            if r_.get('card') != 'AUTO' or r_.get('date', '') < dates[max(0, i-30)]: continue
            _j = idx.get(r_['date'])
            if r_.get('fwd10'):
                _cp10 = f"완료 {float(r_['fwd10']):+.1f}%"
            else:
                _cp10 = dates[_j + 10][5:] if (_j is not None and _j + 10 < len(dates)) else '미도래'
            _cps.append(f"{r_['date'][5:]}→10일 {_cp10}·만기 {r_.get('fwd22_due', '')[5:]}")
        _tone = ('침울→항복 확인' if (sent_p is not None and sent_p <= 20) else ('멀쩡→미확정(50단계: 60%/+1.8)' if sent_p is not None else '결측'))
        _miss = [n_ for n_, ok_ in (('소음 폭발', c19_noise), ('항복(−5%)', c19_cap), ('톤 침울', c19_sent)) if not ok_]
        watch = (f"VER 진입 후 {_nday}일차·{'국면 지속' if (v or 0) >= 28 else f'현재 VIX {v} — 28 아래'}(진입 {_entry[5:]}, VIX 피크 {_peak:.0f}{' → #072 확진 도달' if _peak >= 35 else ' → 35 미도달'}) · 진입가 대비 {_chg:+.1f}% · "
                 f"톤 {sent_p and round(sent_p)} {_tone} · T9 {t9_v} · 체크포인트/만기: {'; '.join(_cps) if _cps else '없음'} · "
                 f"카드19 결손: {', '.join(_miss) if _miss else '없음(3중 일치)'} · 7일 내 빅테크 실적: {earn7 if earn7 else '없음'}"
                 f" · 52단계 지도: 첫 진입 후 f22 60%·f44 70%, 급락형은 10일차 전부 음수 후 두 달 회복(n=4) — 관찰")
        monthly['watch'] = watch
        monthly['synth'] = ((monthly.get('synth') or '') + (' ▸ ' if monthly.get('synth') else '') + '[VER 감시] ' + watch)
except Exception as e:
    note(f'VER 감시 일정표 실패: {e}')

status = {
 'updated_utc': datetime.utcnow().isoformat() + 'Z', 'date': today,
 'ndx': ndx[today], 'ret1_pct': round(ret1, 2), 'cum3_pct': round(cum3, 2),
 'event': event, 'vix': v, 'monthly': monthly, 'panels': panels, 'collect_log': log,
 'event_cards': [],
 'intraday_low_pct': lo_pct, 'dip_recovered': dip_recovered,
}
with open(f'{D}/status.json', 'w', encoding='utf-8') as f:
    json.dump(status, f, ensure_ascii=False, indent=1)

sc_path = f'{D}/daily_scorecard.csv'
sc = load_csv(sc_path)
if not any(r['date'] == today for r in sc):
    sc.append({'date': today, 'ret1': round(ret1, 2), 'cum3': round(cum3, 2), 'event': int(event),
               'vix': v, 'vix_1y_pct': v1y, 'smh_gap': sg, 'nsp': np_, 'svr_rel': sr,
               'pc': pc.get(pc_last), 'dealer_net': dn, 'y2_chg1': y2c1, 'dxy_chg1': dxc1,
               'move': move_d and ys['move'][move_d], 'epu_pct': epu_pct,
               'gex_b': dix_last and round(dix_last[2] / 1e9, 1), 'drawdown60': drawdown,
               'move_curve_pct': mc_pct,
               'wood': prox_wood if 'prox_wood' in dir() else '', 'fire': prox_fire if 'prox_fire' in dir() else '',
               'jpy5': jpy5, 'jcot_pct': jcot_pct,
               'vxn': vxn_v, 'vxn_gap': vxn_gap, 't9': t9_v, 'vix_term': vterm_v, 'smh_ret': smh_ret, 'lo_pct': lo_pct})
    sc.sort(key=lambda r: r['date'])  # 정정 12호: 백필 행 날짜순
    save_csv(sc_path, sc, list(sc[-1].keys()))

# ==== 대장 자동 채점기 (매일 실행 — 만기 도래분 fwd22 자동 기입) ====
try:
    led_p = f'{D}/forward_count_ledger.csv'
    led = load_csv(led_p)
    nd_sorted = sorted(ndx); nd_pos = {d0: i for i, d0 in enumerate(nd_sorted)}
    changed = False
    for row_ in led:
        ev_d = row_.get('date', ''); i0 = nd_pos.get(ev_d)
        if row_.get('card') in ('AUTO', 'CALL') and i0 is not None and not row_.get('fwd10') and i0 + 10 < len(nd_sorted):  # 10일 체크포인트 자동 기입(2026-11-08 추가)
            row_['fwd10'] = round(100 * (ndx[nd_sorted[i0 + 10]] / ndx[nd_sorted[i0]] - 1), 2); changed = True
            note(f"10일 체크포인트: {ev_d} fwd10 {row_['fwd10']:+.2f}%")
        if row_.get('fwd22_actual'): continue
        if row_.get('card') in ('P8_OBS20', 'P9a_G', 'P9c_CARRY'): continue  # 오류 수정(2026-11-11): P9a(66일 최대낙폭)·P9c(fwd66)는 아래 전용 채점 — 종전엔 여기서 22일 값이 먼저 들어가 전용 채점이 건너뛰어짐
        if i0 is not None and i0 + 22 < len(nd_sorted):
            f22v = round(100 * (ndx[nd_sorted[i0 + 22]] / ndx[nd_sorted[i0]] - 1), 2)
            row_['fwd22_actual'] = f22v; changed = True
            if row_.get('card') in ('P12_KINK', 'P13_TRIPLE', 'P14_CAPCLEAN'):  # 등록 판정 = fwd22 양수 — 종전엔 pass가 기입되지 않음
                row_['pass'] = 'Y' if f22v > 0 else 'N'
            note(f'대장 채점: {ev_d} fwd22 {f22v:+.2f}%')
    for row_ in led:  # 기울기 채점(2026-11-26): lean = 'stance|등급|기대부호[|소급]' → fwd22 부호와 대조
        _ln = (row_.get('lean') or '').split('|')
        if len(_ln) >= 3 and _ln[2] in ('+', '-') and row_.get('fwd22_actual') not in (None, '') and not row_.get('lean_hit'):
            row_['lean_hit'] = 'Y' if ((float(row_['fwd22_actual']) > 0) == (_ln[2] == '+')) else 'N'; changed = True
            note(f"기울기 채점: {row_.get('date')} {_ln[0]} → {row_['lean_hit']}")
    if changed:
        save_csv(led_p, led, list(led[0].keys()))
except Exception as e:
    note(f'대장 채점 실패: {e}')

# ==== P8 OBS-20 2단 순차 판정 (사전등록 2026-08-09 — 산식 동결) ====
# m1 만기(+22거래일): CYC(Y2-EFFR)로 국면 분류 + 셀 판정 행 생성
# m2 만기(+44거래일): 22~44일 수익 자동 채점 (긴축 랠리→열위 / 긴축 하락→반등 / 완화→우호)
try:
    led_p = f'{D}/forward_count_ledger.csv'
    led = load_csv(led_p)
    nd_sorted = sorted(ndx); nd_pos = {d0: i for i, d0 in enumerate(nd_sorted)}
    tre = {r['Date']: float(r['Y2']) for r in load_csv(f'{D}/treasury.csv') if r.get('Y2')}
    efr = {r['Date']: float(r['Close']) for r in load_csv(f'{D}/ext/effr.csv')}
    def _asof2(s, d0, back=12):
        yy0, mm0, dd0 = map(int, d0.split('-')); t0 = date(yy0, mm0, dd0)
        for b in range(back):
            k = (t0 - timedelta(days=b)).isoformat()
            if k in s: return s[k]
        return None
    changed = False
    for ev_d in sorted({r['date'] for r in led if r.get('card') != 'P8_OBS20'}):
        i0 = nd_pos.get(ev_d)
        if i0 is None: continue
        if any(r.get('card') == 'P8_OBS20' and r.get('date') == ev_d for r in led): continue
        if i0 + 22 < len(nd_sorted):
            m1v = 100 * (ndx[nd_sorted[i0 + 22]] / ndx[nd_sorted[i0]] - 1)
            y2v = _asof2(tre, ev_d); efv = _asof2(efr, ev_d)
            if y2v is None or efv is None: continue
            cycv = y2v - efv
            if cycv > 0.25:
                verdict = ('긴축∩랠리 → 2개월째 열위 예측' if m1v > 0 else '긴축∩하락소화 → 2개월째 반등 예측')
            else:
                verdict = '완화기 → 2개월째 우호 예측 (분류 불문)'
            yy0, mm0, dd0 = map(int, ev_d.split('-'))
            led.append({'date': ev_d, 'event_ret': '', 'domain': 'B칸 태깅분만 카운트(그 외 참고)',
                        'card': 'P8_OBS20', 'reading': f'm1 {m1v:+.2f}% · CYC {cycv:+.2f}',
                        'verdict': verdict,
                        'fwd22_due': add_trading_days(ev_d, 44),
                        'fwd22_actual': '', 'pass': ''})
            note(f'P8 OBS-20 분류: {ev_d} m1 {m1v:+.2f}% CYC {cycv:+.2f}')
            changed = True
    for r in led:
        if r.get('card') != 'P8_OBS20' or r.get('fwd22_actual'): continue
        i0 = nd_pos.get(r.get('date', ''))
        if i0 is not None and i0 + 44 < len(nd_sorted):
            m2v = round(100 * (ndx[nd_sorted[i0 + 44]] / ndx[nd_sorted[i0 + 22]] - 1), 2)
            r['fwd22_actual'] = m2v
            want_neg = ('열위' in r.get('verdict', ''))
            r['pass'] = 'Y' if ((m2v < 0) == want_neg) else 'N'
            note(f'P8 OBS-20 채점: {r.get("date")} m2 {m2v:+.2f}% {r["pass"]}')
            changed = True
    if changed:
        save_csv(led_p, led, ['date', 'event_ret', 'domain', 'card', 'reading', 'verdict', 'fwd22_due', 'fwd22_actual', 'pass'])
except Exception as e:
    note(f'P8 처리 실패: {e}')

# ==== P9 자동 적립·채점 (사전등록 2026-08-12 — 산식 동결) ====
# P9a: 굳은 장작(60일 중 40일+ 장작≥3) 위의 불씨≥3 → 적립, 66일 내 최대낙폭 ≥15% 채점
# P9c: JPY5 ≤ −3% AND VIX ≥ 25 → 적립, fwd66 양수 채점
try:
    led_p = f'{D}/forward_count_ledger.csv'
    led = load_csv(led_p)
    nd_sorted = sorted(ndx); nd_pos = {d0: i for i, d0 in enumerate(nd_sorted)}
    changed = False
    def _recent(card, days_):
        yy0, mm0, dd0 = map(int, today.split('-'))
        cut = (date(yy0, mm0, dd0) - timedelta(days=days_)).isoformat()
        return any(r.get('card') == card and r.get('date', '') >= cut for r in led)
    # P9a 적립
    try:
        sc_rows = [r for r in load_csv(f'{D}/daily_scorecard.csv') if r.get('date', '') <= today]  # 정정 12호 as-of
        hist = [r for r in sc_rows if r.get('wood') not in (None, '', 'None')][-60:]
        if len(hist) >= 60:
            wd_days = sum(1 for r in hist if float(r['wood']) >= 3)
            cur_fire = float(hist[-1]['fire']) if hist[-1].get('fire') not in ('', None) else 0
            if wd_days >= 40 and cur_fire >= 3 and not _recent('P9a_G', 56):
                yy0, mm0, dd0 = map(int, today.split('-'))
                led.append({'date': today, 'event_ret': '', 'domain': 'D칸 상시(P9a)', 'card': 'P9a_G',
                            'reading': f'장작지속 {wd_days}/60 · 불씨 {cur_fire:.0f}/6',
                            'verdict': '66일 내 최대낙폭 ≥15% 예측 (합격선: 첫 5건 중 2+)',
                            'fwd22_due': add_trading_days(today, 66),
                            'fwd22_actual': '', 'pass': ''})
                note(f'P9a 적립: 장작 {wd_days}/60 불씨 {cur_fire:.0f}')
                changed = True
    except Exception as e:
        note(f'P9a 적립 실패: {e}')
    # P12 적립 (재정 킹크 — 대치 스위치 ON & 킹크 점등)
    if kink_v is not None and standoff is not None and str(standoff).startswith('ON') and kink_v >= 0.2 and not _recent('P12_KINK', 56):
        yy0, mm0, dd0 = map(int, today.split('-'))
        led.append({'date': today, 'event_ret': '', 'domain': 'F칸 상시(P12)', 'card': 'P12_KINK',
                    'reading': f'킹크 {kink_v:+.2f}pp · 대치 {standoff}',
                    'verdict': 'fwd22 양수 예측 — 공포 가격 절정 (합격선: 첫 4에피소드 중 3+)',
                    'fwd22_due': add_trading_days(today, 22),
                    'fwd22_actual': '', 'pass': ''})
        note(f'P12 적립: 킹크 {kink_v:+.2f}')
        changed = True
    # P13 적립 (카드19 — 소음·톤·항복 3중 일치, 등록 2026-08-27)
    if c19_all and not _recent('P13_TRIPLE', 20):
        yy0, mm0, dd0 = map(int, today.split('-'))
        led.append({'date': today, 'event_ret': '', 'domain': '전칸 상시(P13)', 'card': 'P13_TRIPLE',
                    'reading': f'폭발 EPU {epu_lv and round(epu_lv)}/{epu_dp and round(epu_dp)} · MOVE {mv_lv and round(mv_lv)}/{mv_dp and round(mv_dp)} · mom22 {mom22:+.1f}% · 감성p {sent_p and round(sent_p)}',
                    'verdict': 'fwd22 양수 예측 — 3중 일치 매수 (합격선: 첫 4에피소드 중 3+)',
                    'fwd22_due': add_trading_days(today, 22),
                    'fwd22_actual': '', 'pass': ''})
        note(f'P13 적립: {c19_str}')
        changed = True
    # P14 적립 (카드20 — 항복 진입 × 실적 청정, 등록 2026-08-29)
    if cap_entry and earn7 == [] and not _recent('P14_CAPCLEAN', 20):
        yy0, mm0, dd0 = map(int, today.split('-'))
        led.append({'date': today, 'event_ret': '', 'domain': '전칸 상시(P14)', 'card': 'P14_CAPCLEAN',
                    'reading': f'항복 진입 mom22 {mom22:+.1f}% · 7일 내 빅테크 실적 0건',
                    'verdict': 'fwd22 양수 예측 — 실적 청정 항복 매수 (합격선: 첫 5건 중 4+)',
                    'fwd22_due': add_trading_days(today, 22),
                    'fwd22_actual': '', 'pass': ''})
        note(f'P14 적립: 항복 청정 {mom22:+.1f}%')
        changed = True
    # P9c 적립
    if jpy5 is not None and v is not None and jpy5 <= -3 and v >= 25 and not _recent('P9c_CARRY', 56):
        yy0, mm0, dd0 = map(int, today.split('-'))
        led.append({'date': today, 'event_ret': '', 'domain': 'D칸 상시(P9c)', 'card': 'P9c_CARRY',
                    'reading': f'JPY5 {jpy5:+.2f}% · VIX {v:.1f}',
                    'verdict': 'fwd66 양수 예측 — 캐리 항복 매수 (합격선: 첫 8건 중 6+)',
                    'fwd22_due': add_trading_days(today, 66),
                    'fwd22_actual': '', 'pass': ''})
        note(f'P9c 적립: JPY5 {jpy5:+.2f} VIX {v:.1f}')
        changed = True
    # 채점 (66거래일 만기)
    for r in led:
        if r.get('card') not in ('P9a_G', 'P9c_CARRY', 'P12_KINK') or r.get('fwd22_actual'): continue
        i0 = nd_pos.get(r.get('date', ''))
        if i0 is None or i0 + 66 >= len(nd_sorted): continue
        if r['card'] in ('P9c_CARRY', 'P12_KINK'):
            _h = 22 if r['card'] == 'P12_KINK' else 66
            if i0 + _h >= len(nd_sorted): continue
            f66v = round(100 * (ndx[nd_sorted[i0 + _h]] / ndx[nd_sorted[i0]] - 1), 2)
            r['fwd22_actual'] = f66v; r['pass'] = 'Y' if f66v > 0 else 'N'
        else:
            wvals = [ndx[nd_sorted[j]] for j in range(i0, i0 + 67)]
            peak = wvals[0]; mdd_v = 0.0
            for x in wvals:
                peak = max(peak, x); mdd_v = min(mdd_v, 100 * (x / peak - 1))
            r['fwd22_actual'] = round(mdd_v, 2); r['pass'] = 'Y' if mdd_v <= -15 else 'N'
        note(f"{r['card']} 채점: {r['date']} → {r['fwd22_actual']} {r['pass']}")
        changed = True
    if changed:
        save_csv(led_p, led, ['date', 'event_ret', 'domain', 'card', 'reading', 'verdict', 'fwd22_due', 'fwd22_actual', 'pass'])
except Exception as e:
    note(f'P9 처리 실패: {e}')

msg = None
if event:
    # ==== 사전등록 카드 판독 (preregistration_20260808.md — 산식 동결) ====
    cards = []
    try:
        def _pctile_of(series_dict, x, since='2015-01-01'):
            vals = [v for k, v in series_dict.items() if k >= since]
            return round(100 * sum(1 for v in vals if v <= x) / max(len(vals), 1)) if vals else None
        exd = lambda nm: {r['Date']: float(r['Close']) for r in load_csv(f'{D}/ext/{nm}.csv')}
        mvf = exd('move_full'); y10h = exd('y10_hist'); y3h = exd('y3m_hist'); v9 = exd('vix9d')
        cpf = exd('copper'); gdf = exd('gold')
        def _asof(s, d0, back=28):  # MOVE 등 지연 게시 원천 대비 소급 4주
            y_, m_, dd_ = map(int, d0.split('-')); t_ = date(y_, m_, dd_)
            for b in range(back):
                k = (t_ - timedelta(days=b)).isoformat()
                if k in s: return s[k]
            return None
        M_ = _asof(mvf, today); C_ = (y10h.get(today) or _asof(y10h, today))
        C3 = _asof(y3h, today); T9v = None
        v9v = _asof(v9, today)
        if v9v and v: T9v = v9v / v
        curve_v = (C_ - C3) if (C_ is not None and C3 is not None) else None
        mp = _pctile_of(mvf, M_) if M_ else None
        cp2 = _pctile_of({k: y10h[k] - y3h[k] for k in y10h if k in y3h}, curve_v) if curve_v is not None else None
        t9p = _pctile_of({k: v9[k] / vix[k] for k in v9 if k in vix and vix[k]}, T9v) if T9v else None
        vp = _pctile_of(vix, v) if v else None
        cg_ = {k: cpf[k] / gdf[k] for k in cpf if k in gdf}
        a_ = _asof(cg_, today); yy_, mm_, dd2 = map(int, today.split('-'))
        b_ = _asof(cg_, (date(yy_, mm_, dd2) - timedelta(days=30)).isoformat())
        cu22 = round(100 * (a_ / b_ - 1), 2) if (a_ and b_) else None
        cu22p = _pctile_of({k: 0 for k in []}, 0) if cu22 is None else None
        L1v = min(vp, epu_pct) if (vp is not None and epu_pct is not None) else None
        L1p_v = (L1v - min(mp, cp2)) if (L1v is not None and mp is not None and cp2 is not None) else None
        L3v = (min(mp, cp2) - t9p) if (mp is not None and cp2 is not None and t9p is not None) else None
        # v0.5 확장: L4·L6·R2·종합점수 (카드집 v1.8 전면 구현)
        skf = exd('skew'); sk_ = _asof(skf, today)
        skp = _pctile_of(skf, sk_) if sk_ else None
        L4v = min(mp, skp) if (mp is not None and skp is not None) else None
        r10 = exd('real10y'); ef_ = exd('effr')
        y10t = _asof(y10h, today); r10t = _asof(r10, today)
        bei_t = (y10t - r10t) if (y10t is not None and r10t is not None) else None
        y10p7 = _asof(y10h, (date(yy_, mm_, dd2) - timedelta(days=7)).isoformat())
        r10p7 = _asof(r10, (date(yy_, mm_, dd2) - timedelta(days=7)).isoformat())
        bei5 = round(bei_t - (y10p7 - r10p7), 3) if (bei_t is not None and y10p7 is not None and r10p7 is not None) else None
        # 오류 수정(2026-11-11): 종전 '4캘린더일 전' 대비(2~4거래일치) → 재무부 원천 당일 변화(전 관측일 대비)
        _y10d = chg_of(y10, today, 1)
        y10c1 = round(abs(_y10d), 3) if _y10d is not None else None
        L6_ok = (bei5 is not None and bei5 >= 0.05) or (y10c1 is not None and y10c1 >= 0.08)
        # R2: 사이클 게이지 + 로테이션 감별
        y2t = None
        try:
            trec = load_csv(f'{D}/treasury.csv')
            y2t = float([r_ for r_ in trec if r_.get('Y2')][-1]['Y2'])
        except Exception: pass
        eft = _asof(ef_, today)
        cyc = round(y2t - eft, 2) if (y2t is not None and eft is not None) else None
        qqe = exd('qqqe'); qq = exd('qqq')
        qgap = None
        try:
            prevd = dates[i-1]  # 오류 수정(2026-11-11): 전 거래일(종전 '4캘린더일 전' = 2~4거래일치)
            qgap = round(100 * (_asof(qqe, today) / _asof(qqe, prevd) - 1) - 100 * (_asof(qq, today) / _asof(qq, prevd) - 1), 2)
        except Exception: pass
        rot = (qgap is not None and qgap > 1) and (sg is not None and sg < 0)
        score = None
        if all(x is not None for x in [L1v, t9p, mp, cp2]):
            score = L1v + t9p - min(mp, cp2)
        # 카드 문안 — 칸별 조건부 시나리오 (태깅 전 병렬 표시)
        cards = [
            f"[상시] L2' 결합백분위 {mc_pct} → {'위험' if (mc_pct or 0) >= 80 else ('안전' if (mc_pct or 99) <= 20 else '중립')} (저VIX 하락 전용)",
            f"[전칸] L1 항복점수 min(VIX백분위 {vp}, EPU백분위 {epu_pct}) = {L1v} → {'항복(반등 우세)' if (L1v or 0) >= 80 else '미달'} | L1' {L1p_v} | 종합회복점수 {score}",
            f"[IF A칸·매파] L3 = min(MOVE {mp}, 커브 {cp2}) − T9 {t9p} = {L3v} → {'위험(회복 열위)' if (L3v or -99) > 30 else '중립·회복 여지'} ※매파 상승이면 R1(되돌림 우세)",
            f"[IF A칸·비둘기] L6 채권재가격: BEI5 {bei5}pp·|Y10c1| {y10c1}pp → {'재가격 실재(지속 우세)' if L6_ok else '무반응 말잔치(fake 경계)'}",
            f"[IF B1·물가둔화] R2: Y2−EFFR {cyc} → {'종점·인하기(지속 우세)' if (cyc is not None and cyc <= 0.25) else '긴축기(fake 경계)'} | 로테이션(QQQE_gap {qgap}·smh_gap {sg}) → {'⚠fake 감별 발동' if rot else '정상'}",
            f"[IF B2·침체공포] L3 부호 반전 주의: 채권 스트레스=가격 완료=반등 신호 (L3값 {L3v} 역독)",
            f"[IF F칸·정책] L5 구리/금 22일 {cu22}% → {'재가격 완료(반등 우세)' if (cu22 is not None and cu22 < -3) else ('미완(정체 경계)' if (cu22 is not None and cu22 > 3) else '중립')}",
            f"[IF A칸 공통] L4 = min(MOVE {mp}, SKEW백분위 {skp}) = {L4v} (2023~ 약화 — 참고)",
            f"[IF E칸·실적] 카드14: BEI커브 {bei_curve_v}pp → {'역전=강경고(1개월 15%)' if (bei_curve_v is not None and bei_curve_v <= 0) else '정상=우호'} | 시즌 첫 사건만 정보(후속은 소음) | 긴축기 실적 랠리 fake",
            f"[IF F칸·관세] 카드15: RF 실적(과거 1년 내 타격→전면구제 ≤7일) 보유 시 타격 매수(+12.4%/100%), 무실적 관망 — 세션 수동 판독(P11)",
            f"[IF F칸·재정] 카드16: 대치형=시한부 매수(킹크 {kink_v}pp 병독) / 부양형=규모·확정·금리소화 3게이지",
            f"[IF G칸·무촉매 상승] 카드18: 뉴스 없는 급등이면 fake 우세(44%) — 추격 금지, 되돌림은 1개월 종결",
            f"[전칸] 카드20 실적 필터: 7일 내 빅테크 실적 {len(earn7) if earn7 is not None else '?'}건 → {'항복 매수 보류(리스크 이벤트 대기)' if c20_hold else ('청정 — 항복 매수 문법 유효' if (earn7 == [] and c19_cap) else '해당 없음(항복 아님)')}",
            f"[문맥] 오늘은 FOMC {fomc_flag} — A칸(연준) 문법 우선 적용, 채권 무발작(MOVE<발작권)이면 과거 회복 우세(46단계 관찰)" if fomc_flag else "[문맥] FOMC 주간 아님",
            f"[전칸] 카드19 3중 일치: {c19_str} → {'매수 국면(2개월 +16.3%/91%, P13)' if c19_all else '미충족 — 관망'}",
            f"[체크포인트] 10거래일 뒤 사건일 종가 대비 음수면 fake 분류 확정 (대장 자동 채점)",
        ]
        led_p = f'{D}/forward_count_ledger.csv'
        led = load_csv(led_p)
        if not any(r.get('date') == today and r.get('card') == 'AUTO' for r in led):  # 오류 수정(2026-11-10): 같은 날짜의 CALL(세션 예측) 행이 AUTO 행 생성을 막던 충돌
            led.append({'date': today, 'event_ret': round(ret1, 2), 'domain': ('사각지대' if (v or 99) < 28 and ret1 < 0 else ('하락' if ret1 < 0 else '상승')),
                        'card': 'AUTO', 'reading': ' | '.join(cards), 'verdict': '태깅·만기 대기',
                        'lean': monthly.get('lean_rec') or f"{monthly.get('stance')}|{monthly.get('grade', '')}|{monthly.get('expect', '')}",
                        'fwd22_due': add_trading_days(today, 22), 'fwd22_actual': '', 'pass': ''})
            save_csv(led_p, led, ['date', 'event_ret', 'domain', 'card', 'reading', 'verdict', 'fwd22_due', 'fwd22_actual', 'pass'])
        note('사전등록 카드 판독·대장 기입 완료')
    except Exception as e:
        note(f'카드 판독 실패: {e}')
    hot = [f"{p['title']}: " + ', '.join(f"{g['name']}={g['val']}" for g in panels[k]['g'] if g['state'] in ('warn', 'hot'))
           for k, p in panels.items() if any(g['state'] in ('warn', 'hot') for g in p['g'])]
    msg = '\n'.join([f"[사건] {today} NDX {ret1:+.2f}% (3일 {cum3:+.2f}%)",
                     f"1개월 기울기: {monthly['label']}{(' [' + GRADE_KO[monthly['grade']] + ']') if monthly.get('grade') else ''} — {monthly['why']}",
                     '경계 계기: ' + ('; '.join(hot) if hot else '전 계기 중립 (무전조형)'),
                     '── 사전등록 카드 판독 ──'] + cards +
                    ['다음: 세션 열어 루프 A 태깅 (원인 확정은 리서치로)'])
    with open(f'{D}/briefing_{today}.md', 'w', encoding='utf-8') as f:
        f.write(msg)
    # status.json에 카드 반영 (재기록)
    try:
        status['event_cards'] = cards
        with open(f'{D}/status.json', 'w', encoding='utf-8') as f:
            json.dump(status, f, ensure_ascii=False, indent=1)
    except Exception as e:
        note(f'status 카드 재기록 실패: {e}')
elif v is not None and v >= 35:
    msg = f"[확진] {today} VIX {v} ≥35 — 10일 내 사건 사실상 확정(#072)"
elif v1y is not None and v1y >= 90:
    msg = f"[국면] {today} VIX 1년 백분위 {v1y} — 상대 공포 국면(#083)"

# 신선도 감시(2026-11-03): 처리일이 실행 시각(ET) 기준 전 영업일보다 뒤지면 지연 경고
try:
    _etd = date.fromisoformat(ET_TODAY); _exp = _etd - timedelta(days=1)
    while not is_trading_day(_exp): _exp -= timedelta(days=1)
    if today < _exp.isoformat() and BACKLOG == 0:
        _lag = f"[지연] 처리일 {today} < 기대 {_exp.isoformat()} — 원천 미게시(NDX FRED {max(r['Date'] for r in ndx_rows)})"
        note(_lag)
        if msg is None: msg = _lag
except Exception as e:
    note(f'신선도 감시 실패: {e}')
# ==== 원천 신선도 감시 (2026-12-05) — 재무부 주소 소멸(12/1~12/3)이 이틀 넘게 눈에 띄지 않았던 사고의 재발 방지 ====
# 각 원천의 마지막 날짜가 시장 최신 거래일보다 '허용 거래일 수'를 넘겨 뒤처지면 지연으로 표시하고, 새로 지연된 원천은 1회 알린다.
STALE = []
try:
    if BACKLOG == 0 and today == dates[-1]:
        _SRC = [('VIX', 'vix.csv', 'Date', 0), ('SMH', 'smh_daily.csv', 'Date', 0), ('MOVE', 'move.csv', 'Date', 1), ('달러지수', 'dxy.csv', 'Date', 0),
                ('유가', 'wti.csv', 'Date', 0), ('재무부 금리', 'treasury.csv', 'Date', 1), ('EPU', 'epu.csv', 'Date', 2), ('DIX', 'dix.csv', 'Date', 1),
                ('풋콜 비율', 'equity_pc_bydate.csv', 'date', 1), ('공매도 비율', 'svr_megacap.csv', 'date', 1), ('COT', 'cot_tff_nq_lev.csv', 'report_date', 10),
                ('10년물(FRED)', 'ext/y10_full.csv', 'Date', 2), ('기준금리(EFFR)', 'ext/effr.csv', 'Date', 3), ('VIX9D', 'ext/vix9d.csv', 'Date', 1),
                ('VXN', 'ext/vxn.csv', 'Date', 1), ('기대인플레 5년', 'ext/bei5y.csv', 'Date', 2), ('하이일드 스프레드', 'ext/hy_oas.csv', 'Date', 3),
                ('뉴스 감성', 'ext/sf_sentiment.csv', 'Date', 8), ('뉴스 톤(GDELT)', 'ext45/gdelt_tone.csv', 'Date', 3)]
        for _nm, _fp, _col, _allow in _SRC:
            _rr = _load_csv_raw(f'{D}/{_fp}')
            _last = max(((r_.get(_col) or '')[:10] for r_ in _rr), default='')
            _lagd = sum(1 for d0 in dates if d0 > _last) if _last else 999
            if _lagd > _allow: STALE.append({'name': _nm, 'last': _last, 'lag': _lagd, 'allow': _allow})
        _hp = f'{D}/source_health.json'
        try: _prev = set(json.load(open(_hp, encoding='utf-8')).get('stale', []))
        except Exception: _prev = set()
        _now = {x['name'] for x in STALE}
        _newly = [x for x in STALE if x['name'] not in _prev]
        with open(_hp, 'w', encoding='utf-8') as f:
            json.dump({'date': today, 'stale': sorted(_now), 'detail': STALE}, f, ensure_ascii=False, indent=1)
        if STALE: note('원천 지연: ' + ', '.join(f"{x['name']}(마지막 {x['last'][5:] or '없음'}, {x['lag']}거래일 뒤처짐)" for x in STALE))
        if _newly:
            _sm = '[원천 지연] ' + ', '.join(f"{x['name']} 마지막 {x['last'] or '없음'}" for x in _newly) + ' — 수집 주소·형식 변경 여부 확인'
            msg = (msg + '\n' + _sm) if msg else _sm
except Exception as e:
    note(f'원천 신선도 감시 실패: {e}')
# ==== 원천 보충·불일치 알림 (2026-12-24 도입, 12-25 개정) — 새로 생긴 (계열, 날짜)만 1회 알린다 ====
try:
    if SRC_MISMATCH: note('원천 불일치: ' + ', '.join(f"{x['name']} {x['date'][5:]} {x['p_src']} {x['primary']} ≠ {x['s_src']} {x['secondary']}" for x in SRC_MISMATCH))
    if (SRC_FILLED or SRC_MISMATCH) and BACKLOG == 0:
        _fp = f'{D}/source_fill.json'
        try: _pj = json.load(open(_fp, encoding='utf-8'))
        except Exception: _pj = {}
        _pf = _pj.get('filled', []); _pm = _pj.get('mismatch', [])
        _nf = [x for x in SRC_FILLED if (x['sym'], x['date']) not in {(y.get('sym'), y.get('date')) for y in _pf}]
        _nm = [x for x in SRC_MISMATCH if (x['name'], x['date']) not in {(y.get('name'), y.get('date')) for y in _pm}]
        if _nf:
            _fm = '[원천 보충] 본원천 공백을 제2 원천으로 임시 보충: ' + ', '.join(f"{x['sym']} {x['date'][5:]} {x['val']}({x['src']})" for x in _nf)
            msg = (msg + '\n' + _fm) if msg else _fm
        if _nm:
            _mm = '[원천 불일치] ' + ', '.join(f"{x['name']} {x['date'][5:]} {x['p_src']} {x['primary']} ≠ {x['s_src']} {x['secondary']}" for x in _nm) + ' — 어느 쪽이 맞는지 확인 필요'
            msg = (msg + '\n' + _mm) if msg else _mm
        if _nf or _nm:
            with open(_fp, 'w', encoding='utf-8') as f:
                json.dump({'filled': _pf + [dict(x, noted=today) for x in _nf], 'mismatch': _pm + [dict(x, noted=today) for x in _nm]}, f, ensure_ascii=False, indent=1)
except Exception as e:
    note(f'원천 보충·불일치 알림 실패: {e}')
# ==== 태깅 대기 알림 (2026-12-23 사용자 승인) — 사건 원인 칸이 세션이 열릴 때까지 비어 있던 공백(빗나감 장부 M-011·M-013)의 재발 방지 ====
# 처리일보다 앞선 사건의 원인 칸이 아직 '태깅·만기 대기'면 처리일마다 1회 알린다(당일 사건은 [사건] 푸시가 이미 알린다). 판정·채점에는 관여하지 않는다.
TAG_PENDING = []
try:
    TAG_PENDING = sorted(r_.get('date') or '' for r_ in load_csv(f'{D}/forward_count_ledger.csv')
                         if r_.get('card') == 'AUTO' and (r_.get('verdict') or '').strip() == '태깅·만기 대기')
    if BACKLOG == 0 and today == dates[-1]:
        _old = [d0 for d0 in TAG_PENDING if d0 < today]
        _tp = f'{D}/tag_pending.json'
        try: _al = json.load(open(_tp, encoding='utf-8')).get('alerted', '')
        except Exception: _al = ''
        if _old and _al != today:
            _wait = sum(1 for d0 in dates if d0 > _old[0])
            _tm = (f"[태깅 대기] 원인 미기입 사건 {len(_old)}건: " + ', '.join(f"{int(d0[5:7])}/{int(d0[8:10])}" for d0 in _old)
                   + f" — 가장 오래된 건 {_wait}거래일째. 세션을 열어 원인 조사 필요")
            msg = (msg + '\n' + _tm) if msg else _tm
            note(_tm); _al = today
        with open(_tp, 'w', encoding='utf-8') as f:
            json.dump({'date': today, 'pending': TAG_PENDING, 'alerted': _al}, f, ensure_ascii=False, indent=1)
except Exception as e:
    note(f'태깅 대기 감시 실패: {e}')
# ==== 종합 기울기(SYNTH_R2) 적립 — 호출이 바뀌는 날에만 한 행 (2026-12-08 사용자 승인: 관찰 등급, 헤드라인 아님) ====
try:
    _lp = f'{D}/forward_count_ledger.csv'; _led = load_csv(_lp); _nds = sorted(ndx); _ch = False
    def _synth_row(d0, st0, retro):
        _fo = ' · '.join(f"{x['date'][5:]} {x['stance']}({x['grade']},{x['expect']})" for x in st0['in_force'])
        return {'date': d0, 'event_ret': '', 'domain': '종합 기울기(등급 우선)', 'card': 'SYNTH_R2',
                'reading': f"상태 {st0['state']} · 발효: {_fo}",
                'verdict': '관찰 등급 · 적립 전용(헤드라인 아님) — 발효 중 최고 등급의 방향(55단계 R2, 원장 #094). 같은 호출이 이어지는 구간의 첫날만 기록'
                           + (' · 소급(당시 미표시)' if retro else ''),
                'fwd22_due': add_trading_days(d0, 22), 'fwd22_actual': '', 'pass': '', 'fwd10': '',
                'lean': f"SYNTH_R2|OBS|{st0['r2']}" + ('|소급' if retro else ''), 'lean_hit': ''}
    _have = {r_.get('date') for r_ in _led if r_.get('card') == 'SYNTH_R2'}
    if not _have:   # 최초 1회: 홀드아웃 시작(2026-07-28)부터 직전 거래일까지의 구간 첫날을 '소급' 표식으로 채운다
        _pv = ''
        for d0 in [x for x in _nds if '2026-07-28' <= x < today]:
            _s0 = lean_state(_led, _nds, d0)
            if _s0['r2'] and _s0['r2'] != _pv:
                _led.append(_synth_row(d0, _s0, True)); _ch = True; note(f"종합 기울기 소급 적립: {d0} {_s0['r2']} (상태 {_s0['state']})")
            _pv = _s0['r2']
    _st = lean_state(_led, _nds, today); _sp = lean_state(_led, _nds, dates[i-1]) if i > 0 else {'r2': ''}
    if _st['r2'] and _st['r2'] != _sp['r2'] and today not in _have:
        _led.append(_synth_row(today, _st, False)); _ch = True; note(f"종합 기울기 적립: {today} {_st['r2']} (상태 {_st['state']})")
    if _ch: save_csv(_lp, _led, list(_led[0].keys()))
except Exception as e:
    note(f'종합 기울기 적립 실패: {e}')
# 최종 status 재기록: 대장 갱신(오늘 사건 행·채점)이 반영된 성적판과 원천 지연 목록을 싣는다
try:
    status['lean_board'] = lean_board(load_csv(f'{D}/forward_count_ledger.csv'), sorted(ndx))
    status['stale_sources'] = STALE
    status['tag_pending'] = TAG_PENDING
    status['filled_sources'] = SRC_FILLED
    status['source_mismatch'] = SRC_MISMATCH
    status['lean_state'] = lean_state(load_csv(f'{D}/forward_count_ledger.csv'), sorted(ndx), today)
    status['collect_log'] = log
    with open(f'{D}/status.json', 'w', encoding='utf-8') as f:
        json.dump(status, f, ensure_ascii=False, indent=1)
except Exception as e:
    note(f'status 최종 재기록 실패: {e}')
if msg and NTFY:
    try:
        req = urllib.request.Request(f'https://ntfy.sh/{NTFY}', data=msg.encode('utf-8'),
                                     headers={'Title': 'NDX watch', 'Priority': 'high' if event else 'default'})
        urllib.request.urlopen(req, timeout=15)
        note('ntfy 푸시 발송')
    except Exception as e:
        note(f'ntfy 실패: {e}')

note(f"완료: {today} ret {ret1:+.2f}% event={event} 판정={monthly['label']}")
if BACKLOG:
    print(f'::backlog {BACKLOG}'); sys.exit(10)  # 정정 12호: 잔여 미처리일 → 재실행 신호
