# modules/manage/kis_rankings.py
"""[6-9] 투자자 순매수 · 업종 등락 순위 — 한투 모드판(화면 전용). 토스 모드판은 toss_rankings.

[원천 — 2026-12-05 실측]
 · 외국인·기관 장중 = 국내기관_외국인 매매종목가집계(FHPTJ04400000). 증권사 직원이 장중에 입력한 수치의
   누계(외국인 09:30·11:20·13:20·14:30, 기관 10:00·11:20·13:20·14:30, ±10분)라 **추정치**다. 12-04 마지막
   가집계와 확정치가 크게 달랐다(SK하이닉스 외국인 −2,992억 vs −7,875억, 확정 상위 15와 겹침 코스피 7~10 ·
   코스닥 2~5). 그래서 장중에만 쓰고 표 제목에 '가집계'를 단다. 시장 '0000'(전체)은 코스피만 주므로
   코스피(0001)·코스닥(1001)을 따로 받아(각 30행) 합친다 — 각 시장 상위 30을 합치면 통합 상위 30이 정확하다.
 · 확정 순위(개인 포함) = 한투에도 KRX Open API 에도 투자자별 '순위'는 없다(KRX 원천 '종목별투자자별'은
   전용망·FTP 로 받는 유료 분배상품이고, data.krx.co.kr 스크래핑은 약관 위반으로 폐기했다).
   그래서 후보(가집계 8목록 + 거래대금 상위 30×2, ETF·ETN 제외)를 종목별 투자자 조회(FHKST01010900)로
   확인해 순위를 매긴다. 12-04 실측: 거래대금 상위 300×2 를 정답으로 두면 개인·외국인·기관 순매수·순매도
   여섯 순위 모두 상위 15 중 14~15개가 맞고 1~5위는 순서까지 같았다(후보 약 190종목, 조회 약 15초).
   종목별 조회는 '당일 데이터는 장 종료 후 제공'(한투 문서)이고 KRX 확정은 18시경이라, 거래일 18시 전에는
   직전 거래일 행을 쓴다(_SETTLED_HOUR). 18시 값도 최종은 아니다 — 12-28 실측에서 18:01 값이 20:02 까지 그대로다가
   20:12 에 189종목 중 185종목이 바뀌었고(상위 15 겹침 13~15) 다음 날 아침까지 같았다. 12-29 에는 20:10 과
   20:15 두 번 바뀌고 20:40 까지 같았다. 그래서 20:20(_FINAL_HM) 전의 오늘 값에는 '확정' 대신 '잠정'을 단다.
   [2026-12-11] 그 시간에는 '오늘' 후보를 '직전 거래일' 확정치로 매기게 되어 직전 거래일의 큰 종목을 놓쳤다
   (실측: 12-10 개인 순매수 1위·외국인 순매수 3·4위 누락, 상위 15 겹침 11~14). 그래서 직전 거래일 KRX 거래대금
   상위 100×2(_PREV_TOP_N)를 후보에 더한다. 처음엔 50×2 였는데, 12-11 한 번·12-17 장중 두 번의 실측
   (tools/kis_rank_probe.py recall)에서 50×2 는 매번 상위 15 중 두 종목 이상을 놓쳤고(순위별 13~15개),
   100×2 는 세 번 모두 여섯 순위 15/15 였다. 1~5위 순서는 둘 다 정답과 같았다. 후보는 약 50종목 는다.
 · 시장 전체 합계 = 시장별 투자자매매동향(일별)(FHPTJ04040000). 순위와 달리 후보와 상관없는 시장 전체 값이다.
   12-29 코스피는 개인 +5,237억 · 외국인 −4,180억 · 기관 −879억으로 토스 앱(5,238 · −4,162 · −898)과 거의 같았다.
 · 업종 = 한투 업종 일봉(FHKUP03500100)을 업종마다 두 번(한 번에 50행인데 3개월에 64행이 든다). 네 기간을
   한 표에 두는 것은 기간 하나로는 꾸준히 오른 업종과 급락 뒤 반등한 업종이 구분되지 않아서다(12-24 1개월 순위로
   나란한 코스피 기계·장비 +23.5%, 의료·정밀기기 +22.8% 가 3개월은 −30.4%, +13.8%). 업종 목록과
   구성 종목은 한투 종목 마스터의 지수업종 대·중분류(소분류는 전부 비어 있다) = KRX 업종지수 분류다.
   업종 구분별 전체시세(FHPUP02140000)는 코스닥에서 호출마다 다른 100행이 섞여 와 쓰지 않는다.

[화면 전용이다 — 판단에 넣지 않는다] toss_rankings 와 같다. 투자자 순위는 과거를 못 받아 검증할 수 없고,
 업종은 매매 판단의 DART 업종(KSIC 11차)과 다른 분류다.
"""
import concurrent.futures
import logging
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta

