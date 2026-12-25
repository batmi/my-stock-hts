"""세션 판정과 표기 — 지금이 어느 장(정규·프리·애프터·데이마켓)인가.

미국 거래소 코드(NAS/NYS/AMS 와 주간거래 BAQ/BAY/BAA)의 정규화·후보 산출,
국내외 세션 국면 판정, 화면에 붙는 세션 라벨·태그, 그리고 KRX 종가 확정 이후의
표시 규칙(장 마감 후 어떤 가격을 보여줄 것인가)이 여기 모인다.
"""
import logging
import re
import os
from datetime import datetime, timedelta, timezone
import config

#  로거 이름은 분해 전(api.py)과 같은 'api' 로 둔다 — 로그 필터·레벨 설정이 이름을 보므로
#  서브모듈마다 다른 이름을 쓰면 기존 설정이 조용히 빗나간다.
logger = logging.getLogger("api")

def _api():
    """패키지 네임스페이스(api)를 돌려준다 — 다른 계층의 이름은 반드시 이걸 통해 부른다.

    분해 전에는 전부 한 모듈이었으므로 테스트의 patch.object(api, 'X') 가 모든 호출부에
    걸렸다. 서브모듈이 상대 모듈을 직접 import 하면 그 patch 가 닿지 않는다 —
    같은 규약을 쓰는 modules/auto_trade 의 _pkg() 와 같은 이유다.
    """
    import api
    return api

# ==========================================================
# [미국 주간거래(데이마켓)] 거래소 코드 매핑 및 세션 판정
# ==========================================================
# KIS는 미국 야간 ATS 세션(ET 20:00~04:00 = KST 09:00~17:00, 서머타임 기준)을
# '주간거래(데이마켓)'로 부르며 정규장과 다른 거래소 코드로 시세를 제공한다.
# 이 코드로 조회하지 않으면 세션 내내 직전 정규장 마감가가 그대로 굳는다
# (실측 2026-07-22 ET 02:50: MU NAS $970.82 +12.17%[전일 마감 동결] vs BAQ $949.00 -2.25%[라이브]).
# 주문 경로(modules/trading.py)는 이미 ord_dvsn '31'로 데이마켓을 인지하고 있었으므로,
# '주문은 되는데 가격은 못 보는' 비대칭을 해소한다.
US_DAY_MARKET_EXCD = {"NAS": "BAQ", "NASD": "BAQ",
                      "NYS": "BAY", "NYSE": "BAY",
                      "AMS": "BAA", "AMEX": "BAA"}
# 주간거래 코드는 exchange_cache/stock.json에 저장하면 안 되므로(정규장 조회가 깨진다) 역매핑을 둔다.
US_REGULAR_EXCD = {"BAQ": "NAS", "BAY": "NYS", "BAA": "AMS"}


def us_day_quote_no_trades(excd, output):
    """주간 코드(BAQ/BAY/BAA) 응답이 '체결 없음'인가 — 그러면 그 값을 쓰지 말고 다음 후보로 간다.

    [2026-12-11 실측, KST 16시 · ET 02시] 주간 코드는 그 종목에 주간 체결이 없으면 빈 응답이 아니라
     **기준가(last=base)와 거래량 0** 을 준다. SOXL·SOXS 가 그랬고, 같은 시각 정규 코드(AMS)는 야간 세션
     실시간가(SOXL −3.9%·SOXS +4.6%, 거래량 수백만 주)를 줬다. last>0 만 보고 채택하면 등락이 0% 로 굳는다.
     현재가(HHDFS00000300)·상세(HHDFS76200200) 두 TR 모두 같다. 체결이 있는 17종목은 두 코드 차이 ±0.07%.
    거래량 필드가 없거나 숫자가 아니면 '모름'이라 막지 않는다 — 명시적인 0 일 때만 버린다.
    """
    if excd not in US_REGULAR_EXCD:
        return False
    tvol = str((output or {}).get("tvol", "")).strip()
    try:
        return tvol != "" and float(tvol) == 0
    except ValueError:
        return False


def us_regular_quote_frozen():
    """지금 정규 코드(NAS/NYS/AMS) 시세가 정규장 종가에 멈춰 있는 거래소 휴식인가(ET 20:00~21:00).

    [2026-12-17 실측, KST 10~11시] 이 1시간은 주간 코드만 움직인다(SOXL BAA 37.09 vs AMS 35.96, 약 3%).
     21시에 거래소 야간 세션이 열리면 정규 코드도 움직여 두 코드 차이가 0.1% 이내로 돌아온다.
    그래서 이 구간에 주간 코드 조회가 '실패'(rt_cd≠0)하면 정규 코드로 넘어가지 않는다. 거래소가 다른 종목은
     실패가 아니라 rt_cd=0 에 빈 값으로 온다.
    """
    return _api().us_day_market_session() is not None and _api().now_us_eastern().hour == 20


# [추가] 미국 거래소 코드 정규화 — 시세(quotations) 조회용 표준 코드는 NAS/NYS/AMS 3종이다.
#  NASD/NYSE/AMEX는 주문·잔고 API에서 쓰는 '같은 거래소의 다른 표기'이고(위 US_DAY_MARKET_EXCD가
#  두 표기를 같은 주간코드로 매핑한다), BAQ/BAY/BAA는 그 거래소의 주간거래 코드다.
#  거래소를 모르는 종목은 후보를 순회하며 탐색하는데, 6개를 다 돌면 같은 거래소를 두 번씩
#  묻는 셈이라 최악 탐색 시간만 2배가 된다(모의투자 2 TPS에서는 그대로 체감 지연이 된다).
US_EXCD_CANONICAL = {
    "NAS": "NAS", "NASD": "NAS", "BAQ": "NAS",
    "NYS": "NYS", "NYSE": "NYS", "BAY": "NYS",
    "AMS": "AMS", "AMEX": "AMS", "BAA": "AMS",
}
# 시세 조회 시 순회할 거래소(중복 없는 표준 코드)
US_EXCD_PROBE_ORDER = ("NAS", "NYS", "AMS")


def us_excd_normalize(excd):
    """거래소 코드를 시세 조회용 표준 코드(NAS/NYS/AMS)로 정규화한다. 모르는 값은 그대로."""
    if not excd:
        return None
    return US_EXCD_CANONICAL.get(str(excd).upper(), excd)


def us_excd_probe_list(cached_ex=None):
    """시세 조회용 거래소 탐색 순서 — 캐시된 거래소를 앞에 두고 중복을 제거한다."""
    out = []
    for e in (cached_ex, *US_EXCD_PROBE_ORDER):
        c = us_excd_normalize(e)
        if c and c not in out:
            out.append(c)
    return out


