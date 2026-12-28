"""종목 속성 판별 — NXT(대체거래소) 취급 여부와 국내 ETF/ETN 구분.

주문 경로(SOR)와 시세 경로가 종목 성격에 따라 갈리므로, 그 판별을 한곳에 모은다.
NXT 마스터는 하루 한 번 내려받아 메모리에 두며, 로드 실패 시에는 쿨다운을 두고 재시도한다
(주문마다 내려받기로 붙잡히지 않게).
"""
import io
import logging
import threading
import time
import zipfile
from datetime import datetime, timedelta
import requests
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

# [추가] 대체거래소(NXT) 관련 마스터 파일 캐시
_NXT_TRADEABLE_CACHE = set()
_NXT_REJECTED_CACHE = set()           # SOR 주문이 실제로 거부된 종목(증권사 응답으로 학습)
_NXT_MASTER_LOADED = False
_NXT_MASTER_DAY = None                # 지금 목록을 받은 날(_nxt_master_day)
_NXT_MASTER_LOCK = threading.RLock()
_NXT_MASTER_RETRY_AT = 0.0            # 로드 실패 시 다음 재시도가 허용되는 시각(epoch)
NXT_MASTER_RETRY_COOLDOWN = 300.0     # 실패 후 재시도 간격(초). 주문마다 5초씩 붙잡히지 않게 한다.
#  한투 공개 종목 마스터(인증 불필요). kospi_code.mst 와 같은 자리에 있고 행 모양도 같다(앞 9바이트가 코드).
_NXT_MASTER_URLS = ("https://new.real.download.dws.co.kr/common/master/nxt_kospi_code.mst.zip",
                    "https://new.real.download.dws.co.kr/common/master/nxt_kosdaq_code.mst.zip")


def _nxt_master_day():
    """오늘 쓸 목록의 날짜. 파일은 07:35 에 새로 만들어지므로 07:40 에 날을 넘긴다(프리마켓은 08:00)."""
    return (datetime.now() - timedelta(hours=7, minutes=40)).date()


def _download_nxt_codes(url):
    """마스터 하나의 종목 코드 집합. 못 받거나 종목이 하나도 없으면 예외."""
    res = requests.get(url, timeout=5)
    if res.status_code != 200:
        raise RuntimeError(f"HTTP {res.status_code}")
    with zipfile.ZipFile(io.BytesIO(res.content)) as z:
        lines = z.read(z.namelist()[0]).splitlines()
    codes = {line[:9].decode("ascii", "ignore").strip() for line in lines}
    codes = {c for c in codes if len(c) == 6 and c[0].isdigit()}
    if not codes:
        raise RuntimeError("응답에 종목 코드가 없음")
    return codes


def load_nxt_master():
    """한투 NXT 종목 마스터(코스피·코스닥)를 내려받아 거래 가능 종목 코드를 캐시한다. 하루 한 번 새로 받는다.

    [출처 · 2026-12-28] 종전에 부르던 nxt-master 조회(CTCA0703C)는 도입 이래 늘 HTTP 404 라 전 종목이
     'NXT 가능'이었다. 이 파일은 실제 NXT 시세와 맞는다(593종목 중 592종목에 그날 NXT 거래량 있음,
     파일에 없는 거래대금 상위 240종목은 0).
    [두 시장 모두] 하나라도 못 받으면 실패다. 한쪽만 담으면 다른 시장 전체가 'NXT 불가'로 굳는다.
     실패하면 직전 목록을 그대로 쓰고, 목록이 없으면 is_nxt_tradeable 이 전 종목 True 를 돌려준다.

    [실패 처리] 종전에는 실패해도 finally에서 _NXT_MASTER_LOADED를 True로 못 박아
     프로세스 수명 내내 재시도하지 않았고, 실패 로그도 debug 레벨이라 기본 설정
     (FILE_DEBUG_LEVEL=INFO)에서는 파일에 남지도 않았다. 캐시가 빈 상태에서
     is_nxt_tradeable은 전 종목 True를 돌려주므로 NXT 미지원 종목(ETF 등)에도 SOR이
     붙어 주문이 APBK3026으로 거부된다 — 매수뿐 아니라 **보유 종목의 매도까지** 같은
     경로라 청산이 막힌다. 기동 시 5초 타임아웃 한 번으로 그 상태가 결정되는데 아무도
     모른다는 것이 문제였다(라즈베리파이는 패키지 적용으로 수시로 재시작된다).
     → 성공했을 때만 완료로 표시하고, 실패는 경고로 남긴 뒤 쿨다운 후 다시 시도한다.
    """
    global _NXT_MASTER_LOADED, _NXT_MASTER_DAY, _NXT_MASTER_RETRY_AT
    with _NXT_MASTER_LOCK:
        day = _nxt_master_day()
        if _NXT_MASTER_LOADED and _NXT_MASTER_DAY == day: return
        if time.time() < _NXT_MASTER_RETRY_AT: return   # 쿨다운 중

        try:
            codes = set().union(*[_download_nxt_codes(url) for url in _NXT_MASTER_URLS])
        except Exception as e:
            # [가시화] debug가 아니라 warning — 이 상태에서는 NXT 미지원 종목의 주문(매도 포함)이
            #  거래소 코드 오배정으로 거부될 수 있으므로 운영자가 로그에서 볼 수 있어야 한다.
            _NXT_MASTER_RETRY_AT = time.time() + NXT_MASTER_RETRY_COOLDOWN
            state = ("직전 목록을 계속 씁니다." if _NXT_TRADEABLE_CACHE else
                     "거래소 코드를 SOR로 낙관 배정합니다. 미지원 종목은 주문 거부 후 KRX로 자동 재시도됩니다.")
            logger.warning(f"NXT 마스터 파일 로드 실패 ({e}) — {state} "
                           f"{int(NXT_MASTER_RETRY_COOLDOWN)}초 뒤 마스터를 다시 받습니다.")
            return

        #  읽는 쪽은 락을 잡지 않는다. 비웠다 채우면 그 틈에 '목록 없음 = 전 종목 가능'으로 읽힌다.
        _NXT_TRADEABLE_CACHE.update(codes)
        _NXT_TRADEABLE_CACHE.intersection_update(codes)
        _NXT_MASTER_LOADED, _NXT_MASTER_DAY, _NXT_MASTER_RETRY_AT = True, day, 0.0
        logger.info(f"NXT 거래 가능 종목 마스터 파일 로드 완료 ({len(codes)}종목)")