from rich import box
from rich.prompt import Prompt
from rich.table import Table

import api
import config
from core import constants
from modules import krx_openapi
from modules.manage.toss_rankings import (_LABEL_WIDTH, _dict_rows, _label, _mark, _my_codes, _num, _progress,
                                          _rate, _won, print_investor_table, print_market_flows)

logger = logging.getLogger(__name__)

_FI_URL = "/uapi/domestic-stock/v1/quotations/foreign-institution-total"
_MF_URL = "/uapi/domestic-stock/v1/quotations/inquire-investor-daily-by-market"
_VR_URL = "/uapi/domestic-stock/v1/quotations/volume-rank"
_MARKETS = ("0001", "1001")            # 코스피 · 코스닥
_SETTLED_HOUR = 18                     # 이 시각부터 오늘 종목별 투자자 행으로 순위를 매긴다
_FINAL_HM = (20, 20)                   # 이 시각 전의 오늘 행은 아직 바뀐다 — '확정' 대신 '잠정'으로 적는다
_PREV_TOP_N = 100                      # 직전 거래일 행을 쓸 때 더하는 그날 거래대금 상위(시장마다, KRX)
#  가집계: (FID_ETC_CLS_CODE, 금액 필드, 첫 입력 + 10분 — 그 전에는 오늘 입력이 없을 수 있다, 입력 시각)
_ESTIMATE = {"frgn": ("1", "frgn_ntby_tr_pbmn", (9, 40), "09:30·11:20·13:20·14:30"),
             "orgn": ("2", "orgn_ntby_tr_pbmn", (10, 10), "10:00·11:20·13:20·14:30")}
_INVESTORS = (("frgn", "외국인"), ("orgn", "기관"), ("prsn", "개인"))
_DURATIONS = (("1", "1일", 1), ("2", "1주", 5), ("3", "1개월", 21), ("4", "3개월", 63))
_INDICES = (("0001", "코스피 지수"), ("1001", "코스닥 지수"))   # 업종 순위의 기준 줄
_PAGE_ROWS = 50                        # 업종 일봉 한 번에 오는 행 수(실측)


def _get(url, tr_id, params, action):
    """한투 GET 한 번. 실패면 None.

    초당 한도(EGW00201)는 두 겹으로 받는다(12-05 실측):
     · 보통은 http 계층이 백오프로 다시 묻는다(retries>0). retries=0 이면 첫 거부에 '최종 실패' 경고가 찍힌다.
     · 업종 일봉(inquire-daily-indexchartprice)은 http 계층이 실패를 그대로 돌려준다(폴백 유도용 예외) —
       api/indices.py 처럼 여기서 0.5초 쉬고 다시 묻는다. 안 하면 3개월 조회에서 업종 9~12개가 빠졌다.
    """
    res = None
    for attempt in range(3):
        res = api.call_api(url, "domestic", "quotations", action, params=params, tr_id=tr_id, retries=2)
        if isinstance(res, dict) and res.get('rt_cd') == '0':
            return res
        if not (isinstance(res, dict) and res.get('msg_cd') == 'EGW00201') or attempt == 2:
            break
        time.sleep(0.5)
    logger.debug(f"[한투 순위] {tr_id} 실패: {res.get('msg_cd') if isinstance(res, dict) else res} "
                 f"{res.get('msg1') if isinstance(res, dict) else ''}")
    return None


def _mmdd(d):
    return f"{d[4:6]}-{d[6:8]}"