def us_day_market_session():
    """미국 주간거래(데이마켓) 세션이 열려 있으면 그 세션의 '거래일'(YYYYMMDD), 아니면 None.

    야간 ATS 세션은 ET 20:00에 시작해 다음날 ET 04:00에 끝나고 '다음 거래일' 세션으로 귀속된다
    (ET 21:00 07/21의 체결은 07/22 세션 — KIS 주간거래 응답의 base가 07/21 정규장 종가인 것과 정합).
    세션 귀속일이 실제 거래일일 때만 열린 것으로 보므로, 금요일 밤(→토요일 귀속)·토요일 새벽은
    자동으로 닫힘 처리된다.
      ET 20:00~24:00 → 귀속일 = 다음 날 / ET 00:00~04:00 → 귀속일 = 당일
    """
    et = _api().now_us_eastern()
    if et.hour >= 20:
        target = et + timedelta(days=1)
    elif et.hour < 4:
        target = et
    else:
        return None
    try:
        if _api()._is_closed_day(target, 'US'):
            return None
    except Exception:
        return None
    return target.strftime('%Y%m%d')


def us_excd_candidates(cached_ex=None):
    """미국 시세 조회용 거래소 코드 후보(시도 순서).

    주간거래 세션 중에는 주간 코드를 먼저 시도하고, 체결이 없으면 정규 코드로 폴백한다
    (그때 주간 코드는 빈 응답이 아니라 기준가+거래량 0 을 준다 — us_day_quote_no_trades 가 가린다).
    캐시된 거래소가 있으면 그 코드(및 대응 주간 코드)를 최우선으로 두어 호출 수를 줄인다.

    [수정] 후보를 표준 코드(NAS/NYS/AMS)로 정규화한다. NASD/NYSE/AMEX는 같은 거래소의 다른
     표기라 6개를 모두 순회하면 거래소를 못 맞힌 종목마다 같은 곳을 두 번씩 묻게 된다.
     (조회 결과를 재사용하는 것이 아니라 헛호출만 없애므로 시세 신선도와는 무관하다)
    """
    regular = us_excd_probe_list(cached_ex)

    if not us_day_market_session():
        return regular

    day = []
    for e in regular:
        d = US_DAY_MARKET_EXCD.get(e)
        if d and d not in day:
            day.append(d)
    return day + regular


def market_today(is_overseas=False):
    """실시간 현재가 반영 시 '당일' 판정에 쓰는 시장 기준일(YYYYMMDD 문자열).

    국내는 시스템 로컬(KST), 해외(미국)는 동부시간(ET, 서머타임 자동판별) 기준이며,
    주말·공휴일(휴장일)이면 직전 거래일까지 되돌려 반환한다. 비거래일에 현재가(=최종 종가)로
    '가짜 당일 봉'이 추가되어 등락폭/등락률이 0으로 계산되는 문제를 막는다.

    [주간거래] 데이마켓 세션 중에는 그 세션의 귀속 거래일을 돌려준다. ET 20:00~24:00 구간에서
    ET 달력일(=직전 정규장일)을 그대로 쓰면 주간거래 체결가가 '직전 정규장 봉'을 덮어써
    확정된 과거 봉이 오염되므로, 세션 귀속일 기준으로 새 봉을 추가하게 한다.
    """
    if is_overseas:
        day_session = us_day_market_session()
        if day_session:
            return day_session

    dt = datetime.now() if not is_overseas else _api().now_us_eastern()
    country = 'US' if is_overseas else 'KR'
    key = (dt.strftime('%Y%m%d'), country)
    hit = _api()._TRADING_DAY_CACHE.get(key)
    if hit:
        return hit
    res = _api().last_trading_day(dt, country)
    #  [Fix 2026-09-05] 휴장 판정이 '조회 실패를 라이브러리로 메운 잠정값'이면 굳히지
    #   않는다. 굳히면 그 잠정값이 여기서 하루짜리 확정으로 승격돼, 아래 계층에서 재조회를
    #   해 봐야 소용이 없다(임시공휴일에 '거래일'로 굳는 방향이다).
    if not _api().holiday_answer_provisional(key[0], country):
        _api()._TRADING_DAY_CACHE[key] = res
    return res

def domestic_trading_session_open():
    """국내에서 지금 **이 시스템이 쓰는** 시장이 열려 있는가(NXT 프리 · KRX 정규장 · KRX 애프터).

    거래일 08:00~15:30, 16:00~20:00 이면 True. 15:30~16:00 은 어느 시장도 열려 있지 않은
    휴게라 False 다 — 예약 주문이 이 구간에 발동하면 거부된다. 야간(20:00~익일 08:00)·
    주말·공휴일도 False.
    """
    try:
        return _api()._nxt_quote_phase() not in ('offhours', 'break')
    except Exception:      # noqa: BLE001 - 판정 실패는 '개장'으로 보고 종전 동작 유지
        return True


# NXT(넥스트레이드) 단독 거래시간 — **주문 구간**의 정본.
#  프리 08:00~08:50 뿐이다(2026-09-14 실측·운용자 확인: NXT 는 현재 프리마켓만 운영한다).
#  시세 쪽 경계(_nxt_quote_phase / domestic_session_phase
#  의 'nxt_pre' = 08:00~09:00)와 **일부러 다르다**: 08:50~09:00 은 NXT 가 KRX 시가 단일가에
#  맞춰 쉬는 시간이라(auto_trade.common.is_single_price_break 와 같은 경계) 주문은 NXT 가 아니라
#  KRX 동시호가로 들어간다 — 그 구간에서 시장가는 정상 접수된다.
#  시세는 '마지막 NXT 체결가를 계속 보여줄 것인가'를 묻고, 주문은 '지금 NXT 로 나가는가'를
#  묻는다. 두 물음의 답이 다르므로 경계도 다르다.
#  [경계 표기] 각 구간은 **양끝을 포함하는 '분' 단위**다(코드와 같은 '%H%M' 비교).
#   따라서 끝 값은 '이 분까지 NXT'라는 뜻이며, 프리마켓의 마지막 분은 08:50 이 아니라
#   **08:49** 다 — 08:50:00 부터는 이미 KRX 시가 단일가 구간이기 때문이다.
#   [Fix 2026-09-08] 종전에는 끝이 "0850" 이라 08:50:00~08:50:59 의 1분이 'NXT'로 잡혔다.
#    같은 1분을 auto_trade.common.is_single_price_break 는 '동시호가 휴게'로 답한다 —
#    두 정본이 같은 시각에 서로 다른 시장을 가리켰다. 그 1분의 시장가 주문은 실제로는
#    KRX 동시호가로 들어가 정상 접수되는데, 여기서 True 가 나오는 바람에 현재가 지정가로
#    바뀌었다(단일가에서 지정가는 체결을 보장하지 않는다). 화면 안내문과 이 상수의
#    주석이 처음부터 '08:00~08:50'이라 적고 있었으니 구현만 한 칸 어긋나 있었다.
#  [2026-09-14 KRX 애프터마켓] 16:00~20:00 은 KRX 가 다시 연다(주문은 SOR, 시장가 그대로).
#   종전의 NXT 애프터 창(15:30~20:00)은 없앤다 — NXT 는 프리마켓만 운영하고, 15:30~16:00 은
#   **어느 시장도 열려 있지 않은 휴게**다(KRX_BREAK_WINDOW). 그 구간은 자동매매·예약이 닫히고
#   수동 발주는 확인 뒤에만 나간다(보내면 거부된다).
NXT_ORDER_WINDOWS = (("0800", "0849"),)

