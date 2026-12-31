# modules/stock_search.py
"""종목 이름으로 코드 찾기 — 관심 종목에 없는 종목까지 한투 공개 종목 파일에서 찾는다.

입력 화면(ask_stock)은 종목을 직접 입력받는 모든 메뉴가 함께 쓴다(시세 분석·차트·백테스트·매매 룰·AI 진단·관심 종목·
주문·포지션 분석). 3-7 일괄 차트는 쉼표로 나눈 입력마다 resolve 를 부른다.
국내는 analysis 가 이미 받아 두는 코스피·코스닥 마스터를, 미국은 나스닥·뉴욕·아멕스 마스터를 쓴다(인증 불필요).
"""
import io
import logging
import threading
import zipfile
from collections import namedtuple
from datetime import datetime

import requests
from rich import box
from rich.markup import escape
from rich.prompt import Prompt
from rich.table import Table

import api
import config
from core import context

logger = logging.getLogger(__name__)

#  market: 화면에 적는 시장 이름, marcap: 전일 시가총액(억, 미국은 파일에 없어 0)
Stock = namedtuple("Stock", "code name name_en market is_etf is_overseas marcap")

_US_URL = "https://new.real.download.dws.co.kr/common/master/{}mst.cod.zip"
_US_MARKETS = {"nas": "나스닥", "nys": "뉴욕", "ams": "아멕스"}
_KR_MARKETS = {"KOSPI": "코스피", "KOSDAQ": "코스닥"}

CANDIDATE_MAX = 10         # 텔레그램 답장에 적는 후보의 최대 개수
SEARCH_RESULT_MAX = 20     # 이름 검색 결과를 한 화면에 보여 주는 최대 개수

_CACHE = {}     # "KR"·"US" → (받은 날짜, [Stock])
_LOAD_LOCK = threading.Lock()   # 화면과 텔레그램이 같은 파일을 동시에 받지 않게 한다


def is_kr_code(text):
    """국내 종목코드 모양인가 — 숫자로 시작하는 6자리 영문·숫자(0080G0 포함)."""
    return len(text) == 6 and text.isascii() and text.isalnum() and text[0].isdigit()


def _load_kr():
    from modules import analysis
    stocks = []
    for market, label in _KR_MARKETS.items():
        rows = analysis._get_master_stock_list(market, quiet=True)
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
    if not _LOAD_LOCK.acquire(timeout=30):
        logger.warning(f"종목 이름 검색용 목록 로드 실패({region}): 다른 스레드가 30초 넘게 받는 중")
        return None
    try:
        day, stocks = _CACHE.get(region, (None, None))
        if day != today:
            stocks = _load_kr() if region == "KR" else _load_us()
            _CACHE[region] = (today, stocks)
        return stocks
    except Exception as e:
        logger.warning(f"종목 이름 검색용 목록 로드 실패({region}): {e}")
        return None
    finally:
        _LOAD_LOCK.release()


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


def find_exact(texts):
    """이름(한글·영문)이나 코드가 정확히 같은 종목들. {입력: [Stock]}. 화면을 쓰지 않는다."""
    keys = {_norm(text): text for text in texts}
    found = {text: [] for text in texts}
    for s in (load("KR") or []) + (load("US") or []):
        for key in {_norm(s.name), _norm(s.name_en), s.code.lower()} & keys.keys():
            found[keys[key]].append(s)
    return found


def candidates_text(keyword, usage):
    """하나로 정하지 못한 입력에 대한 텔레그램 답장. usage 는 다시 보낼 명령으로, <종목> 자리에 코드가 들어간다.

    '/signal_<종목>' 처럼 붙여 쓰는 단축 명령이면 후보마다 눌러서 보낼 수 있게 적는다."""
    kr, us = load("KR"), load("US")
    if kr is None and us is None:
        return f"⚠️ '{keyword}' 종목을 찾을 수 없습니다.\n종목 목록을 받지 못해 이름으로 찾을 수 없습니다. 종목코드로 입력해주세요."
    note = ("\n(미국 종목 목록을 받지 못해 국내 종목만 검색했습니다)" if us is None else
            "\n(국내 종목 목록을 받지 못해 미국 종목만 검색했습니다)" if kr is None else "")
    found = search(keyword, (kr or []) + (us or []))
    if not found:
        return f"⚠️ '{keyword}' 종목을 찾을 수 없습니다.{note}"

    def token(s):
        #  KT·SK·GS 는 코드를 보내도 국내 회사 이름과 다시 겹친다 — 파일의 이름을 보내게 한다.
        clash = s.is_overseas and any(k.name.upper() == s.code for k in kr or [])
        return "".join(s.name.split()) if clash else s.code

    def command(s):
        #  텔레그램은 영문·숫자·밑줄까지만 누를 수 있는 명령으로 본다. BRK/B 나 이름은 띄어 써서 보내게 한다.
        t = token(s)
        return (usage if t.isascii() and t.isalnum() else usage.replace("_<", " <").replace("_", " ")).replace("<종목>", t)

    shown = found[:CANDIDATE_MAX]
    lines = [f"• {s.name_en if s.is_overseas else s.name} ({s.market}{' ETF' if s.is_etf else ''})\n   {command(s)}" for s in shown]
    if len(found) > len(shown):
        lines.append(f"외 {len(found) - len(shown)}개 — 이름을 더 길게 입력하면 좁혀집니다")
    return (f"🔍 '{keyword}' 검색 결과 {len(found)}개입니다. 아래 명령을 누르거나 그대로 보내주세요.{note}\n\n" + "\n".join(lines))