# ---------------------------------------------------------------------------
# 투자자 순위
# ---------------------------------------------------------------------------
def _estimate(etc, field, sort):
    """가집계 한 목록 — 코스피·코스닥을 합쳐 금액순 [(코드, 원, 이름)]. 한 시장이라도 못 받으면 None."""
    rows = []
    for iscd in _MARKETS:
        res = _get(_FI_URL, "FHPTJ04400000",
                   {"FID_COND_MRKT_DIV_CODE": "V", "FID_COND_SCR_DIV_CODE": "16449", "FID_INPUT_ISCD": iscd,
                    "FID_DIV_CLS_CODE": "1", "FID_RANK_SORT_CLS_CODE": sort, "FID_ETC_CLS_CODE": etc},
                   "foreign_institution_total")
        out = _dict_rows(res.get('output')) if res else None
        if out is None:
            return None
        rows += out
    picked = []
    for r in rows:
        code, amt = str(r.get('mksc_shrn_iscd') or '').strip(), _num(r.get(field))
        #  순매수 목록 꼬리에 0·음수가 섞여도 '순매수'로 찍지 않는다(순매도도 같다).
        if code and amt is not None and (amt > 0 if sort == "0" else amt < 0):
            picked.append((code, amt * 1e6, str(r.get('hts_kor_isnm') or '').strip()))   # 백만원 → 원
    picked.sort(key=lambda x: x[1], reverse=(sort == "0"))
    return picked


def _trading_value_top():
    """거래대금 상위(코스피·코스닥 각 30, ETF·ETN 제외) [(코드, 이름)]와 못 받은 시장 수 — 후보 보강용."""
    out, failed = [], 0
    for iscd in _MARKETS:
        res = _get(_VR_URL, "FHPST01710000",
                   {"FID_COND_MRKT_DIV_CODE": "J", "FID_COND_SCR_DIV_CODE": "20171", "FID_INPUT_ISCD": iscd,
                    "FID_DIV_CLS_CODE": "0", "FID_BLNG_CLS_CODE": "3", "FID_TRGT_CLS_CODE": "111111111",
                    "FID_TRGT_EXLS_CLS_CODE": "0000001100", "FID_INPUT_PRICE_1": "", "FID_INPUT_PRICE_2": "",
                    "FID_VOL_CNT": "", "FID_INPUT_DATE_1": ""}, "volume_rank")
        rows = _dict_rows(res.get('output')) if res else None
        if rows is None:
            failed += 1
            continue
        out += [(str(r.get('mksc_shrn_iscd') or '').strip(), str(r.get('hts_kor_isnm') or '').strip())
                for r in rows]
    return [x for x in out if x[0]], failed


def _settled_rows(codes, skip_today, today, advance):
    """({코드: 확정 행}, 기준일, 조회 실패 수). 기준일은 받은 행 중 가장 최근 날짜 하나 — 날짜가 섞인 순위는 만들지 않는다."""
    picked, failed = {}, 0
    #  하나씩 물으면 263종목에 40초가 걸렸다(12-28 장중). 초당 한도와 자동매매 우선은 http 계층이 지킨다.
    with concurrent.futures.ThreadPoolExecutor(max_workers=config.analysis_max_workers()) as ex:
        for c, rows in zip(codes, ex.map(api.get_investor_trend, codes)):
            advance()
            if rows is None:
                failed += 1
                continue
            row = next((r for r in rows if isinstance(r, dict) and r.get('stck_bsop_date')
                        and not (skip_today and str(r['stck_bsop_date']) >= today)), None)
            if row is not None:
                picked[c] = row
    if not picked:
        return {}, None, failed
    base = max(str(r['stck_bsop_date']) for r in picked.values())
    return {c: r for c, r in picked.items() if str(r['stck_bsop_date']) == base}, base, failed


def _market_flows(now, trading_today):
    """코스피·코스닥 시장 전체 순매수 [(시장, 기준, {투자자: 원})]. 못 받은 시장은 기준이 None."""
    today, hm, out = now.strftime("%Y%m%d"), (now.hour, now.minute), []
    for iscd, market, label in (("0001", "KSP", "코스피"), ("1001", "KSQ", "코스닥")):
        res = _get(_MF_URL, "FHPTJ04040000",
                   {"FID_COND_MRKT_DIV_CODE": "U", "FID_INPUT_ISCD": iscd, "FID_INPUT_DATE_1": today,
                    "FID_INPUT_ISCD_1": market, "FID_INPUT_DATE_2": today, "FID_INPUT_ISCD_2": iscd},
                   "index_investor")
        basis, flow = None, {}
        for r in (_dict_rows(res.get('output')) if res else None) or []:
            date = str(r.get('stck_bsop_date') or '')
            vals = {name: _num(r.get(f"{fld}_ntby_tr_pbmn")) for fld, name in _INVESTORS}
            #  개장 전의 오늘 행과 아직 집계가 없는 행(빈칸·모두 0)은 건너뛴다.
            if (date == today and hm < (9, 0)) or None in vals.values() or not any(vals.values()):
                continue
            live = trading_today and date == today
            state = "장중" if live and hm < (15, 30) else ("잠정" if live and hm < _FINAL_HM else "확정")
            basis, flow = f"{_mmdd(date)} {state}", {n: v * 1e6 for n, v in vals.items()}     # 백만원 → 원
            break
        out.append((label, basis, flow))
    return out