# KRX 휴게(15:30~16:00, 양끝 포함 '분'). 정규장 마감 뒤 애프터마켓 개장 전 — 거래 시장이 없다.
#  ※ 특수 세션일(수능일)에는 함께 밀린다 — 읽을 때는 domestic_break_window/krx_hm 을 거친다.
KRX_BREAK_WINDOW = ("1530", "1559")


# ==========================================================
# [특수 세션일] 정규장 시각이 옮겨지는 날 — 세션 경계의 단일 소스
#  KRX 는 수능일에 전 세션을 1시간 늦추고(10:00~16:30), 그 해 첫 거래일에는 10:00 에 연다(마감 그대로).
#  아래 phase·게이트 함수들은 리터럴("0900"·"1530"…)을 그대로 두되 krx_hm() 으로 그 날의 값으로
#  옮겨 읽는다. 수능일은 한국교육과정평가원(KICE) 메인의 '주요 일정'에서 기동 때 자동으로 받아
#  json/krx_session_shift_auto.json 에 저장하고(refresh_session_shift_table), 세션 판정은 그 저장분과
#  수기 표(config.KRX_SESSION_SHIFT_DAYS — 자동 소스가 없는 날·덮어쓰기용)를 합쳐 본다. 판정 경로에는
#  네트워크가 없다. [2026-09-20] 종전에는 표를 연 1회 손으로 채우라고 했다 — 일정은 자동 수집이 규약이다.
# ==========================================================
_SHIFT_CACHE = {}
KICE_SCHEDULE_URL = "https://www.suneung.re.kr/main.do?s=suneung"
CSAT_SHIFT = (60, 60)          # 수능일: 전 세션 1시간 지연(정규장 10:00~16:30)
_KICE_TIMEOUT = 15


def _shift_auto_file():
    return os.path.join(config.JSON_DIR, "krx_session_shift_auto.json")


def _parse_kice_csat_date(html):
    """KICE 메인 '수능 및 모의평가 주요 일정' → 수능 시행일 'YYYYMMDD'. 못 찾으면 None.

    구조(실측 2026-09-20): <dl class="sche01"><dt>대학수학능력시험</dt><dd>…<li><p>2026.11.19.
    <span>시험 실시</span></p></li>…</dd></dl>. 모의평가(6월·9월) 블록에도 '시험 실시'가 있으므로
    반드시 '대학수학능력시험' dt 가 붙은 dl 안에서만 읽는다.
    """
    for block in re.findall(r"<dl[^>]*>(.*?)</dl>", html, re.S | re.I):
        dt = re.search(r"<dt[^>]*>(.*?)</dt>", block, re.S | re.I)
        if not dt or "대학수학능력시험" not in re.sub(r"<[^>]+>", "", dt.group(1)):
            continue
        for li in re.findall(r"<li[^>]*>(.*?)</li>", block, re.S | re.I):
            text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", li)).strip()
            m = re.match(r"(20\d{2})\.\s*(\d{1,2})\.\s*(\d{1,2})\.?\s+시험 실시$", text)
            if m:
                return f"{int(m.group(1)):04d}{int(m.group(2)):02d}{int(m.group(3)):02d}"
    return None


def fetch_csat_date():
    """KICE 에서 올해(또는 다음 학년도) 수능 시행일을 받는다. 실패는 예외."""
    import requests
    res = requests.get(KICE_SCHEDULE_URL, timeout=_KICE_TIMEOUT, headers={"User-Agent": "Mozilla/5.0"})
    res.raise_for_status()
    day = _parse_kice_csat_date(res.text)
    if not day:
        raise ValueError("KICE 주요 일정에서 '시험 실시' 날짜를 찾지 못했습니다(페이지 형식 변경?)")
    return day


def _load_auto_shift_days():
    """저장된 자동 수집분 {YYYYMMDD: (open, close)}. 파일이 없거나 깨졌으면 빈 dict."""
    try:
        from core import jsonio
        data = jsonio.load_json(_shift_auto_file(), default={}) or {}
        out = {}
        for day in (data.get("csat") or {}).values():
            if re.fullmatch(r"\d{8}", str(day)):
                out[str(day)] = CSAT_SHIFT
        return out
    except Exception:      # noqa: BLE001 - 저장분이 깨져도 판정은 수기 표로 계속된다
        return {}


def refresh_session_shift_table():
    """수능일을 KICE 에서 받아 저장한다(기동 점검이 부른다). (성공 여부, 한 줄 메시지).

    실패해도 예외를 올리지 않는다 — 저장분·수기 표로 계속 간다. 성공하면 세션 캐시를 비운다.
    """
    from core import jsonio
    path = _shift_auto_file()
    prior = jsonio.load_json(path, default={}) or {}
    try:
        day = fetch_csat_date()
    except Exception as e:      # noqa: BLE001
        kept = ", ".join(sorted((prior.get("csat") or {}).values()))
        return False, (f"KICE 수능일 조회 실패({e}) — 저장분 {kept or '없음'}"
                       f"{'(' + str(prior.get('fetched')) + ' 수집)' if kept else ''}으로 계속합니다")
    csat = dict(prior.get("csat") or {})
    csat[day[:4]] = day
    jsonio.save_json(path, {"fetched": datetime.now().strftime("%Y-%m-%d"),
                            "source": KICE_SCHEDULE_URL, "csat": csat})
    _SHIFT_CACHE.clear()
    return True, f"수능일 {day} (KICE 자동 수집)"


def krx_session_shift(day=None):
    """그 날(YYYYMMDD, 기본 오늘)의 (개장 지연 분, 마감 지연 분). 평일 보통날은 (0, 0)."""
    day = str(day or datetime.now().strftime("%Y%m%d"))
    hit = _SHIFT_CACHE.get(day)
    if hit is not None:
        return hit
    ent = _known_shift_table().get(day)
    if ent:
        out = (int(ent[0]), int(ent[1]))
    elif day[4:6] == "01" and _is_first_trading_day_of_year(day):
        out = (60, 0)
    else:
        out = (0, 0)
    if len(_SHIFT_CACHE) > 64:
        _SHIFT_CACHE.clear()
    _SHIFT_CACHE[day] = out
    return out


def _is_first_trading_day_of_year(day):
    """그 날이 그 해 첫 거래일인가(1월, 앞선 날이 전부 주말·휴장)."""
    try:
        d = datetime.strptime(day, "%Y%m%d")
        if _api().is_holiday_on(day):
            return False
        probe = datetime(d.year, 1, 1)
        while probe < d:
            if not _api().is_holiday_on(probe.strftime("%Y%m%d")):
                return False
            probe += timedelta(days=1)
        return True
    except Exception:      # noqa: BLE001 - 달력 실패는 보통날로 본다
        return False


def krx_hm(base_hhmm, side="open", day=None):
    """보통날 기준 경계("0900" 등)를 그 날의 값으로 옮긴다. side='open'|'close' 가 어느 지연을 따를지."""
    o, c = krx_session_shift(day)
    shift = o if side == "open" else c
    if not shift:
        return base_hhmm
    h, m = int(base_hhmm[:2]), int(base_hhmm[2:4])
    total = h * 60 + m + shift
    return f"{min(total // 60, 23):02d}{total % 60:02d}"