def _load_with_status():
    with config.console.status("[cyan]종목 목록 확인 중...[/cyan]"):
        return load("KR"), load("US")


def _find_by_name(text):
    """입력을 종목 이름으로 찾는다. 후보 목록을 주고, **입력이 코드라 바로 조회하면 되면 None**이다."""
    parts = text.split()
    if is_kr_code(parts[-1]):
        return None                     # '005930' 또는 '삼성전자 005930'

    kr, us = _load_with_status()

    ticker = parts[-1].upper()
    is_ticker = any(s.code == ticker for s in us or [])
    if len(parts) == 1 and text.isascii():
        #  KT·SK·GS 처럼 국내 회사 이름이기도 한 티커는 어느 쪽인지 알 수 없으므로 목록에서 고르게 한다.
        same_kr_name = any(s.name.upper() == ticker for s in kr or [])
        if is_ticker and not same_kr_name:
            return None
        if us is None and not same_kr_name:
            config.console.print("[yellow]미국 종목 목록을 받지 못해 입력한 값을 티커로 보고 조회합니다.[/yellow]")
            return None

    if kr is None and us is None:
        config.console.print("[yellow]종목 목록을 받지 못해 이름으로 찾을 수 없습니다. 종목코드로 입력해주세요.[/yellow]")
        return []
    if us is None:
        config.console.print("[yellow]미국 종목 목록을 받지 못해 국내 종목만 검색했습니다.[/yellow]")
    elif kr is None:
        config.console.print("[yellow]국내 종목 목록을 받지 못해 미국 종목만 검색했습니다.[/yellow]")

    found = search(text, (kr or []) + (us or []))
    if not found and len(parts) > 1 and is_ticker and not text.isascii():
        return None                     # '내가 붙인 이름 NVDA'. 영문뿐이면 'LG CNS' 같은 이름이라 티커로 읽지 않는다
    if not found and len(parts) == 1 and text.isascii():
        #  ^GSPC·BTC-USD·갓 상장한 종목처럼 파일에 없는 티커도 있다.
        config.console.print(f"[yellow]'{escape(text)}' 은(는) 종목 목록에 없어 티커로 보고 조회합니다.[/yellow]")
        return None
    if not found:
        config.console.print(f"[yellow]'{escape(text)}' 검색 결과가 없습니다.[/yellow]")
    return found


def _find_registered(text):
    """관심 종목에 등록된 이름과 같으면 ask_stock 의 반환값. 영문 한 단어는 티커일 수 있어 보지 않는다."""
    if text.isascii() and len(text.split()) == 1:
        return None
    for group, key in enumerate(("stocks_kr", "etfs_kr", "stocks_us", "etfs_us"), 1):
        for item in config.session.stock_data.get(key, []):
            if item["name"].lower() == text.lower():
                return item["code"], item["name"], group > 2, str(group)
    return None