def _settled_rank(rows, fld, count):
    """확정 행에서 한 투자자의 (순매수 [(코드, 원)], 순매도 [(코드, 원 절댓값)])."""
    vals = [(c, _num(r.get(f"{fld}_ntby_tr_pbmn"))) for c, r in rows.items()]
    vals = [(c, v * 1e6) for c, v in vals if v is not None]
    buys = sorted((x for x in vals if x[1] > 0), key=lambda x: -x[1])[:count]
    sells = sorted((x for x in vals if x[1] < 0), key=lambda x: x[1])[:count]
    return buys, [(c, -v) for c, v in sells]


def show_investor_rankings(count=15, now=None):
    """외국인·기관·개인 순매수/순매도 상위. 장중 외국인·기관은 가집계, 그 밖은 후보 종목의 확정치."""
    now = now or datetime.now()
    today = now.strftime("%Y%m%d")
    trading_today = not api.is_holiday_on(today)
    skip_today = trading_today and now.hour < _SETTLED_HOUR
    live = {fld: trading_today and (now.hour, now.minute) >= start and now.hour < _SETTLED_HOUR
            for fld, (_, _, start, _) in _ESTIMATE.items()}

    config.console.print("\n[bold cyan][투자자별 순매수·순매도 상위] (한투 · KRX 정규장)[/bold cyan]")
    config.console.print("[dim]장중 외국인·기관은 증권사 가집계(추정치)이고, 확정 순위는 가집계·거래대금 상위 "
                         "종목을 하나씩 확인해 매긴 것이라 전 종목 순위가 아닙니다.[/dim]")
    config.console.print(f"[dim]확정치(개인 포함)는 장 종료 후 집계라 거래일 {_SETTLED_HOUR}시 전에는 "
                         f"직전 거래일 값입니다. 표 제목의 날짜가 기준일입니다.[/dim]\n")

    with _progress() as progress:
        task = progress.add_task("[cyan]가집계·거래대금 순위 조회 중...[/cyan]", total=7)
        flows = _market_flows(now, trading_today)
        progress.advance(task)
        est = {}
        for fld, (etc, field, _, _) in _ESTIMATE.items():
            for sort in ("0", "1"):
                est[(fld, sort)] = _estimate(etc, field, sort)
                progress.advance(task)
        vr, vr_failed = _trading_value_top()
        #  직전 거래일 행으로 매길 때는 그날의 큰 종목도 후보에 넣는다(오늘 후보만으로는 그날 상위를 놓친다).
        prev_top = None
        if skip_today:
            prev_top = krx_openapi.top_by_value(api.last_trading_day(now - timedelta(days=1)), _PREV_TOP_N)
        progress.advance(task)

        names, candidates = {}, []
        for lst in est.values():
            for code, _, name in lst or []:
                names.setdefault(code, name)
                candidates.append(code)
        for code, name in vr + (prev_top or []):
            names.setdefault(code, name)
            candidates.append(code)
        candidates = list(dict.fromkeys(candidates))
        if not candidates:
            config.console.print("[red]가집계도 거래대금 순위도 받지 못했습니다 — '순위 없음'이 아닙니다.[/red]")
            return False

        progress.update(task, total=6 + len(candidates) + 1,
                        description=f"[cyan]종목별 투자자 확정치 조회 중 ({len(candidates)}종목)...[/cyan]")
        rows, base, failed = _settled_rows(candidates, skip_today, today, lambda: progress.advance(task))
        watch, held = _my_codes()
        progress.advance(task)

    print_market_flows(flows)
    provisional = trading_today and base == today and (now.hour, now.minute) < _FINAL_HM
    for fld, label in _INVESTORS:
        if live.get(fld):
            _, _, _, times = _ESTIMATE[fld]
            buys, sells = est[(fld, "0")], est[(fld, "1")]
            if buys is None or sells is None:
                config.console.print(f"[red]{label}: 가집계를 받지 못했습니다 — '순위 없음'이 아닙니다.[/red]\n")
                continue
            if not buys and not sells:
                config.console.print(f"[yellow]{label}: 아직 입력된 가집계가 없습니다(입력 {times}).[/yellow]\n")
                continue
            print_investor_table(f"{label} · {_mmdd(today)} 가집계 (장중 추정 · 입력 {times})",
                                 [(c, a) for c, a, _ in buys[:count]], [(c, -a) for c, a, _ in sells[:count]],
                                 names, watch, held)
            continue
        if base is None:
            config.console.print(f"[red]{label}: 확정치를 받지 못했습니다 — '순위 없음'이 아닙니다.[/red]\n")
            continue
        buys, sells = _settled_rank(rows, fld, count)
        print_investor_table(f"{label} · {_mmdd(base)} {'잠정' if provisional else '확정'} (후보 {len(rows)}종목 안의 순위)",
                             buys, sells, names, watch, held)

    #  가집계가 아직 없는 09:40 전에도 세 표 모두 직전 거래일 값이다 — 가집계 여부와 상관없이 알린다.
    if skip_today and base:
        config.console.print(f"[yellow]지금은 {_SETTLED_HOUR}시 전이라 확정 표(개인 포함)는 오늘 값이 아니라 "
                             f"직전 거래일({_mmdd(base)}) 값입니다.[/yellow]")
    if failed:
        config.console.print(f"[yellow]{failed}종목은 투자자 확정치를 받지 못해 순위에서 빠졌습니다.[/yellow]")
    if vr_failed:
        config.console.print(f"[yellow]거래대금 상위를 {vr_failed}개 시장에서 받지 못해 후보가 줄었습니다.[/yellow]")
    if skip_today and prev_top is None:
        config.console.print("[yellow]직전 거래일 거래대금 상위(KRX)를 받지 못해 후보가 줄었습니다 — "
                             "확정 표가 그날 상위 종목을 놓칠 수 있습니다.[/yellow]")
    return True