KST_UTC_OFFSET_SEC = 9 * 3600


def local_tz_is_kst(now=None):
    """프로세스의 로컬 시간대가 KST(+09:00)인가.

    [왜 · 2026-09-20] 국내 세션·휴장·주문 시각 판정은 전부 naive `datetime.now()` = 로컬 시각을
    KST 로 믿는다. 맥북을 해외에서 켜면 OS 가 시간대를 자동으로 바꾸고, 파이는 이미지에 따라
    UTC 로 깔린다 — 그러면 09:00 판정이 실제 KST 18:00 에 맞고, 휴장 판정은 날짜가 어긋난다.
    잘못된 시각으로 주문을 내느니 자동매매 시간 게이트를 닫는다(수동 메뉴는 그대로).
    """
    import time as _t
    off = (now.utcoffset().total_seconds() if now is not None and now.utcoffset() is not None
           else (_t.localtime().tm_gmtoff if hasattr(_t.localtime(), "tm_gmtoff") else -_t.timezone))
    return int(off) == KST_UTC_OFFSET_SEC


def _known_shift_table():
    return {**_load_auto_shift_days(), **(getattr(config, "KRX_SESSION_SHIFT_DAYS", {}) or {})}


def csat_watch_text(now=None):
    """스케줄러용 — 수능일을 KICE 에서 다시 받고, 10~11월인데 올해 수능일을 모르면 경고문을 돌려준다(알면 None).

    [2026-10-03 감사] 자동 수집이 기동 점검에서만 돌았다. KICE 는 다음 수능일을 그 해 여름에야 싣는데,
     파이는 몇 달씩 재기동 없이 돈다 — 봄에 기동한 프로세스는 11월까지 그 날을 모른 채 15:30 에 감시를
     멈추고, 기동 점검의 경고도 다시는 나오지 않는다. holidays 갱신처럼 실행 중에도 주기적으로 받는다.
    """
    now = now or datetime.now()
    ok, msg = refresh_session_shift_table()
    if now.month not in (10, 11):
        return None
    if any(d.startswith(str(now.year)) for d in _known_shift_table()):
        return None
    return (f"⚠️ [수능일 미확인] {msg}. {now.year}년 수능일을 알 수 없습니다 — 그 날 정규장이 1시간 밀리는데 "
            f"시스템은 15:30 에 감시를 멈춥니다. 확인해 config.KRX_SESSION_SHIFT_DAYS 에 넣고 재기동하세요.")


def krx_session_status_text():
    """기동 점검용 한 줄 — 수능일을 KICE 에서 갱신하고, 올해 수능일을 아는지 말한다(10월 이후 모르면 경고)."""
    now = datetime.now()
    ok, msg = refresh_session_shift_table()
    table = _known_shift_table()
    this_year = sorted(d for d in table if d.startswith(str(now.year)))
    if now.month >= 10 and not this_year:
        return False, (f"{msg}. {now.year}년 수능일을 알 수 없습니다 — 그 날 정규장이 1시간 밀리는데 시스템은 "
                       f"15:30 에 감시를 멈춥니다. 확인해 config.KRX_SESSION_SHIFT_DAYS 에 넣으세요.")
    return ok, f"{msg}; 특수 세션일 {len(table)}건 (올해 {', '.join(this_year) or '없음'})"


def nxt_order_window(now=None):
    """지금 낸 국내 주문이 NXT(대체거래소)로 나가는 구간인가.

    NXT 는 시장가를 받지 않는다. True 면 호출부는 시장가를 현재가 지정가로 바꿔야 한다.
    """
    now = now or datetime.now()
    hm, day = now.strftime("%H%M"), now.strftime("%Y%m%d")
    #  [2026-10-03 감사] 수능일엔 NXT 프리마켓도 1시간 밀린다(09:00~09:49) — 경계를 그 날 값으로 읽는다.
    return any(krx_hm(lo, "open", day) <= hm <= krx_hm(hi, "open", day) for lo, hi in NXT_ORDER_WINDOWS)


def _krx_after_start(now):
    """그 날 KRX 애프터마켓 시작 시각. 수능일엔 정규장 마감과 함께 밀린다(domestic_session_phase 와 같은 경계).

    [2026-10-03 감사] 종전엔 "1600" 고정이라 수능일(정규장 10:00~16:30) 16:00~16:30 이 **정규장인데**
     애프터로 판정됐다 — 주문이 애프터 전용 유형코드(41/44)로 바뀌어 KRX 로 직행하고, ETF/ETN 은
     '거래 불가'로 손절 매도까지 건너뛰었다. 종료(20:00)는 모든 판정이 고정값으로 쓴다.
    """
    return krx_hm("1600", "close", now.strftime("%Y%m%d"))


def domestic_etf_untraded_window(now=None):
    """지금이 국내 ETF/ETN 이 **어느 시장에서도** 거래되지 않는 연장거래 구간인가.

    NXT 프리마켓(08:00~08:49)도, KRX 애프터마켓(16:00~20:00)도 ETF/ETN 을 취급하지
    않는다 — 일반 주권만이다. 휴게(15:30~16:00)는 아예 시장이 없다. 이 구간의 ETF 주문은
    어디로 보내도 거부되므로 자동매매는 분석·주문을 건너뛰고, 예약은 발동을 미루고,
    수동 발주는 확인을 받는다. (2026-09-14 운용자 확인: 애프터는 ETF/ETN 미지원, 일반 종목만.)
    """
    if _api().nxt_order_window(now) or domestic_break_window(now):
        return True
    now = now or datetime.now()
    return _krx_after_start(now) <= now.strftime("%H%M") <= "2000"


def krx_after_window(now=None):
    """지금이 KRX 애프터마켓 주문 구간(16:00~20:00)인가 — 시각만 본다(주문 구간 정본은 휴장을 안 본다).

    [실측 2026-09-14 16:40] 이 구간에 SOR 로 낸 주문이 APBK3009("SOR 시장에서 거래가 불가능한
     종목 · 경쟁매매 거래 불가")로 거부됐다. NXT 가 닫힌 시간이라 SOR 이 고를 두 번째 시장이
     없다. 주문 경로는 이 구간에 거래소를 KRX 로 직접 지정한다(api/orders.py).
    """
    now = now or datetime.now()
    return _krx_after_start(now) <= now.strftime("%H%M") <= "2000"


def domestic_break_window(now=None):
    """지금이 KRX 휴게(15:30~16:00)인가 — 정규장은 끝났고 애프터마켓은 아직이며, NXT 도 없다.

    자동매매·예약은 이 구간을 닫고, 수동 발주는 '거부될 주문을 그래도 보낼지' 확인을 받는다.
    """
    now = now or datetime.now()
    hm = now.strftime("%H%M")
    day = now.strftime("%Y%m%d")
    lo, hi = (krx_hm(KRX_BREAK_WINDOW[0], "close", day), krx_hm(KRX_BREAK_WINDOW[1], "close", day))
    return lo <= hm <= hi