def is_nxt_tradeable(code):
    """NXT 거래 대상 종목 여부를 확인합니다."""
    if not _NXT_MASTER_LOADED or _NXT_MASTER_DAY != _nxt_master_day():
        load_nxt_master()

    # 0. SOR 주문이 실제로 거부됐던 종목은 마스터보다 증권사 응답을 믿는다.
    if code in _NXT_REJECTED_CACHE:
        return False

    # 1. 마스터 파일이 정상 로드되어 캐시에 종목이 있는 경우
    if _NXT_TRADEABLE_CACHE:
        return code in _NXT_TRADEABLE_CACHE
        
    # 2. 마스터 로드에 실패했거나 미지원 상태일 경우
    # 안전장치로 일단 일반 주식은 모두 통과시킵니다 (오류로 매매 못하는 것 방지).
    # 이 낙관 배정으로 NXT 미지원 종목이 거부되면 place_order가 KRX로 1회 재시도한다.
    return True

# [추가] 국내 ETF/ETN 판정용 캐시 및 브랜드/키워드 목록
#  - 관심목록(etfs_kr)에 없더라도 보유 중인 ETF/ETN을 식별하기 위함.
#  - 1GB 라즈베리파이 운영 및 모의투자 API 한계를 고려해 매 주기 API 호출 대신
#    관심목록 + 종목명 브랜드/키워드 휴리스틱으로 판정하고 코드 단위로 캐시한다.
_ETF_ETN_CACHE = {}
_KR_ETF_BRANDS = (
    "KODEX", "TIGER", "KBSTAR", "ARIRANG", "KOSEF", "HANARO", "ACE", "SOL",
    "PLUS", "RISE", "TIMEFOLIO", "KOACT", "WOORI", "BNK", "FOCUS", "TREX",
    "KCGI", "VITA", "KINDEX", "에셋플러스", "마이다스", "히어로즈", "마이티",
)
_KR_ETF_ETN_KEYWORDS = ("레버리지", "인버스", "ETN", "ETF", "선물")

def is_domestic_etf_etn(code, name=""):
    """국내 보유/관심 종목이 ETF/ETN인지 판정한다.
    1) 관심목록(etfs_kr) 등록 여부, 2) 종목명 브랜드 프리픽스/키워드 휴리스틱.
    결과는 코드 단위로 캐시한다. (해외 종목은 호출 측에서 사전 제외)"""
    if not code:
        return False
    if code in _ETF_ETN_CACHE:
        return _ETF_ETN_CACHE[code]

    result = False
    judged = False        # 실제로 **판정 근거를 가지고** 결론에 이르렀는가
    try:
        # 1) 관심목록(국내 ETF)에 등록된 경우
        sd = getattr(config.session, 'stock_data', None) if config.session else None
        etfs = sd.get('etfs_kr', []) if sd else []
        if any(e.get('code') == code for e in etfs):
            result = True
            judged = True
        else:
            # 2) 종목명 기반 휴리스틱 (브랜드 프리픽스 또는 ETF/ETN/레버리지 등 키워드)
            nm = (name or "").upper().replace(" ", "")
            if nm:
                judged = True     # 이름이 있어야 휴리스틱이 성립한다
                if (any(nm.startswith(b) for b in _KR_ETF_BRANDS)
                        or any(k in nm for k in _KR_ETF_ETN_KEYWORDS)):
                    result = True
    except Exception:
        return False              # 판정 못 했다 — 캐시하지 않는다(다음 호출에 다시 본다)

    #  [Fix 2026-09-06] **이름 없이 얻은 False 를 캐시에 굳히지 않는다.**
    #   이 함수는 name 없이도 불린다(api/toss.py 의 KRX 단독 판정). 그때 휴리스틱은
    #   성립할 수 없어 무조건 False 가 나오는데, 종전에는 그것을 코드 단위로 캐시했다.
    #   그 뒤 **이름을 주고 물어도 캐시된 False 가 돌아온다** — 프로세스가 살아 있는
    #   동안 계속. 실측: is_domestic_etf_etn('069500') → False, 이어서
    #   is_domestic_etf_etn('069500','KODEX 200') → False.
    #   결과는 호가 격자다 — ETF·ETN 은 2,000원 이상 5원 단일인데 주권 표로 반올림하면
    #   주문가가 어긋난다(실측: 74,321원 → 주권표 74,300 / ETF표 74,320, 20원 차이).
    #   손절 예약이라면 그만큼 체결이 늦어진다([[etf-tick-size]]).
    #   판정 근거가 있었을 때만 기억한다.
    if judged:
        _ETF_ETN_CACHE[code] = result
    return result