# ---------------------------------------------------------------------------
# 업종 순위
# ---------------------------------------------------------------------------
def _master_members():
    """한투 종목 마스터 → ({업종코드: [(코드, 이름, 시총억)]}, {업종코드: '대'|'중'}, {중분류: 대분류(최빈)},
    업종 코드가 없는 주권 수). 주권(ST)만 센다. 마스터를 못 읽으면 빈 dict."""
    from modules import analysis
    members, depth, parents, unclassified = defaultdict(list), {}, defaultdict(Counter), 0
    for market in ("KOSPI", "KOSDAQ"):
        for s in analysis._get_master_stock_list(market):
            if s.get('grp') != 'ST':
                continue
            lcls = s.get('lcls') if s.get('lcls') not in (None, '', '0000') else None
            mcls = s.get('mcls') if s.get('mcls') not in (None, '', '0000') else None
            item = (s['code'], s['name'], s.get('marcap_eok'))
            if lcls:
                members[lcls].append(item)
                depth.setdefault(lcls, '대')
            if mcls:
                members[mcls].append(item)
                depth.setdefault(mcls, '중')
                if lcls:
                    parents[mcls][lcls] += 1
            if not lcls and not mcls:
                unclassified += 1
    parent = {m: c.most_common(1)[0][0] for m, c in parents.items()}
    return dict(members), depth, parent, unclassified