def krx_break_hours(day=None):
    """그 날 KRX 휴게의 시작·끝을 화면 문구용 "HH:MM" 둘로 — 보통날 15:30·16:00, 수능일 16:30·17:00."""
    lo, hi = krx_hm("1530", "close", day), krx_hm("1600", "close", day)
    return f"{lo[:2]}:{lo[2:]}", f"{hi[:2]}:{hi[2:]}"


# ==========================================================
# [세션 표기] 화면에 뿌리는 현재가가 '어느 시장 · 어느 세션'의 값인지 알리는 라벨
#  같은 표라도 08:30의 현재가는 NXT 프리마켓 체결가, 10:00은 KRX 정규장가, 22:00은
#  이미 마감된 KRX 종가다. 값만 보면 구분이 안 되므로 표 제목에 붙여 오독을 막는다.
# ==========================================================

def domestic_session_phase():
    """국내 시장 세션 단계.
       'nxt_pre'   : NXT 프리마켓 (08:00~09:00)
       'krx'       : KRX 정규장  (09:00~15:30)
       'nxt_after' : KRX 휴게 (15:30~16:00) — 거래 시장 없음(NXT 는 프리마켓만 운영). 값은 정규장 종가.
                     (이름은 알림 키·테스트 호환을 위해 남겼다)
       'krx_after' : KRX 애프터마켓 (16:00~20:00)
       'closed'    : 거래일 야간 (20:00~익일 08:00)
       'holiday'   : 주말·공휴일
    시간 구간은 _nxt_quote_phase()와 동일하게 맞춘다(표기와 시세 처리의 경계 불일치 방지).
    """
    try:
        if _api().is_holiday_today():
            return 'holiday'
    except Exception:      # noqa: BLE001 - 휴장 판정 실패는 거래일로 보고 시간대만 판정
        pass
    hm = datetime.now().strftime('%H%M')
    if krx_hm("0800") <= hm < krx_hm("0900"):
        return 'nxt_pre'
    if krx_hm("0900") <= hm < krx_hm("1530", "close"):
        return 'krx'
    if krx_hm("1530", "close") <= hm < krx_hm("1600", "close"):
        return 'nxt_after'
    if krx_hm("1600", "close") <= hm <= "2000":
        return 'krx_after'
    return 'closed'


# [2026-12-07] 미국 조기 폐장일(반일장) — 정규장 13:00 ET 마감, 연장거래 17:00 ET 마감.
#  휴장일 판정(holidays 라이브러리·XNYS)은 반일장을 모른다. 그래서 종전에는 그날도 16:00 까지
#  '정규장', 20:00 까지 '애프터'로 표기하고 주문 세션도 그렇게 안내했다. NYSE·나스닥의 반일장은
#  고정 규칙이다: 추수감사절 다음 날, 그리고 7월 3일·12월 24일이 월~목이면 그날
#  (금요일이면 다음 날 공휴일의 대체 휴장으로 아예 닫힌다). 2019~2026 공시 일정과 일치 확인.
#  규칙 밖의 임시 반일장이 생기면 config.US_EARLY_CLOSE_DAYS(YYYYMMDD 목록)에 넣는다.
US_EARLY_CLOSE_HM = "1300"
US_EARLY_AFTER_END_HM = "1700"


def us_early_close_day(day):
    """day(date·datetime, 미국 동부 날짜)가 미국 증시 반일장인가."""
    d = day.date() if isinstance(day, datetime) else day
    if d.strftime('%Y%m%d') in set(getattr(config, 'US_EARLY_CLOSE_DAYS', []) or []):
        return True
    if d.month == 11:
        first = d.replace(day=1)
        thanksgiving = first + timedelta(days=(3 - first.weekday()) % 7 + 21)   # 넷째 목요일
        return d == thanksgiving + timedelta(days=1)
    if (d.month, d.day) in ((7, 3), (12, 24)):
        return d.weekday() <= 3
    return False


def us_session_phase():
    """미국 시장 세션 단계 (ET 기준, 서머타임 자동판별).
       'pre'     : 프리마켓 (ET 04:00~09:30)
       'regular' : 정규장   (ET 09:30~16:00, 반일장은 ~13:00)
       'after'   : 애프터마켓 (ET 16:00~20:00, 반일장은 13:00~17:00)
       'day'     : 데이마켓/주간거래 (ET 20:00~익일 04:00, KST 주간)
       'closed'  : 주말·휴장 (반일장 17:00~20:00 포함)
    주문 세션(ord_dvsn) 자동판별이 이 함수를 쓴다 — 반대가 아니다. 여기가 정본이다.
    """
    et = _api().now_us_eastern()
    hm = et.strftime('%H%M')
    if hm >= "2000" or hm < "0400":
        # 야간 ATS는 '다음 거래일' 세션에 귀속되므로 귀속일 판정을 그대로 쓴다
        return 'day' if us_day_market_session() else 'closed'
    try:
        if _api()._is_closed_day(et, 'US'):
            return 'closed'
    except Exception:      # noqa: BLE001 - 판정 실패 시 시간대만으로 결정
        pass
    if hm < "0930":
        return 'pre'
    early = us_early_close_day(et)
    if hm < (US_EARLY_CLOSE_HM if early else "1600"):
        return 'regular'
    if early and hm >= US_EARLY_AFTER_END_HM:
        return 'closed'          # 반일장 연장거래 종료 ~ 20:00(다음 귀속일 데이마켓 판정은 위 분기)
    return 'after'


def us_regular_close_fixed():
    """미국 개별 종목의 표시가·지표를 '마지막 정규장 확정 봉'에 고정하는 구간인가 — 휴장이면 True.

    [2026-11-08] 휴장(주말·공휴일·데이마켓 없는 야간)에는 미국 시세가 멈춰 있는데, 멈춘 값이
     모드마다 달랐다. 실측(2026-11-08 일 ET 03시): KIS(mode 1·2) 현재가는 금요일 정규장 종가
     (NVDA 186.64 — 8종목 전부 일봉 종가·yfinance 정규장 종가와 일치), 토스(mode 3)는 애프터
     최종가(188.72)였다. 해외는 그 값을 일봉 마지막 봉에 늘 덮어썼으므로 지표까지 갈렸다
     (RSI 30.8 vs 32.8, CCI −195.1 vs −190.7, EMA5 193 vs 194 — 덮어쓴 종가 하나로 전부 재현).
     휴장 구간에는 모든 모드가 정규장 확정 봉 하나를 보게 한다. 반대(애프터 최종가로 통일)는
     할 수 없다 — KIS 는 주말에 애프터 최종가를 주지 않는다.
    장이 열린 구간(프리·정규·애프터·데이마켓)은 종전대로 살아 있는 가격을 반영한다.
    ※ 미국 **개별 종목** 전용이다. 해외 지수·환율·원자재·코인(yfinance 지수 경로)은 주말에도
      움직이는 것이 있어 이 게이트를 타지 않는다(chart_cache._get_cached_chart 참조).
    """
    try:
        return us_session_phase() == 'closed'
    except Exception:      # noqa: BLE001 - 판정 실패는 종전 동작(실시간가 반영)
        return False