def resolve(text, prefer_watchlist=False, enter_label="다시 검색"):
    """입력 하나를 종목으로 바꾼다. 이름이면 목록에서 고르게 한다.

    (코드, 이름 또는 '', 해외 여부, 그룹 기본 번호)를 준다. 못 찾았거나 목록에서 Enter 면 (), 취소(b·q)면 None.
    prefer_watchlist=True 면 관심 종목에 등록된 이름과 똑같이 넣었을 때 목록 없이 그 종목을 준다."""
    registered = _find_registered(text) if prefer_watchlist else None
    if registered:
        context.USER_ACTION_BREADCRUMB.append(f"[종목조회] {registered[1]} ({registered[0]})")
        return registered

    found = _find_by_name(text)
    if found is None:
        context.USER_ACTION_BREADCRUMB.append(f"[종목조회] {text}")
        parts = text.split()
        code = parts[-1].upper()
        return code, " ".join(parts[:-1]), not is_kr_code(code), "1"
    if not found:
        config.console.print()
        return ()

    shown = found[:SEARCH_RESULT_MAX]
    config.console.print(f"'{escape(text)}' 검색 결과 {len(found)}개\n")
    table = Table(box=box.ROUNDED)
    table.add_column("번호", justify="right", no_wrap=True)
    table.add_column("종목명", overflow="fold")
    for header in ("코드", "시장", "구분"):
        table.add_column(header, no_wrap=True)
    for i, s in enumerate(shown, 1):
        #  해외 종목은 한글로 찾아도 영문 이름으로 보여 준다(2026-12-31 운용자 지시).
        table.add_row(str(i), escape(s.name_en if s.is_overseas else s.name), s.code, s.market, "ETF" if s.is_etf else "주식")
    config.console.print(table)
    if len(found) > len(shown):
        config.console.print(f"[dim]외 {len(found) - len(shown)}개 — 이름을 더 길게 입력하면 좁혀집니다[/dim]")
    config.console.print()

    while True:
        sel = Prompt.ask(f"번호 선택 [dim]({enter_label}: Enter, 이전: b, 메인: q)[/dim]",
                         default="", show_default=False).strip()
        config.console.print()
        if sel.lower() in ['b', 'q']: return None
        if not sel: return ()
        if sel.isdecimal() and 1 <= int(sel) <= len(shown):
            s = shown[int(sel) - 1]
            name = s.name
            if s.is_overseas:
                #  티커를 직접 넣었을 때와 같은 이름(NVIDIA Corporation). 못 찾으면 코드가 그대로 온다 → 파일의 영문명.
                name = api.get_stock_name_by_code(s.code, True)
                if not name or name == s.code: name = s.name_en
            context.USER_ACTION_BREADCRUMB.append(f"[종목조회] {name} ({s.code})")
            return s.code, name, s.is_overseas, str(1 + s.is_etf + 2 * s.is_overseas)
        config.console.print("[red]올바른 번호를 입력해주세요.[/red]\n")


def ask_stock(prefer_watchlist=False, extra_codes=(), hint=""):
    """종목명·코드를 물어 resolve 의 결과를 준다. 정해질 때까지 다시 묻고, 취소하면 None.

    extra_codes 는 종목이 아닌데도 받는 코드(KRXGOLD 등)다. 찾지 않고 그대로 돌려준다. hint 는 질문 뒤 안내다."""
    while True:
        text = Prompt.ask(f"종목명 또는 종목코드(6자리/티커){hint} [dim](이전: b, 메인: q)[/dim]").strip()
        config.console.print()
        if text.lower() in ['b', 'q']: return None
        if not text:
            config.console.print("[yellow]종목명이나 종목코드를 입력해주세요.[/yellow]\n")
            continue
        logger.info(f"운영자 실행: {' - '.join(context.USER_ACTION_BREADCRUMB + [f'[종목조회] {text}'])}")
        extra = "".join(text.split()).upper()
        if extra in extra_codes:
            context.USER_ACTION_BREADCRUMB.append(f"[종목조회] {text}")
            return extra, "", False, "1"
        picked = resolve(text, prefer_watchlist)
        if picked != ():
            return picked


def split_codes(text):
    """'005930 000660 NVDA' 처럼 **띄어쓰기로 늘어놓은 코드들**이면 그 목록, 이름이면 None.

    'KODEX 200' 처럼 띄어쓰기가 든 이름과 구분한다 — 이름이 정확히 맞으면 이름, 모두 아는 코드면 코드다."""
    parts = text.upper().split()
    if len(parts) < 2 or not text.isascii():
        return None
    if all(is_kr_code(p) for p in parts):
        return parts
    kr, us = _load_with_status()
    tickers = {s.code for s in us or []}
    found = search(text, (kr or []) + (us or []))
    if any(_norm(text) in (_norm(s.name), _norm(s.name_en)) for s in found):
        return None
    if all(is_kr_code(p) or p in tickers for p in parts):
        return parts
    #  파일에 없는 티커(^GSPC·BTC-USD)는 기호나 숫자가 든 것만 코드로 본다. 글자뿐이면 'LG CNS' 같은 이름일 수 있다.
    if not found and (us is None or all(p in tickers or not p.isalpha() for p in parts)):
        return parts
    return None