def _sector_series(code, need, today):
    """업종 일봉 [(날짜, 종가, 거래대금 백만원)] 최신 먼저와 업종명. need 행이 찰 때까지 최대 두 번.

    첫 조회를 못 받으면 (None, 이름). 둘째만 못 받으면 받은 데까지 준다 — 짧은 기간은 그것으로 잴 수 있다."""
    url = constants.API_URLS["DOMESTIC"]["QUOTATIONS"]["INDEX_CHART"]
    start = (datetime.strptime(today, "%Y%m%d") - timedelta(days=200)).strftime("%Y%m%d")
    rows, name, end = [], "", today
    for _ in range(2):
        res = _get(url, "FHKUP03500100", {"FID_COND_MRKT_DIV_CODE": "U", "FID_INPUT_ISCD": code,
                                          "FID_INPUT_DATE_1": start, "FID_INPUT_DATE_2": end,
                                          "FID_PERIOD_DIV_CODE": "D"}, "index_chart")
        if res is None:
            if not rows:
                return None, name
            break
        head = res.get('output1')
        name = name or (str(head.get('hts_kor_isnm') or '').strip() if isinstance(head, dict) else "")
        page = [r for r in (_dict_rows(res.get('output2')) or []) if r.get('stck_bsop_date')]
        rows += page
        if len(rows) > need or len(page) < _PAGE_ROWS:
            break
        end = (datetime.strptime(str(page[-1]['stck_bsop_date']), "%Y%m%d") - timedelta(days=1)).strftime("%Y%m%d")
    series = [(str(r['stck_bsop_date']), _num(r.get('bstp_nmix_prpr')), _num(r.get('acml_tr_pbmn'))) for r in rows]
    series = [x for x in series if x[1]]
    #  개장 전에는 한투가 오늘 행을 전일 종가 그대로 채워 준다(api/indices.py 와 같은 사정) — 1일 등락이 0%로 굳는다.
    if series and series[0][0] == today and api._before_krx_regular_open():
        series = series[1:]
    return series, name


def _period_rates(series):
    """일봉 → {거래일 수: 등락률}. 못 받았거나 그 기간만큼 일봉이 없으면 None."""
    series = series or []
    return {n: (series[0][1] / series[n][1] - 1 if len(series) > n else None) for _, _, n in _DURATIONS}


def _show_members(code, sector_name, members, watch, held, limit=20):
    """업종 구성 종목(시가총액순) — 시총은 마스터의 전일 기준, 등락률은 멀티 시세 한 번."""
    stocks = sorted(members.get(code, []), key=lambda x: -(x[2] if x[2] is not None else -1))
    if not stocks:
        config.console.print(f"[yellow]{sector_name}: 종목 마스터에 이 업종 코드를 가진 종목이 없습니다.[/yellow]")
        return
    top = stocks[:limit]
    quotes = api.get_multi_current_prices([c for c, _, _ in top])     # 실패는 None — 표 아래에서 밝힌다
    table = Table(title=f"{sector_name} 구성 종목 (시가총액순 상위 {len(top)}/{len(stocks)})",
                  title_justify="left", box=box.SIMPLE_HEAVY, header_style="bold")
    table.add_column("#", justify="right", width=3)
    table.add_column("종목", width=_LABEL_WIDTH, no_wrap=True)
    table.add_column("시가총액(전일)", justify="right", width=14)
    table.add_column("등락률", justify="right", width=9)
    table.add_column("", width=4)
    for i, (c, name, eok) in enumerate(top):
        q = quotes.get(c) if quotes is not None else None
        pct = _num(q.get('prdy_ctrt')) if q else None
        table.add_row(str(i + 1), _label(c, {c: name}), _won(eok * 1e8 if eok is not None else None),
                      _rate(pct / 100 if pct is not None else None), _mark(c, watch, held))
    config.console.print(table)
    if not quotes:
        config.console.print("[dim]현재가를 받지 못해 등락률은 비워 두었습니다.[/dim]")