# [2026-12-07] 한국투자증권의 미국 주문 접수 시간 — 거래소 세션(us_session_phase)과 다르다.
#  출처: 한투 API 포털 FAQ '미국주식 API 지원 거래시간'(2026-04-15)·'[미국거래 필독] 미국주식 주문 시
#  유의사항', 해외주식 주문·미국주간주문 API 규격.
#    프리 KST 18:00~23:30(서머타임 17:00~22:30) · 정규 23:30~06:00(22:30~05:00) — 일반 주문 API
#    애프터 06:00~07:00(05:00~07:00), 연장 신청 계좌만 07:00~09:00 — 일반 주문 API
#    주간거래 10:00~18:00(10:00~17:00) — 미국주간주문 API
#    반일장: 정규 23:30~03:00, 애프터 03:00~05:00(02:00~04:00) = ET 13:00~15:00
#  즉 한투는 KST 07:00(연장 09:00)~10:00 에 미국 주문을 어디서도 받지 않는다. 거래소 애프터는 ET 20:00
#  까지라 이 시간을 'after'(여름 09~10시는 'day')로 보는 세션 판정과 어긋난다. 토스는 해당 없다.
KIS_US_DAY_START_KST = "1000"
KIS_US_EARLY_AFTER_END_ET = "1500"


def us_order_accepted(phase=None, now=None):
    """지금 증권사가 미국 주식 주문을 받는가 — 세션 판정에 한투 접수 시간을 더한다.

    phase: 호출부가 이미 구한 us_session_phase() 값(없으면 여기서 구한다).
    now:   한국 시각(datetime). 호출부의 시계를 그대로 쓰게 해 판정이 한 시각을 보게 한다.
    """
    phase = phase or us_session_phase()
    if phase == 'closed':
        return False
    if getattr(config.session, 'is_toss', False):
        return True
    kst_hm = (now or datetime.now()).strftime('%H%M')
    if phase == 'after':
        try:
            et = _api().now_us_eastern()
            if us_early_close_day(et):
                return et.strftime('%H%M') < KIS_US_EARLY_AFTER_END_ET
        except Exception:      # noqa: BLE001 - 반일장 판정 실패는 평일 규칙으로
            pass
        return kst_hm < (getattr(config, 'KIS_US_AFTER_END_KST', "0700") or "0700")
    if phase == 'day':
        return kst_hm >= KIS_US_DAY_START_KST
    return True


def market_session_label(is_overseas=False, is_domestic_etf=False):
    """현재 세션 라벨과 rich 스타일을 (텍스트, 스타일)로 반환한다.

    스타일 규약: 살아있는 대표시장(KRX 정규장·미국 정규장)=green,
    보조 세션(NXT 프리/애프터, 미국 프리/애프터/데이마켓)=yellow,
    마감·휴장·'값이 멈춘' 구간=dim.

    is_domestic_etf: 국내 ETF/ETN 표인가. NXT는 ETF/ETN을 취급하지 않으므로 NXT 시간대에도
      화면값이 KRX 종가에 멈춘다 — 세션 이름만 띄우면 '지금 거래 중'으로 오독된다.
      (매매 로직도 같은 판정으로 NXT 시간대 ETF 분석·주문을 스킵한다: auto_trade/trader.py)
    """
    if is_overseas:
        et = _api().now_us_eastern()
        clock = f"ET {et.strftime('%H:%M')}"
        phase = us_session_phase()
        if phase == 'regular':
            return (f"정규장 · {clock}", "green")
        if phase == 'pre':
            return (f"프리마켓 · {clock}", "yellow")
        if phase == 'after':
            return (f"애프터마켓 · {clock}", "yellow")
        if phase == 'day':
            return (f"데이마켓 · {clock}", "yellow")
        #  [2026-11-08] 휴장 중 값은 모드와 무관하게 정규장 종가다(us_regular_close_fixed).
        #  [2026-12-07] 반일장 연장거래가 끝난 뒤(17:00~20:00)는 주말·공휴일이 아니다.
        if "1300" <= et.strftime('%H%M') < "2000" and us_early_close_day(et):
            return (f"장 마감(반일장) · 정규장 종가 · {clock}", "dim")
        return (f"휴장(주말·공휴일) · 정규장 종가 · {clock}", "dim")

    phase = domestic_session_phase()
    if phase == 'krx':
        return ("KRX 정규장", "green")
    if phase == 'krx_after':
        # [2026-09-14] KRX 가 다시 연 구간 — 값은 KRX 애프터 체결가로 살아 움직인다.
        #  ETF/ETN 은 애프터마켓 미지원(일반 주권만) → 이 표의 값은 정규장 종가에서 멈춰 있다.
        if is_domestic_etf:
            return ("KRX 애프터마켓 · ETF 미거래(KRX 종가)", "dim")
        return ("KRX 애프터마켓", "yellow")
    if phase == 'nxt_after':
        # KRX 휴게 15:30~16:00 — 어느 시장도 열려 있지 않다. 값은 정규장 종가에 멈춰 있다.
        #  [2026-11-23] 시각은 그 날 값으로 적는다(수능일 16:30~17:00 에 '15:30~16:00' 으로 찍혔다).
        lo, hi = krx_break_hours()
        return (f"KRX 휴게({lo}~{hi}) · 정규장 종가", "dim")
    if phase == 'nxt_pre':
        # ETF/ETN은 NXT 비거래 → 세션은 열려 있어도 이 표의 값은 KRX 종가에서 멈춰 있다
        if is_domestic_etf:
            return ("NXT 프리마켓 · ETF 미거래(KRX 종가)", "dim")
        # 모의투자(VTS)는 NXT 미지원이라 이 시간대에도 화면값은 KRX 종가에 머문다
        return ("NXT 프리마켓 · KRX 개장 전", "yellow")
    # 마감·휴장: 화면 현재가의 기준이 설정(USE_KRX_CLOSE_AFTER_HOURS)에 따라 갈린다.
    #  ETF/ETN은 NXT 체결 자체가 없어 설정과 무관하게 항상 KRX 종가다.
    try:
        basis = "KRX 정규장 종가" if (is_domestic_etf or display_price_krx_fixed(False)) else "KRX 애프터 최종가"
    except Exception:      # noqa: BLE001
        basis = "최종가"
    head = "장 마감" if phase == 'closed' else "휴장(주말·공휴일)"
    #  [2026-09-15] 토스 모드도 포털 일봉 종가(애프터 최종가)를 기억해 둔 정규장 종가로 바꿔 쓰므로
    #   (api.toss._toss_apply_regular_closes) 라벨은 한투 모드와 같다.
    return (f"{head} · {basis}", "dim")


def market_session_tag(is_overseas=False, is_domestic_etf=False):
    """표 제목 뒤에 붙일 세션 표기(rich 마크업). 판정 실패 시 빈 문자열."""
    try:
        text, style = market_session_label(is_overseas, is_domestic_etf)
    except Exception:      # noqa: BLE001 - 표기는 부가정보이므로 실패해도 화면을 막지 않는다
        return ""
    return f"  [dim]│[/dim] [{style}]{text}[/{style}]"


