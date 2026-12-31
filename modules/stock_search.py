# modules/stock_search.py
"""종목 이름으로 코드 찾기 — 관심 종목에 없는 종목까지 한투 공개 종목 파일에서 찾는다.

국내는 analysis 가 이미 받아 두는 코스피·코스닥 마스터를, 미국은 나스닥·뉴욕·아멕스 마스터를 쓴다(인증 불필요).
"""
import io
import logging
import zipfile
from collections import namedtuple
from datetime import datetime

import requests

logger = logging.getLogger(__name__)

#  market: 화면에 적는 시장 이름, marcap: 전일 시가총액(억, 미국은 파일에 없어 0)
Stock = namedtuple("Stock", "code name name_en market is_etf is_overseas marcap")

_US_URL = "https://new.real.download.dws.co.kr/common/master/{}mst.cod.zip"
_US_MARKETS = {"nas": "나스닥", "nys": "뉴욕", "ams": "아멕스"}
_KR_MARKETS = {"KOSPI": "코스피", "KOSDAQ": "코스닥"}

_CACHE = {}     # "KR"·"US" → (받은 날짜, [Stock])


def is_kr_code(text):
    """국내 종목코드 모양인가 — 숫자로 시작하는 6자리 영문·숫자(0080G0 포함)."""
    return len(text) == 6 and text.isascii() and text.isalnum() and text[0].isdigit()


def _load_kr():
    from modules import analysis
    stocks = []
    for market, label in _KR_MARKETS.items():
        rows = analysis._get_master_stock_list(market, announce_cached=False)
        if not rows:
            raise RuntimeError(f"{market} 마스터가 비어 있음")
        stocks += [Stock(r["code"], r["name"], "", label, r.get("grp") == "EF", False, r.get("marcap_eok") or 0)
                   for r in rows]
    return stocks


def _load_us():
    stocks = []
    for market, label in _US_MARKETS.items():
        res = requests.get(_US_URL.format(market), timeout=10)
        if res.status_code != 200:
            raise RuntimeError(f"{market} HTTP {res.status_code}")
        with zipfile.ZipFile(io.BytesIO(res.content)) as z:
            text = z.read(z.namelist()[0]).decode("cp949", "replace")
        #  탭 구분: [4] 티커, [6] 한글명, [7] 영문명, [8] 종류(2=주식, 3=ETF 등 상장지수상품)
        rows = [line.split("\t") for line in text.splitlines()]
        found = [Stock(r[4].strip(), r[6].strip(), r[7].strip() or r[4].strip(), label, r[8] == "3", True, 0)
                 for r in rows if len(r) > 8 and r[8] in ("2", "3")]
        if not found:
            raise RuntimeError(f"{market} 마스터에 종목이 없음")
        stocks += found
    return stocks


def load(region):
    """'KR'·'US' 전체 종목. **못 받으면 None** — 한 시장이라도 빠지면 실패로 본다. 하루 한 번 새로 받는다."""
    today = datetime.now().date()
    day, stocks = _CACHE.get(region, (None, None))
    if day == today:
        return stocks
    try:
        stocks = _load_kr() if region == "KR" else _load_us()
    except Exception as e:
        logger.warning(f"종목 이름 검색용 목록 로드 실패({region}): {e}")
        return None
    _CACHE[region] = (today, stocks)
    return stocks


def _norm(text):
    return "".join(text.split()).lower()


def search(keyword, stocks):
    """이름(한글·영문)에 검색어가 들어 있거나 코드가 같은 종목. 띄어쓰기와 대소문자는 가리지 않는다.

    순서: 이름·코드가 정확히 같은 것 → 주식 → ETF. 그 안에서는 검색어로 시작하는 이름, 시가총액 큰 순.
    """
    key = _norm(keyword)
    if not key:
        return []
    hits = []
    for s in stocks:
        name, name_en, code = _norm(s.name), _norm(s.name_en), s.code.lower()
        if key in name or key in name_en or key == code:
            starts = name.startswith(key) or name_en.startswith(key)
            hits.append(((key not in (name, code), s.is_etf, not starts, -s.marcap, s.name_en or s.name), s))
    return [s for _, s in sorted(hits, key=lambda h: h[0])]