def show_sector_rankings(now=None):
    """KRX 업종지수(대·중분류)의 네 기간 등락률을 고른 기간순으로 → 번호를 고르면 구성 종목."""
    config.console.print("\n[bold cyan][업종 등락 순위] (한투 · KRX 업종지수 대·중분류)[/bold cyan]")
    config.console.print("[dim]KRX 업종 분류라 토스 섹터와 다르고, 매매 판단(방어주 배제 등)에는 쓰지 않습니다.[/dim]\n")
    keys = [k for k, _, _ in _DURATIONS]
    config.console.print("  ".join(f"[{k}] {lab}" for k, lab, _ in _DURATIONS))
    pick = Prompt.ask("순위 기준 기간", choices=keys, default="1")
    dlabel, n = next((lab, n) for k, lab, n in _DURATIONS if k == pick)
    today = (now or datetime.now()).strftime("%Y%m%d")

    #  마스터 로딩은 자기 진행바를 띄우므로 아래 진행바보다 먼저 한다(rich 는 진행바 둘을 함께 못 띄운다).
    members, depth, parent, unclassified = _master_members()
    if not depth:
        config.console.print("[red]종목 마스터를 읽지 못해 업종 목록을 만들 수 없습니다.[/red]")
        return False

    codes = sorted(depth)
    results, failed, sector_names, indices = [], [], {}, []
    with _progress() as progress:
        task = progress.add_task(f"[cyan]업종 일봉 조회 중 ({len(codes)}개)...[/cyan]",
                                 total=len(_INDICES) + len(codes) + 1)
        need = max(d for _, _, d in _DURATIONS) + 1
        for code, label in _INDICES:
            series, _ = _sector_series(code, need, today)
            progress.advance(task)
            indices.append((label, series))
        for code in codes:
            series, name = _sector_series(code, need, today)
            progress.advance(task)
            sector_names[code] = name or code
            rates = _period_rates(series)
            if rates[n] is None:
                failed.append(code)
                continue
            results.append((code, rates, series[0][2], series[0][0]))
        watch, held = _my_codes()
        progress.advance(task)
    if not results:
        config.console.print("[red]업종 일봉을 하나도 받지 못했습니다 — '순위 없음'이 아닙니다.[/red]")
        return False

    results.sort(key=lambda x: -x[1][n])
    last = max(r[3] for r in results)
    basis = "전 거래일 종가 대비" if n == 1 else f"{n}거래일 전 종가 대비"
    table = Table(title=f"{dlabel} 등락률순 ({_mmdd(last)} 기준 · {basis})", title_justify="left",
                  box=box.SIMPLE_HEAVY, header_style="bold")
    table.add_column("#", justify="right", width=3)
    table.add_column("업종", width=16, no_wrap=True)
    table.add_column("분류", width=18, no_wrap=True)
    for _, lab, d in _DURATIONS:
        table.add_column(f"[bold yellow]{lab} ▼[/]" if d == n else lab, justify="right", width=9)
    table.add_column("거래대금(당일)", justify="right", width=14)
    table.add_column("종목 수", justify="right", width=7)

    def cells(rates, value):
        return [_rate(rates[d]) for _, _, d in _DURATIONS] + [_won(value * 1e6 if value is not None else None)]

    #  지수는 순위에 넣지 않고 맨 위에 둔다 — 업종이 시장보다 강한지 견주는 기준이다.
    for label, series in indices:
        if series:
            table.add_row("", f"[bold]{label}[/bold]", "", *cells(_period_rates(series), series[0][2]), "")
    table.add_section()
    for i, (code, rates, value, _) in enumerate(results):
        cls = f"{'코스피' if code.startswith('0') else '코스닥'} {depth.get(code, '')}"
        if depth.get(code) == '중' and parent.get(code):
            cls += f" · {sector_names.get(parent[code], '')}"
        table.add_row(str(i + 1), sector_names[code], f"[dim]{cls}[/dim]", *cells(rates, value),
                      str(len(members.get(code, []))))
    config.console.print(table)
    for label, series in indices:
        if not series:
            config.console.print(f"[yellow]{label}를 받지 못해 기준 줄에서 빠졌습니다.[/yellow]")
    if any(v is None for _, rates, _, _ in results for v in rates.values()) \
            or any(v is None for _, series in indices if series for v in _period_rates(series).values()):
        config.console.print("[yellow]등락률 '-' 는 그 기간의 일봉을 받지 못한 칸입니다(변동 없음이 아닙니다).[/yellow]")
    if failed:
        config.console.print(f"[yellow]{len(failed)}개 업종은 일봉을 받지 못해 빠졌습니다: "
                             f"{', '.join(sector_names.get(c, c) for c in failed)}[/yellow]")
    if unclassified:
        config.console.print(f"[dim]종목 마스터에 업종 코드가 없는 주권 {unclassified}종목은 구성 종목에 나오지 "
                             f"않습니다.[/dim]")

    while True:
        sel = Prompt.ask("구성 종목을 볼 업종 번호 [dim](끝내려면 Enter)[/dim]", default="", show_default=False)
        if not sel.strip():
            return True
        if not sel.strip().isdigit() or not 1 <= int(sel) <= len(results):
            config.console.print("[yellow]표의 번호를 입력하세요.[/yellow]")
            continue
        code = results[int(sel) - 1][0]
        _show_members(code, sector_names[code], members, watch, held)
        #  한 번 보여 주고 하위 메뉴로 — toss_rankings 섹터 화면과 같은 흐름.
        return True