def market_session_token(is_overseas=False):
    """분석 결과 스냅샷의 '유효 구간' 식별자. 값이 달라지면 그 스냅샷은 만료다.

    (거래일, 세션 단계)로 만든다. 세션이 넘어가면 확정 종가·일봉이 바뀌어 같은 종목의
    상태 판정도 달라지므로, 이전 세션에 계산한 상태를 계속 보여주면 안 된다.
    달력일을 함께 넣어 연휴 등으로 같은 단계가 며칠 이어질 때 묵은 값이 남지 않게 한다.

    미국 데이마켓은 ET 자정을 넘겨 이어지므로, 달력일 대신 세션 귀속 거래일을 쓴다
    (그러지 않으면 세션 한복판인 ET 00:00에 스냅샷이 만료된다).
    """
    if is_overseas:
        phase = us_session_phase()
        day = (us_day_market_session() if phase == 'day' else None) \
            or _api().now_us_eastern().strftime('%Y%m%d')
        return f"US:{day}:{phase}"
    return f"KR:{datetime.now().strftime('%Y%m%d')}:{domestic_session_phase()}"


# KRX 정규장 마감(15:30) + 확정 일봉 반영 여유 10분. 이 시각 이후엔 '당일 확정 종가'가
# 어느 소스(KIS 일봉·pykrx·FDR)에서도 조회된다고 본다. 마감 직후 몇 분은 소스에 따라 아직
# 확정 봉이 없어, 그 순간 받은 캐시를 6시간 붙들면 같은 문제가 다시 생긴다.
_KRX_DAILY_SETTLED_HHMM = (15, 40)


def _krx_close_passed_at():
    """오늘 KRX 정규장 마감이 이미 지났으면 그 기준 시각(datetime), 아니면 None.

    '캐시된 일봉이 당일 확정 종가를 담고 있어야 하는가'의 기준선이다. 차트 캐시는 달력일
    단위로만 유효하므로(오늘자 항목만 조회) 같은 날 안에서의 비교만 하면 된다.
    휴장일(주말·공휴일)은 새로 마감된 세션이 없으므로 None — 검사 자체가 불필요하다.
    """
    try:
        now = datetime.now()
        if market_today(False) != now.strftime('%Y%m%d'):
            return None
        hhmm = krx_hm(f"{_KRX_DAILY_SETTLED_HHMM[0]:02d}{_KRX_DAILY_SETTLED_HHMM[1]:02d}", "close")
        settled = now.replace(hour=int(hhmm[:2]), minute=int(hhmm[2:]), second=0, microsecond=0)
        return settled if now >= settled else None
    except Exception:      # noqa: BLE001 - 판정 실패 시 종전 동작(캐시 유지)
        return None


def _us_close_passed_at():
    """미국 휴장 구간이면 마지막 정규장 세션이 '완전히' 끝난 시각(그 세션일 ET 20:00 = 애프터 종료)을
    이 기계의 현지 시각(naive datetime)으로 돌려준다. 휴장 구간이 아니면 None.

    _krx_close_passed_at 의 미국판이다 — 이 시각 전에 받은 미국 일봉 캐시는 버린다.
    [2026-11-08] 휴장 구간에 실시간가 덮어쓰기를 끄면서(us_regular_close_fixed) 필요해졌다.
     종전에는 덮어쓰기가 마지막 봉을 늘 현재가로 바꿔 줘서, 정규장 도중(예: 금 ET 15:00 =
     토 KST 05:00)에 받은 **미완성 금요일 봉**이 6시간 TTL 동안 캐시에 남아도 드러나지 않았다.
     덮어쓰기가 없으면 그 봉의 종가가 그대로 '정규장 종가'로 보인다.
    기준을 정규장 마감(16:00)이 아니라 애프터 종료(20:00)로 잡는다. 애프터 중에 받은 '오늘' 봉이
     연장거래 체결을 담는지 출처마다 확인되지 않았다(토스 캔들 등). 휴장 구간은 언제나 20:00
     이후라 한 번의 재조회로 끝난다.
    ET↔현지 차이는 지금 시각의 차이를 쓴다. 서머타임이 바뀌는 주말에는 1시간 어긋날 수 있으나,
     그 무렵의 캐시는 이미 TTL(6시간)로 만료돼 있다.
    """
    try:
        if not us_regular_close_fixed():
            return None
        day = market_today(True)                 # 휴장 구간에서는 마지막 정규장 세션일(ET)
        now = datetime.now()
        offset_min = round((now - _api().now_us_eastern()).total_seconds() / 60)
        day_dt = datetime.strptime(day, '%Y%m%d')
        #  반일장은 연장거래가 17:00 에 끝나고 그때부터 휴장 구간이다 — 20:00 을 기다리면 그 사이
        #   장중에 받은 미완성 봉이 '정규장 종가'로 보인다.
        end_hour = int(US_EARLY_AFTER_END_HM[:2]) if us_early_close_day(day_dt) else 20
        ended = day_dt.replace(hour=end_hour) + timedelta(minutes=offset_min)
        return ended if now >= ended else None
    except Exception:      # noqa: BLE001 - 판정 실패 시 종전 동작(캐시 유지)
        return None


def krx_last_settled_day():
    """가장 최근 '확정된' KRX 정규장 세션 일자(YYYYMMDD).

    오늘 정규장 마감(+확정 여유 15:40)이 지났으면 오늘, 아직이면 직전 거래일이다.
    '보유한 마지막 일봉이 최신인가'를 판정할 때 쓴다.

    [Fix 2026-07-28] 이 판정에 market_today()를 쓰면 자정~개장 전(00:00~09:00)에 깨진다.
     market_today는 평일이면 아직 열리지도 않은 '오늘'을 돌려주는데, 그 시각에 존재하는
     마지막 확정 봉은 '직전 거래일'이라 `last_bar >= market_today` 비교가 항상 실패했다.
     그 결과 USE_KRX_CLOSE_AFTER_HOURS=True인데도 새벽 시간대의 표시 현재가가 KRX 확정
     종가로 고정되지 않고 마지막 NXT 체결가로 노출됐다(2026-07-28 01:13 실측:
     삼성전자 255,000 = 전날 NXT 종가). 20:00~자정에는 두 값이 같아 증상이 없었다.
    """
    try:
        if _krx_close_passed_at() is not None:
            return market_today(False)
        return _api().last_trading_day(datetime.now() - timedelta(days=1), 'KR')
    except Exception:      # noqa: BLE001 - 판정 실패 시 종전 기준으로 폴백
        return market_today(False)


def chart_overlay_enabled(is_overseas=False):
    """지금 차트 마지막 봉에 실시간가를 반영해도 되는가 (지표 전용 게이트).

    가격을 아직 조회하기 전에 확인해, 어차피 버릴 현재가 API 호출 자체를 생략하는 데 쓴다.

    [Fix 2026-07-28] 국내는 KRX 정규장(09:00~15:30)에만 반영한다 — USE_KRX_CLOSE_AFTER_HOURS와
     무관하다. 지표는 '판단'의 축이므로 언제나 KRX 확정 봉 하나로만 계산한다. 자세한 근거는
     chart_overlay_price 참조.
    [2026-09-14] KRX 애프터마켓('krx_after')도 **반영하지 않는다**. 같은 KRX 라도 정규장
     밖 체결이 확정 일봉을 덮으면 ATR → 손절폭 → 포지션 크기가 함께 흔들리는 건 NXT 와 같다.
     'skip'(정규장) 하나만 허용한다 — 이 비교를 `!= 'offhours'` 류로 느슨하게 바꾸면 안 된다.
    [2026-11-08] 해외(미국 개별 종목)는 휴장 구간에만 반영하지 않는다 — us_regular_close_fixed 참조.
     해외 지수·환율·코인은 chart_cache 가 이 게이트를 건너뛰어 종전대로 반영한다.
    """
    if is_overseas:
        return not us_regular_close_fixed()
    try:
        return _api()._nxt_quote_phase() == 'skip'
    except Exception:      # noqa: BLE001 - 판정 실패는 '정규장'으로 보고 종전 동작 유지
        return True


def balance_afhr_flpr_yn():
    """KIS 국내 잔고 조회의 AFHR_FLPR_YN — 잔고 `prpr`·평가손익이 어느 가격을 기준으로 오는가.

    [실측 2026-09-14 20:3x, 코오롱티슈진 정규장 종가 16,140 / 애프터 최종가 16,160]
      N → 16,140 (KRX 정규장 종가)   X → 16,140 (NXT, 닫혀 있어 정규장 종가)   **Y → 16,160 (통합 최종가)**
    자동매매의 손절·트레일링 판정은 잔고 `prpr` 을 현재가로 쓴다(trader 매도 분석). 종전엔 N 고정이라
    거래 종료 시간을 2000 으로 넓혀도 애프터에서 15:30 가격을 보며 판정했고, NXT 프리마켓에서는
    전일 종가를 봤다 — '트리거는 항상 실시간가'라는 전제가 잔고 경로에선 거짓이었다.
    살아있는 확장 세션(NXT 프리 · KRX 애프터)에는 Y, 휴게·정규장·야간(정규장 종가 고정 설정)에는 N.
    야간에 설정을 끈 경우(마지막 실거래가 표시)는 Y — 화면 라벨 'KRX 애프터 최종가'와 맞춘다.
    정규장에서는 Y 와 N 이 같지만 종전 값(N)을 유지한다.
    """
    try:
        phase = _api()._nxt_quote_phase()
    except Exception:      # noqa: BLE001 - 판정 실패는 종전 동작(N)
        return "N"
    if phase in ('active', 'krx_after'):
        return "Y"
    if phase == 'offhours' and not getattr(config, 'USE_KRX_CLOSE_AFTER_HOURS', True):
        return "Y"
    return "N"


def display_price_krx_fixed(is_overseas=False):
    """화면 표시 현재가를 KRX 정규장 확정 종가로 고정해야 하는가 (표시 전용 게이트).

    USE_KRX_CLOSE_AFTER_HOURS(기본 True)면 '모든 장이 끝난 뒤'(KRX 애프터마켓 20:00 종료 후·
    주말·휴장일)의 화면 현재가를 KRX **정규장** 확정 종가로 고정한다. 끄면 그 시간대에도
    '마지막 실거래가'(= 그날 KRX 애프터마켓 최종가)를 그대로 노출한다.

    살아있는 시장(NXT 프리 08:00~09:00 / KRX 정규장 / KRX 애프터 16:00~20:00)에서는 설정과
    무관하게 그 시장의 현재가를 보여준다. 15:30~16:00 은 시장이 없는 휴게라 정규장 종가에 고정한다.

    ※ 지표는 이 설정과 무관하게 항상 KRX 확정 봉으로 계산한다(chart_overlay_enabled).
    ※ 주문 가격도 이 설정과 무관하게 항상 실시간가를 쓴다(체결 보장).
    [2026-11-08] 해외(미국 개별 종목)는 휴장 구간에 정규장 종가로 고정한다 — 설정과 무관하다
     (us_regular_close_fixed). 이 설정은 국내 애프터 최종가와 정규장 종가 사이의 선택이고,
     미국은 KIS 가 주말에 애프터 최종가를 주지 않아 선택지가 하나뿐이다.
    """
    if is_overseas:
        return us_regular_close_fixed()
    try:
        phase = _api()._nxt_quote_phase()
    except Exception:      # noqa: BLE001 - 판정 실패 시 고정하지 않음(실시간가 노출)
        return False
    if phase == 'break':
        return True          # KRX 휴게(시장 없음) — 설정과 무관하게 정규장 종가
    if not getattr(config, 'USE_KRX_CLOSE_AFTER_HOURS', True):
        return False
    try:
        return phase == 'offhours'
    except Exception:      # noqa: BLE001 - 판정 실패 시 고정하지 않음(실시간가 노출)
        return False


def chart_overlay_price(price, is_overseas=False):
    """차트 마지막 봉·지표에 반영해도 되는 실시간가. 반영 불가면 0.0.

    국내는 KRX 정규장(09:00~15:30)에만 반영한다. 정규장 밖의 현재가는 NXT(대체거래소) 체결가
    이고, 이 값이 확정된 KRX 일봉의 종가를 덮어쓰면 EMA·RSI·CCI·ATR·52주 위치가 전부 함께
    흔들린다. NXT 거래량은 정규장의 수백분의 1이라 소수 체결이 봉의 종가·고가·저가를 정하는데,
    특히 ATR은 True Range를 통해 손절폭 → 포지션 크기 → 포트폴리오 리스크로 전파된다.
    과거 일봉이 전부 KRX 정규장 기준(pykrx/FDR)이므로 기준을 맞추는 쪽이 정합적이고,
    백테스트(KRX 일봉)와 실매매의 입력이 갈리지 않는다.

    실측 2026-07-24 SK텔레콤: KRX 종가 100,000 vs 애프터마켓 20:00 99,700
      → EMA5 94,805→94,705, RSI 61.8→61.54, CCI 231.6→230.10, 52주 위치 55.2%→54.8%
    (토스 캔들로 NXT가 과거 봉까지 섞였을 때는 ATR 6~15%·ADX 최대 9.45 왜곡 — krx_daily 참조)

    [Fix 2026-07-28] 종전에는 NXT 거래시간(08:00~20:00)에도 반영해, 그 시간대에 자동매매를
     운용하면 지표가 NXT 기준으로 계산됐다. '무엇을 사고팔지'는 KRX 확정 데이터로 판단하고,
     '지금 얼마인지'(손절·트레일링 트리거, 주문가)만 실시간가로 본다.

    ※ 이 게이트는 '지표' 전용이다.
      - 화면 표시 현재가: display_price_krx_fixed() 참조(설정으로 선택, NXT 장중엔 NXT가).
      - 손절·트레일링 트리거와 주문 가격: 호출부가 실시간가를 직접 쓰므로 영향 없다.
    """
    try:
        p = float(price or 0)
    except (TypeError, ValueError):
        return 0.0
    if p <= 0:
        return 0.0
    return p if chart_overlay_enabled(is_overseas) else 0.0
