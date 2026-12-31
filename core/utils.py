# utils.py
from rich.prompt import Prompt
import logging
import config
from core import context # [추가]
from core import constants
import functools
from contextlib import closing
from rich.table import Table
from rich.progress import Progress, SpinnerColumn, BarColumn, TextColumn
import os
import re
import sqlite3
import time
import unicodedata
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)


def is_overseas_code(code):
    """종목코드 형태로 해외 여부를 판단한다 (국내는 6자리 숫자).

    [SSOT] 같은 한 줄이 여러 모듈에 흩어져 있었다. 판정이 갈리면 해외 종목의 가격 표기
    (달러/원)와 거래일 귀속이 모듈마다 달라진다 — 값이 그럴듯해서 눈에 잘 안 띈다.
    """
    code = (code or '').strip()
    return not (len(code) == 6 and code.isdigit())


# 6자리 숫자가 아니면서도 **원화로 값이 매겨지는** 코드들. is_overseas_code 는 '시세 소스와
#  거래일' 축이라 이들을 해외로 본다(맞다 — KIS 국내 주식 API 로는 뽑을 수 없다). 하지만
#  표기 통화는 다른 축이다: KRX 금현물은 원/g, 국내 지수는 포인트다. 두 축을 한 함수로
#  답하게 두면 원화 값에 $ 가 붙는다(2026-09-03 텔레그램 청산선에서 실제로 그랬다).
KRW_QUOTED_CODES = {
    "^KRXGOLD",                                  # KRX 금현물(원/g)
    "^KS11", "^KS200", "^KQ11", "^KQ150",        # 국내 지수
    "^K200FUT", "^VKOSPI",                       # 코스피200 선물·변동성
}


def is_usd_quoted(code):
    """가격을 달러로 적어야 하는 코드인가. (통화 축 — 거래일 축인 is_overseas_code 와 다르다)"""
    return is_overseas_code(code) and (code or '').strip().upper() not in KRW_QUOTED_CODES


def market_today(is_overseas=False):
    """실시간 현재가 반영 시 '당일' 판정에 쓰는 시장 기준일(YYYYMMDD 문자열).

    api.market_today로 위임한다: 국내는 KST, 해외(미국)는 ET 기준이며 주말·공휴일(휴장일)이면
    직전 거래일을 반환한다. indicators.apply_realtime_price()에 넘겨, 당일 일봉이 아직 없을 때만
    당일 봉을 새로 추가하고 비거래일엔 마지막 거래일 봉을 덮어쓰게 한다(가짜 봉 방지).
    """
    import api      # 지연 임포트 — core 는 상위 계층을 import 시점에 끌어오지 않는다
    return api.market_today(is_overseas)

def get_common_headers(tr_id):
    # [수정] 컨텍스트에 따라 적절한 앱 키/시크릿 선택
    use_auto = getattr(context.trade_context, 'use_auto_account', False)
    if use_auto and config.session.auto_app_key:
        app_key = config.session.auto_app_key
        app_secret = config.session.auto_app_secret
    else:
        app_key = config.session.real_app_key
        app_secret = config.session.real_app_secret

    import api      # 지연 임포트 — core 는 상위 계층을 import 시점에 끌어오지 않는다
    return {
        "Content-Type": "application/json",
        "authorization": f"Bearer {api.get_current_token()}",
        "appKey": app_key,
        "appSecret": app_secret,
        "tr_id": tr_id
    }

def get_tr_id(market, category, action):
    """constants.TR_ID_CONFIG에서 TR_ID를 반환하는 헬퍼 함수"""
    try:
        return constants.TR_ID_CONFIG[market][category][action]
    except KeyError:
        return ""

# 원/달러 환율의 타당 범위. 이 밖의 값은 '조회에 성공한 척하는 실패'로 본다.
#  넉넉히 잡는다 — 좁게 잡아 정상 환율을 거르면 그것이 더 나쁘다.
EXCHANGE_RATE_MIN = 500.0
EXCHANGE_RATE_MAX = 5000.0

# 기본값 폴백을 알리는 로그의 중복 억제(초). 이 함수는 화면·자산집계에서 자주 불린다.
_FX_FALLBACK_LOG_INTERVAL = 600.0
_fx_fallback_last_log = 0.0

# [마지막 성공 환율 · 2026-10-05] 두 원천이 모두 실패하면 고정 기본값보다 **최근에 실제로 받은 환율**이
#  훨씬 정확하다(원/달러는 하루 1% 안팎 움직인다). 다만 기한 없이 쓰면 그것도 낡은 값이므로 이 시간
#  안에서만 쓰고, 넘으면 종전대로 기본값 + 경고다. 프로세스 메모리에만 둔다(재기동 직후 장애는 드물다).
FX_LAST_GOOD_MAX_AGE_SEC = 24 * 3600
_fx_last_good = {"rate": None, "ts": 0.0}


def _remember_fx(rate):
    _fx_last_good["rate"], _fx_last_good["ts"] = rate, time.time()
    return rate


def _plausible_fx(value):
    """환율로 쓸 수 있는 값인가. 못 쓰면 None.

    [왜 범위를 보는가] 종전에는 조회가 값을 돌려주기만 하면 그대로 썼다. 0·음수·NaN 이
     와도 통과하는데, 이 값은 해외 평가액을 원화로 환산하는 계수다 — 0 이면 해외 자산이
     **통째로 사라진 것처럼** 보이고, 그 총자산은 일일 손실 차단기의 분모이자 포지션
     사이징의 기준이며 드로다운 고점(HWM)의 재료다. 자산이 갑자기 준 것으로 읽히면
     가짜 드로다운·가짜 출금 감지까지 연쇄한다([[daily-asset-baseline-transfers]]).
    """
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if v != v:                      # NaN
        return None
    if not (EXCHANGE_RATE_MIN <= v <= EXCHANGE_RATE_MAX):
        return None
    return v


def get_exchange_rate():
    """실시간 원/달러 환율. 못 구하면 config.DEFAULT_EXCHANGE_RATE.

    [왜 폴백을 알리는가] 이 값은 화면 숫자가 아니라 **판정의 계수**다(위 _plausible_fx 참조).
     종전에는 두 경로가 모두 실패해도 두 except 가 조용히 pass 하고 기본값이 나갔다 —
     DEBUG/TRACE 를 켜지 않으면 아무 흔적도 없었다. 고정 환율로 자산을 재고 있다는 사실은
     운영자가 알아야 한다. 다만 이 함수는 자주 불리므로 로그는 10분에 한 번으로 묶는다.
    """
    global _fx_fallback_last_log

    try:
        # yfinance 조회. [2026-12-21] 그 앞의 TradingView 경로(tradingview_screener.get_all_indicators)는
        #  패키지에 없는 함수라 2026-04-05 도입 때부터 늘 ImportError 로 조용히 건너뛰어졌다 — 지웠다.
        import api      # 지연 임포트 — core 는 상위 계층을 import 시점에 끌어오지 않는다
        raw = api.yf_ticker_call("KRW=X", lambda t: getattr(t.fast_info, 'last_price', None))
        if raw:
            rate = _plausible_fx(raw)
            if rate is not None:
                if config.SCREEN_DEBUG_LEVEL == "TRACE":
                    config.console.print(f"[dim magenta][TRACE] RES (yfinance) | Rate: {rate:.2f}[/dim magenta]")
                elif config.SCREEN_DEBUG_LEVEL == "DEBUG":
                    config.console.print(f"[dim magenta][DEBUG] RES (yfinance) | Rate: {rate} | Raw: {raw}[/dim magenta]")
                return _remember_fx(rate)
            logger.warning(f"[환율] yfinance 응답이 환율로 쓸 수 없는 값입니다: {raw!r}")
    except Exception as e:
        if config.SCREEN_DEBUG_LEVEL in ["TRACE", "DEBUG"]:
            config.console.print(f"[dim red][TRACE] RES (yfinance) | Error: {e}[/dim red]")

    now = time.time()
    last_rate, last_ts = _fx_last_good["rate"], _fx_last_good["ts"]
    if last_rate is not None and now - last_ts <= FX_LAST_GOOD_MAX_AGE_SEC:
        if now - _fx_fallback_last_log > _FX_FALLBACK_LOG_INTERVAL:
            _fx_fallback_last_log = now
            logger.warning(f"[환율] 원/달러 환율 조회 실패 — {int((now - last_ts) // 60)}분 전에 받은 "
                           f"{last_rate:,.2f}원으로 해외 자산을 환산합니다(기한 "
                           f"{FX_LAST_GOOD_MAX_AGE_SEC // 3600}시간).")
        return last_rate
    if now - _fx_fallback_last_log > _FX_FALLBACK_LOG_INTERVAL:
        _fx_fallback_last_log = now
        logger.warning(
            f"[환율] 원/달러 환율을 조회하지 못해 기본값 {config.DEFAULT_EXCHANGE_RATE:,.2f}원으로 "
            f"해외 자산을 환산합니다 — 실제 환율과 벌어지면 총자산·손실률·드로다운이 함께 어긋납니다.")
    return config.DEFAULT_EXCHANGE_RATE

# ==========================================================
# [추가] 종목 메모 DB 관리 기능
# ==========================================================
def init_memo_db():
    try:
        with closing(sqlite3.connect(config.DB_FILE_PATH)) as conn, conn:
            cursor = conn.cursor()
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS stock_memo_entries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    code TEXT,
                    name TEXT,
                    memo TEXT,
                    updated_at TEXT
                )
            """)
            
            # 기존 stock_memos 테이블이 있다면 데이터 마이그레이션 후 삭제
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='stock_memos'")
            if cursor.fetchone():
                cursor.execute("SELECT code, name, memo, updated_at FROM stock_memos")
                old_memos = cursor.fetchall()
                if old_memos:
                    for old_m in old_memos:
                        cursor.execute("INSERT INTO stock_memo_entries (code, name, memo, updated_at) VALUES (?, ?, ?, ?)", old_m)
                cursor.execute("DROP TABLE stock_memos")
                
            conn.commit()
    except Exception as e:
        logger.error(f"메모 DB 초기화 오류: {e}")

def get_stock_memos(code):
    try:
        init_memo_db()
        with closing(sqlite3.connect(config.DB_FILE_PATH)) as conn, conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("SELECT id, name, memo, updated_at FROM stock_memo_entries WHERE code = ? ORDER BY updated_at DESC", (code,))
            rows = cursor.fetchall()
            return [dict(row) for row in rows]
    except Exception as e:
        logger.error(f"메모 DB 로드 오류: {e}")
    return []

def get_all_stock_memos():
    try:
        init_memo_db()
        with closing(sqlite3.connect(config.DB_FILE_PATH)) as conn, conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute("SELECT id, code, name, memo, updated_at FROM stock_memo_entries ORDER BY updated_at DESC")
            rows = cursor.fetchall()
            return [dict(row) for row in rows]
    except Exception as e:
        logger.error(f"메모 DB 전체 로드 오류: {e}")
    return []

def add_stock_memo(code, name, memo_text):
    try:
        init_memo_db()
        with closing(sqlite3.connect(config.DB_FILE_PATH)) as conn, conn:
            cursor = conn.cursor()
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            cursor.execute("INSERT INTO stock_memo_entries (code, name, memo, updated_at) VALUES (?, ?, ?, ?)", (code, name, memo_text, now_str))
            conn.commit()
            return True
    except Exception as e:
        logger.error(f"메모 DB 추가 오류: {e}")
        return False

def update_stock_memo(memo_id, memo_text):
    try:
        init_memo_db()
        with closing(sqlite3.connect(config.DB_FILE_PATH)) as conn, conn:
            cursor = conn.cursor()
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            cursor.execute("UPDATE stock_memo_entries SET memo = ?, updated_at = ? WHERE id = ?", (memo_text, now_str, memo_id))
            conn.commit()
            return True
    except Exception as e:
        logger.error(f"메모 DB 수정 오류: {e}")
        return False

#  [Fix 2026-09-07] 두 함수의 반환은 **세 가지**를 구분해야 한다: 지웠다 / 지울 것이
#   없었다 / 지웠는지 모른다. 종전 계약은 True·False 둘뿐이었고, 그 둘이 실제 의미와
#   어긋나 있었다(셋 다 실측 재현):
#     · 없는 ID 를 지워도 DELETE 는 0행에 성공하므로 True → "🗑 메모(ID: 999999)가
#       삭제되었습니다" (없던 것을 지웠다고 답한다)
#     · DB 오류면 False → "⚠️ 메모 삭제 실패. (존재하지 않는 ID)" (ID 는 실재하는데
#       엉뚱한 이유를 댄다 — 사용자는 ID 를 다시 찾아 헤맨다)
#     · 전체 삭제는 아예 반환을 보지 않아 DB 오류에도 "모든 메모가 삭제되었습니다"
#       (실측: 메모 1건이 그대로 남아 있는데 그렇게 답한다)
#   지운 행 수를 돌려주고, 실패는 None(=모른다)으로 올린다. 0 과 None 은 다르다
#   ([[unknown-vs-empty]]).
def delete_stock_memo_by_id(memo_id):
    """지운 행 수를 돌려준다. 0 = 그런 메모가 없었다, None = DB 오류(지웠는지 모른다)."""
    try:
        init_memo_db()
        with closing(sqlite3.connect(config.DB_FILE_PATH)) as conn, conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM stock_memo_entries WHERE id = ?", (memo_id,))
            conn.commit()
            return cursor.rowcount
    except Exception as e:
        logger.error(f"메모 DB 삭제 오류: {e}")
    return None

def delete_all_stock_memos(code):
    """지운 행 수를 돌려준다. 0 = 메모가 없었다, None = DB 오류(지웠는지 모른다)."""
    try:
        init_memo_db()
        with closing(sqlite3.connect(config.DB_FILE_PATH)) as conn, conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM stock_memo_entries WHERE code = ?", (code,))
            conn.commit()
            return cursor.rowcount
    except Exception as e:
        logger.error(f"메모 DB 전체 삭제 오류: {e}")
    return None

def get_memo_codes():
    """메모가 존재하는 종목 코드 목록 반환 (마킹용)"""
    try:
        init_memo_db()
        with closing(sqlite3.connect(config.DB_FILE_PATH)) as conn, conn:
            cursor = conn.cursor()
            cursor.execute("SELECT DISTINCT code FROM stock_memo_entries")
            return set(row[0] for row in cursor.fetchall())
    except Exception as e:
        logger.error(f"메모 DB 목록 조회 오류: {e}")
    return set()

def clear_screen():
    """config 설정에 따라 터미널 화면을 지웁니다."""
    if getattr(config, 'CLEAR_SCREEN_ON_MENU', False):
        # 1-depth 메뉴까지만 화면을 지우고, 그 이하 단계(세부 작업)에서는 이전 출력 내용을 유지합니다.
        breadcrumb = getattr(context, 'USER_ACTION_BREADCRUMB', [])
        if len(breadcrumb) <= 1:
            os.system('cls' if os.name == 'nt' else 'clear')

def pause():
    """화면 자동 지우기 설정이 켜져 있을 때, 사용자가 결과를 확인할 수 있도록 대기합니다."""
    if getattr(config, 'CLEAR_SCREEN_ON_MENU', False):
        config.console.print()
        config.console.print("[dim]엔터를 누르면 메뉴로 돌아갑니다...[/dim]")
        input()

def print_breadcrumb():
    """현재 메뉴 경로를 출력합니다."""
    if getattr(context, 'USER_ACTION_BREADCRUMB', None) and context.USER_ACTION_BREADCRUMB:
        path_str = " > ".join(context.USER_ACTION_BREADCRUMB)
        
        # 1-Depth 메뉴일 때만 박스형 헤더 적용, 그 이상은 심플하게 표시
        if len(context.USER_ACTION_BREADCRUMB) == 1:
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            if getattr(config.session, 'is_paper', False):
                env_str = "[가상투자]"; env_color = "cyan"
            elif config.session.is_toss:
                env_str = "[토스증권]"; env_color = "magenta"
            else:
                #  [Fix 2026-09-06] 이 줄이 분기 **밖**에 있어 무엇으로 떴든 항상
                #   "[한투증권]"(빨강)으로 덮였다. 모든 1-Depth 메뉴 머리에 찍히는
                #   줄이라, 가상투자·토스로 띄워도 화면은 내내 실전이라고 말한다.
                #   같은 오타를 scheduler·trader(2곳)·auth 에서 이미 고쳤는데,
                #   운영자가 **가장 자주 보는** 이 자리가 남아 있었다.
                #   (빨강은 실전 경고색이다 — 색까지 함께 거짓말한다)
                env_str = "[한투증권]"; env_color = "bold red"
            
            print("\n" + "─"*50)
            config.console.print(f" [cyan]시스템 시간: {now_str}[/cyan] | [{env_color}]{env_str}[/]")
            print("─"*50)
            config.console.print(f"경로: {path_str}")
            print("─"*50)
        else:
            config.console.print(f"\n[dim]경로: {path_str}[/dim]")
            config.console.print()

def menu_footer(pairs):
    """메뉴 하단의 이동 키 줄. pairs: [(키, 이름, 설명), ...] — 예: [("Q", "종료", "Quit"), ("H", "도움말", "Help")].

    [2026-10-15] 종전엔 줄 전체가 [dim]이라, 실제로 누를 수 있는 Q·B·H 가 비활성(회색) 항목처럼 보였다.
     회색은 '지금 고를 수 없음'에만 쓴다(show_menu disabled). 키·이름은 메뉴 항목과 같은 색, 영문 설명만 흐리게.
    """
    return "  [dim]|[/dim]  ".join(f"[menu][{k}] {name}[/menu] [dim]({desc})[/dim]" for k, name, desc in pairs)


def show_menu(title, menu_items, default_choice="1", cancel_choice="b", text_before=None,
              custom_prompt=None, disabled=None):
    """
    통합 메뉴 출력 및 입력 헬퍼 함수
    menu_items: [("1", "이름", "설명"), ...] 또는 [("1", "이름"), ...]
    disabled: 회색으로만 보여주고 선택은 막을 키의 집합 {"4", ...}

    [왜 감추지 않고 회색인가] 상황에 따라 못 쓰는 항목을 목록에서 빼면 번호가 비거나
    화면마다 같은 번호가 다른 뜻이 된다. 자리는 그대로 두고 고를 수만 없게 하면
    번호는 어디서나 같은 조건을 가리키면서 막다른 길도 사라진다.
    """
    disabled = {str(k) for k in (disabled or ())}
    clear_screen()
    print_breadcrumb()
    
    if text_before:
        config.console.print(text_before)
        
    # [수정] 메인/서브메뉴 타이틀은 경로(Breadcrumb)와 의미가 중복되므로 생략하여 깔끔하게 구성
    # 단, "(English)" 형태가 없는 "주문 유형을 선택하세요" 등 질문형 타이틀은 출력 유지
    is_depth_1 = getattr(context, 'USER_ACTION_BREADCRUMB', None) and len(context.USER_ACTION_BREADCRUMB) == 1
    
    if title and (not is_depth_1 or not ("(" in title and ")" in title)):
        config.console.print(f"[bold]{title}[/bold]")

    grid = Table.grid(padding=(0, 2))
    grid.add_column(justify="left", style="menu")
    grid.add_column(justify="left", style="dim")
    
    valid_choices = []
    for item in menu_items:
        if len(item) == 3:
            key, name, desc = item
        else:
            key, name = item
            desc = ""
        key = str(key)
        if key in disabled:
            grid.add_row(f"[dim][{key}] {name}[/dim]", f"[dim]({desc})[/dim]" if desc else "")
            continue
        grid.add_row(f"[{key}] {name}", f"({desc})" if desc else "")
        valid_choices.append(key)
    
    if cancel_choice:
        valid_choices.append(str(cancel_choice))
        valid_choices.append(str(cancel_choice).upper())
        
    config.console.print(grid)
    
    # [추가] 1-Depth 메뉴일 경우 하단에 Q/H 안내 및 선택지 추가
    if is_depth_1:
        config.console.print(menu_footer([(cancel_choice.upper(), "이전", "Back"), ("H", "도움말", "Help")]))
        valid_choices.extend(['h', 'H'])
        
    # [추가] 메인 메뉴 점프(q) 처리를 위해 모든 show_menu의 유효 선택지에 q 포함
    if 'q' not in valid_choices:
        valid_choices.extend(['q', 'Q'])

    # [추가] 1-Depth 메뉴 항목 출력 후에만 하단 실선 배치
    if is_depth_1:
        config.console.print("[dim]" + "─"*50 + "[/dim]")
    config.console.print()
    
    if custom_prompt:
        choice = Prompt.ask(custom_prompt, default=str(default_choice))
    else:
        prompt_str = f"선택 [dim](이전: {cancel_choice}, 메인: q)[/dim]" if cancel_choice and not is_depth_1 else "선택"
        choice = Prompt.ask(prompt_str, choices=valid_choices, default=str(default_choice))
        
    config.console.print()
    return choice

def format_order_no(odno):
    """주문번호 표시 정규화. 토스 주문번호는 매우 길어 뒤 10자리만, KIS는 그대로 표시한다."""
    s = str(odno or "")
    if config.session.is_toss:
        return s[-10:]
    return s

def _print_list_columns(lines, columns=1):
    """목록 줄을 columns 열로 찍는다 — 세로로 먼저 채운다(왼쪽 열 1..n, 이어서 오른쪽 열).

    1이면 종전처럼 한 줄에 하나. 긴 목록(시장 지수 55개)이 한 화면을 넘어 위로 밀려 올라가던 것을 줄인다.
    """
    if columns <= 1:
        for line in lines:
            config.console.print(line)
        return
    rows = -(-len(lines) // columns)
    grid = Table.grid(padding=(0, 3))
    for _ in range(columns):
        grid.add_column(no_wrap=True)
    for r in range(rows):
        grid.add_row(*[lines[c * rows + r] if c * rows + r < len(lines) else "" for c in range(columns)])
    config.console.print(grid)

def search_stock_in_list(stock_list, title="종목 선택", display_func=None, hide_list=False, number_only=False,
                         columns=1):
    """리스트에서 종목을 번호, 이름, 코드로 검색하여 선택하는 통합 헬퍼 함수.
    number_only=True 이면 검색 없이 번호 선택만 허용한다(정정/취소 주문 선택 등).
    columns 는 목록을 몇 열로 찍을지(_print_list_columns) — 이름이 짧은 긴 목록에만 쓴다."""
    current_list = stock_list
    while True:
        if title and not hide_list:
            config.console.print(f"[bold]{title}[/bold]")

        if not hide_list:
            lines = []
            for i, s in enumerate(current_list):
                if display_func:
                    lines.append(display_func(i, s))
                else:
                    name = s.get('name', 'Unknown')
                    code = s.get('code', 'Unknown')
                    lines.append(f"[{i+1}] {name} ({code})")
            _print_list_columns(lines, columns)
            config.console.print()

        prompt_msg = ("번호 선택 [dim](이전: b, 메인: q)[/dim]" if number_only
                      else "번호 선택 (또는 종목명·코드 검색) [dim](이전: b, 메인: q)[/dim]")
        sel = Prompt.ask(prompt_msg)
        config.console.print()

        if sel.lower() in ['b', 'q']: return None, None

        # 목록 범위 안의 숫자만 '번호 선택'으로 처리한다.
        # (042660 등 6자리 종목코드가 행 번호로 오인되지 않도록 → 범위 밖이면 검색으로 넘어감)
        if sel.isdigit() and 1 <= int(sel) <= len(current_list):
            idx = int(sel) - 1
            selected_item = current_list[idx]
            try: original_idx = stock_list.index(selected_item)
            except ValueError: original_idx = idx
            return original_idx, selected_item

        # 번호 전용 모드: 검색하지 않고 재입력 요구
        if number_only:
            config.console.print("[red]올바른 번호를 입력해주세요.[/red]\n")
            continue

        # 검색 로직
        filtered = []
        for s in stock_list:
            name = s.get('name', '')
            code = s.get('code', '')
            alt_name = s.get('prdt_name', '')
            alt_code = s.get('pdno', '')

            if (sel.lower() in name.lower() or sel.upper() in code.upper() or
                sel.lower() in alt_name.lower() or sel.upper() in alt_code.upper()):
                filtered.append(s)
                
        if not filtered:
            config.console.print(f"[yellow]'{sel}' 검색 결과가 없습니다.[/yellow]\n")
            current_list = stock_list
            hide_list = False # 검색결과가 없으면 전체리스트를 다시 보여줌
            continue
            
        if len(filtered) == 1:
            selected_item = filtered[0]
            try: original_idx = stock_list.index(selected_item)
            except ValueError: original_idx = 0
            name = selected_item.get('name', selected_item.get('prdt_name', ''))
            code = selected_item.get('code', selected_item.get('pdno', ''))
            config.console.print(f"[green]검색됨: {name} ({code})[/green]\n")
            return original_idx, selected_item
            
        config.console.print(f"[yellow]{len(filtered)}개의 항목이 검색되었습니다. 번호를 선택해주세요.[/yellow]\n")
        current_list = filtered
        hide_list = False # 여러개가 검색되면 목록을 보여줌

def parse_multi_selection(text, n):
    """여러 번호 입력 → 0기반 인덱스 목록(입력 순서, 중복 제거).

    문법: `1,3,7` · `5-12` · 섞어서 `1, 4-6 9` · `all`(전체).
    번호 문법이 아니면 None — 호출부가 검색어로 다룬다. 토큰이 **하나뿐인 숫자**가 범위를
    벗어나도 None 이다: 005930 같은 종목코드를 행 번호로 오인하지 않게 하는 규칙이
    search_stock_in_list 와 같다. 문법은 맞는데 여러 토큰 중 범위를 벗어난 번호가 있으면
    ValueError(사용자에게 다시 묻게 한다).
    """
    s = (text or "").strip()
    if not s:
        return None
    if s.lower() == "all":
        return list(range(n))
    tokens = [t for t in re.split(r"[,\s]+", s) if t]
    if not all(re.fullmatch(r"\d+(-\d+)?", t) for t in tokens):
        return None
    if len(tokens) == 1 and tokens[0].isdigit() and not 1 <= int(tokens[0]) <= n:
        return None
    picked = []
    for t in tokens:
        lo, _, hi = t.partition("-")
        lo = int(lo)
        hi = int(hi) if hi else lo
        if lo > hi:
            lo, hi = hi, lo
        if lo < 1 or hi > n:
            raise ValueError(f"'{t}' 는 목록 범위(1~{n})를 벗어납니다.")
        for i in range(lo - 1, hi):
            if i not in picked:
                picked.append(i)
    return picked


def select_multiple_from_list(stock_list, title="종목 선택", display_func=None, columns=1):
    """리스트에서 여러 종목을 고른다. 고른 항목 리스트, 취소(b/q)면 None.

    번호 문법(parse_multi_selection)과 검색을 함께 받는다. 검색 결과가 여러 개면 그 결과
    목록에서 다시 번호(또는 all)로 고른다. 결과가 하나면 바로 그 종목을 돌려준다.
    columns 는 search_stock_in_list 와 같다.
    """
    current_list = stock_list
    while True:
        if title:
            config.console.print(f"[bold]{title}[/bold]")
        _print_list_columns([display_func(i, s) if display_func
                             else f"[{i+1}] {s.get('name', 'Unknown')} ({s.get('code', 'Unknown')})"
                             for i, s in enumerate(current_list)], columns)
        config.console.print()

        sel = Prompt.ask("번호 선택 [dim](예: 1,3,5-8 · all)[/dim] 또는 종목명·코드 검색 "
                         "[dim](이전: b, 메인: q)[/dim]")
        config.console.print()
        if sel.lower() in ['b', 'q']:
            return None

        try:
            picked = parse_multi_selection(sel, len(current_list))
        except ValueError as e:
            config.console.print(f"[red]{e}[/red]\n")
            continue
        if picked is not None:
            if not picked:
                config.console.print("[yellow]선택된 항목이 없습니다.[/yellow]\n")
                continue
            return [current_list[i] for i in picked]

        q = sel.strip()
        filtered = [s for s in stock_list
                    if q.lower() in s.get('name', '').lower() or q.upper() in s.get('code', '').upper()]
        if not filtered:
            config.console.print(f"[yellow]'{q}' 검색 결과가 없습니다.[/yellow]\n")
            current_list = stock_list
            continue
        if len(filtered) == 1:
            item = filtered[0]
            config.console.print(f"[green]검색됨: {item.get('name', '')} ({item.get('code', '')})[/green]\n")
            return [item]
        config.console.print(f"[yellow]{len(filtered)}개의 항목이 검색되었습니다. 번호(또는 all)로 선택해주세요.[/yellow]\n")
        current_list = filtered


def validate_and_confirm_stock(code, name, is_overseas, action_text="진행하시겠습니까?"):
    """API를 통해 종목 유효성을 검증하고 사용자에게 진행 여부를 확인합니다."""
    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        console=config.console,
        transient=True
    ) as progress:
        progress.add_task("[cyan]종목 유효성 확인 중 (API)...[/cyan]", total=None)
        import api      # 지연 임포트 — core 는 상위 계층을 import 시점에 끌어오지 않는다
        res = api.get_current_price_data(code, is_overseas)
        
        is_valid = False
        msg = "시세 데이터를 찾을 수 없는 종목입니다."
        if res and res.get('rt_cd') == '0':
            output = res.get('output', {})
            if is_overseas:
                if float(output.get('last') or 0) > 0: is_valid = True
            else:
                if int(output.get('stck_prpr') or 0) > 0: is_valid = True
        elif res:
            msg = res.get('msg1') or msg
            
        if not is_valid:
            config.console.print(f"[bold red]오류: 유효하지 않은 종목이거나 현재가가 존재하지 않습니다. ({code})[/bold red]")
            config.console.print(f"[dim]사유: {msg}[/dim]\n")
            pause()
            return False

    config.console.print(f"[bold green]검색 결과:[/bold green] [bold cyan]{name}[/bold cyan] ({code})")
    config.console.print()
    ans = Prompt.ask(action_text, choices=["y", "n"], default="y")
    config.console.print()
    
    return ans.lower() == 'y'

def select_stock_for_chart():
    menu_items = [
        ("1", "국내 주식", "Domestic Stock"), ("2", "국내 ETF", "Domestic ETF"),
        ("3", "미국 주식", "US Stock"), ("4", "미국 ETF", "US ETF"),
        ("5", "직접 입력", "Direct Input"), ("6", "시장 지수", "Market Indices")
    ]
    group_choice = show_menu("분석할 종목 그룹을 선택하세요", menu_items, default_choice="5")
    if group_choice.lower() in ['b', 'q']: return None, None, None
    
    group_map = {"1": "국내주식", "2": "국내ETF", "3": "미국주식", "4": "미국ETF", "5": "직접입력", "6": "시장지수"}
    context.USER_ACTION_BREADCRUMB.append(f"[{group_choice}] {group_map.get(group_choice, '')}")

    if group_choice == "6":
        from modules import market   # 지연 임포트 — 통합 지수 목록은 도메인 계층 소유다
        indices_list = market.ALL_INDICES
        dict_list = [{'name': n, 'code': c} for n, c in indices_list]
        idx, item = search_stock_in_list(dict_list, title="시장 지수 목록", display_func=lambda i, s: f"[{i+1:>2}] {s.get('name', 'Unknown')}", columns=2)
        if item:
            context.USER_ACTION_BREADCRUMB.append(f"[지수선택] {item['name']}")
            return item['code'], item['name'], True
        return None, None, None

    if group_choice == "5":
        print_breadcrumb()
        raw_input = Prompt.ask("분석할 종목코드(6자리/티커) 또는 '종목명 코드' [dim](이전: b, 메인: q)[/dim]")
        config.console.print()
        if raw_input.lower() not in ['b', 'q'] and raw_input.strip():
            context.USER_ACTION_BREADCRUMB.append(f"[직접입력] {raw_input}")
        if raw_input.lower() in ['b', 'q'] or not raw_input.strip(): return None, None, None

        parts = raw_input.split()
        code = parts[-1].upper()
        guessed_name = " ".join(parts[:-1])
        is_overseas = not (code.isdigit() or (len(code) == 6 and code.startswith('0')))
        
        import api      # 지연 임포트 — core 는 상위 계층을 import 시점에 끌어오지 않는다
        name = guessed_name if guessed_name else api.get_stock_name_by_code(code, is_overseas)
        
        if not name:
            config.console.print(f"\n[bold red]오류: '{code}'에 대한 정보를 찾을 수 없습니다.[/bold red]\n")
            return None, None, None

        if not validate_and_confirm_stock(code, name, is_overseas, "이 종목으로 분석을 진행하시겠습니까?"):
            return None, None, None

        return code, name, is_overseas

    key_map = {"1": "stocks_kr", "2": "etfs_kr", "3": "stocks_us", "4": "etfs_us"}
    target_key = key_map[group_choice]
    target_list = config.session.stock_data.get(target_key, [])
    is_overseas = (group_choice in ["3", "4"])
    
    if not target_list:
        config.console.print(f"[yellow]{group_map[group_choice]} 목록이 비어있습니다.[/yellow]")
        pause()
        return None, None, None
        
    idx, item = search_stock_in_list(target_list, title=f"{group_map[group_choice]} 목록")
    if item:
        context.USER_ACTION_BREADCRUMB.append(f"[종목선택] {item['name']}")
        return item['code'], item['name'], is_overseas
    
    return None, None, None

def select_target_stock():
    menu_items = [("1", "국내 (Domestic)", ""), ("2", "미국 (Overseas/US)", "")]
    nation_choice = show_menu("거래 국가를 선택하세요", menu_items, default_choice="1")
    if nation_choice.lower() in ['b', 'q']: return None, None, None
    
    nation_map = {"1": "국내", "2": "미국"}
    context.USER_ACTION_BREADCRUMB.append(f"[{nation_choice}] {nation_map.get(nation_choice, '')}")
    
    is_overseas = (nation_choice == "2")
    all_stocks = []
    
    if is_overseas:
        all_stocks.extend(config.session.stock_data.get("stocks_us", []))
        all_stocks.extend(config.session.stock_data.get("etfs_us", []))
    else:
        all_stocks.extend(config.session.stock_data.get("stocks_kr", []))
        all_stocks.extend(config.session.stock_data.get("etfs_kr", []))

    all_stocks.append({'name': '직접 입력', 'code': 'DIRECT'})
    
    idx, item = search_stock_in_list(all_stocks, title="주문할 종목을 선택하세요")
    if item:
        if item['code'] == 'DIRECT':
            print_breadcrumb()
            #  지연 임포트 — core 는 상위 계층을 import 시점에 끌어오지 않는다
            import api
            from modules import stock_search
            picked = stock_search.ask_stock(prefer_watchlist=True)
            if not picked:
                return None, None, None
            code, name, picked_overseas, _ = picked
            if picked_overseas != is_overseas:
                #  이름 검색은 국내·미국을 함께 찾으므로 앞에서 고른 국가와 다를 수 있다. 종목의 국가를 따른다.
                is_overseas = picked_overseas
                config.console.print(f"[yellow]앞에서 고른 국가와 달리 {'미국' if is_overseas else '국내'} 종목으로 진행합니다.[/yellow]")
            name = name or api.get_stock_name_by_code(code, is_overseas)
            if not name or name in ["Npay 증권", "네이버 페이 증권", "증권"]: name = code
            
            if not validate_and_confirm_stock(code, name, is_overseas, "이 종목으로 주문을 진행하시겠습니까?"):
                return None, None, None
                
            return code, name, is_overseas
        else:
            context.USER_ACTION_BREADCRUMB.append(f"[종목선택] {item['name']}")
            return item['code'], item['name'], is_overseas
    return None, None, None

#  라우팅할 수 없는 계좌를 계좌당 한 번만 경고하기 위한 표시(로그 폭주 방지).
_UNROUTABLE_CANO_WARNED = set()


def _warn_unroutable_cano(where, cano):
    """어느 계좌인지 **모르는데** 조용히 넘어가는 것을 막는다.

    [왜 · 2026-09-05] cano 를 넘겼다는 것은 호출부가 계좌를 **알고 지정했다**는 뜻이다.
     그 값이 수동·자동 어느 쪽과도 안 맞으면 우리는 라우팅할 수 없는데, 종전에는
     if/elif 가 조용히 끝나 **그 스레드에 마침 있던 값**을 그대로 썼다. 새로 띄운 데몬
     스레드에서는 그것이 미설정(=수동)이라, 결과적으로 **모르는 계좌 = 수동 계좌**가 된다.
     use_auto_account 가 고르는 것은 앱키·토큰·TPS 버킷이므로(get_common_headers ·
     api.auth.get_current_token · api.http._real_bucket_key) 예약 주문·제한 해제 같은
     계좌 귀속 작업이 남의 앱키로 나간다.

     동작은 바꾸지 않는다(여기서 예외를 올리면 호출부의 재시도 루프가 통째로 무너진다).
     대신 **보이게** 한다 — 계좌 변경·옛 DB 행처럼 원인이 밖에 있는 상황이라 운영자가
     알아야 고칠 수 있다. 계좌번호는 뒤 4자리만 남긴다.
    """
    tail = str(cano)[-4:] if cano else "?"
    key = (where, tail)
    if key in _UNROUTABLE_CANO_WARNED:
        return
    _UNROUTABLE_CANO_WARNED.add(key)
    logger.warning(
        f"[ACCOUNT] {where}: 지정된 계좌(...{tail})가 수동·자동 어느 쪽과도 맞지 않습니다 — "
        f"앱키·토큰을 전환하지 못한 채 진행합니다(현재 스레드의 기본값 사용). "
        f"계좌 설정이 바뀌었거나 옛 기록의 계좌번호일 수 있습니다.")


class AccountContext:
    """
    특정 계좌(cano)에 맞춰 trade_context.use_auto_account를 설정하고,
    종료 시 원래 상태로 복구하는 Context Manager
    """
    def __init__(self, cano):
        self.cano = cano
        self.original_state = None

    def __enter__(self):
        self.original_state = getattr(context.trade_context, 'use_auto_account', False)
        if self.cano:
            if self.cano == config.session.auto_cano:
                context.trade_context.use_auto_account = True
            elif self.cano == config.session.cano:
                context.trade_context.use_auto_account = False
            else:
                _warn_unroutable_cano("AccountContext", self.cano)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        context.trade_context.use_auto_account = self.original_state


def system_trading_account():
    """시스템 트레이딩이 쓰는 계좌 (cano, acnt_prdt_cd).

    실전(mode 2)에서만 수동 계좌와 갈라지고, 모의·토스·가상투자는 세션 로드 시
    auto_cano = cano로 동기화되므로 어느 모드에서든 이 함수 하나로 답이 나온다.
    종전에는 이 삼항식이 trader.py에만 19곳 흩어져 있어, 한 곳이라도 빠뜨리면
    주문이 조용히 수동 계좌로 새는 구조였다.
    """
    s = config.session
    return (s.auto_cano or s.cano), (s.auto_acnt_prdt_cd if s.auto_cano else s.acnt_prdt_cd)


def inherit_account_context(fn):
    """제출 스레드의 계좌 컨텍스트를 워커 스레드로 전파하는 래퍼.

    [왜 필요한가] context.trade_context는 threading.local()이라 **스레드 간 상속되지
    않는다**. 부모가 AccountContext(자동계좌) 안에서 ThreadPoolExecutor에 작업을
    제출해도, 워커 스레드에서는 use_auto_account가 아예 미설정 상태이고 읽는 쪽이
    모두 getattr(..., False) 폴백이라 **수동 계좌로 판정된다**.

    그 결과 매도 워커(at_sell)에서 나가는 손절·트레일링 매도 주문과 매도가능수량
    조회가 자동 계좌가 아니라 수동 계좌를 향했다. 자동 계좌로 사고 수동 계좌에서
    파는 꼴이라, 손절이 '수량 0'으로 조용히 취소되거나 같은 종목의 수동 보유분이
    대신 팔린다.

    반드시 **제출 스레드에서** 호출해야 한다(그 시점 값을 캡처한다).
        executor.submit(utils.inherit_account_context(worker), item)
    """
    captured = getattr(context.trade_context, 'use_auto_account', False)
    # [주기 설정 스냅샷] 제출 스레드가 매매 주기 안이면 같은 설정 한 벌을 워커에도 건다
    #  (config.cycle_snapshot 주석). 계좌 문맥과 같은 이유로 스레드 간 상속되지 않기 때문이다.
    snap = config.current_cycle_snapshot()

    @functools.wraps(fn)
    def _wrapped(*args, **kwargs):
        prev = getattr(context.trade_context, 'use_auto_account', False)
        context.trade_context.use_auto_account = captured
        try:
            if snap is None:
                return fn(*args, **kwargs)
            with config.cycle_snapshot(snap):
                return fn(*args, **kwargs)
        finally:
            context.trade_context.use_auto_account = prev

    return _wrapped


def odno_scope_date(item=None, trade_time_str=None, now=None):
    """이 주문·체결을 가리키는 **날짜**('YYYY-MM-DD').

    [왜 필요한가] 증권사 주문번호(odno)는 **당일 채번**이라 매일 0부터 다시 올라간다
    ([[odno-daily-reset]]). 즉 odno 하나로는 유일한 열쇠가 아니고, 날짜와 짝지어야
    비로소 유일해진다. odno 로 무언가를 찾거나 고치는 자리는 전부 이 날짜를 함께 줘야
    한다 — 주지 않으면 몇 달 전 같은 번호의 행이 잡히고, 쓰기라면 그 행을 덮어쓴다
    (되돌릴 수 없다).

    [우선순위] 저장 시각(trade_time_str) → 주문 일자(ord_dt) → 오늘.
     저장 시각을 먼저 보는 이유: 체결 시각이 원 주문 접수 시각보다 과거로 오면(거래소
     서버 시간 역전) 접수 시각으로 당겨서 저장한다. 판정 일자와 저장 일자가 어긋나면
     같은 체결이 두 번 적재된다.

    [해외] 야간 세션은 한국 날짜로 자정을 넘기므로 ord_dt 가 '어제'일 수 있다. 그래서
     오늘로 단정하지 않고 응답이 준 일자를 먼저 쓴다([[order-age-midnight]] 와 같은 이유).
    """
    if trade_time_str and len(str(trade_time_str)) >= 10:
        return str(trade_time_str)[:10]
    ord_dt = str((item or {}).get('ord_dt') or '') if isinstance(item, dict) else ''
    if len(ord_dt) == 8 and ord_dt.isdigit():
        return f"{ord_dt[:4]}-{ord_dt[4:6]}-{ord_dt[6:]}"
    return (now or datetime.now()).strftime('%Y-%m-%d')


def order_age_seconds(ord_tmd, now=None, ord_dt=None):
    """주문 시각으로부터 흐른 초. 시각을 못 읽으면 inf(=창 밖, 보수적).

    ord_tmd: 'HHMMSS'  /  ord_dt: 'YYYYMMDD'(있으면 이쪽이 정확하다)

    [자정을 넘기면 부호가 뒤집힌다 · 2026-09-04] 증권사 미체결·주문내역의 `ord_tmd` 는
     **시각만** 준다. 종전에는 두 곳이 각자 '오늘 날짜 + HHMMSS' 로 시각을 복원했는데,
     00:0x 에 어제 23:5x 주문을 읽으면 그 시각이 **미래**가 되어 경과 초가 -86,000 초쯤이
     된다. 부호가 뒤집힌 값이 두 곳에서 정반대의 사고를 냈다:

       · engine.manage_unfilled_orders — `elapsed >= cancel_seconds` 가 거짓이 되어
         **미체결이 영원히 자동 취소되지 않는다**(그 종목은 is_pending 이라 손절 판정에서도 빠진다).
       · api._reconcile_unknown_order — `age > WINDOW` 가 거짓이 되어 창을 통과한다.
         응답 유실 대사에서 **어제 주문을 이번 주문으로 이어받는다**(그 함수가 막으려던 바로 그 일).

     여기서는 복원한 시각이 미래면 전날로 본다. ord_dt 를 주면 추측 자체가 필요 없다
     (토스 어댑터는 ISO 타임스탬프에서 ord_dt 를 함께 만든다).

     [ord_dt 경로에도 같은 방어가 필요하다 · 2026-09-07] 위 수정은 **날짜를 추측하는
     경로에만** 걸려 있었다. ord_dt 를 받은 쪽은 그대로 빼서 음수를 그대로 돌려준다 —
     증권사 서버 시각이 앞서거나(운영기는 RTC 없는 라즈베리파이라 NTP 동기 전 로컬
     시계가 뒤처진다) ord_dt 가 하루 앞이면 바로 그 상태가 된다.
     실측(now=09:05):
         ord_dt 로 미래 시각 → age = -300.0
         ord_dt 가 내일     → age = -86,100.0
     둘 다 위 두 사고를 그대로 낸다(미체결이 영원히 안 잘리고, 응답 유실 대사가 남의
     주문을 이어받는다). **미래 주문이라는 것은 없다** — 음수는 값이 아니라 '모른다'다.
     이 함수의 '모른다'는 inf 이고, 그것이 두 호출부 모두에서 보수적인 쪽이다.
    """
    now = now or datetime.now()
    tmd = str(ord_tmd or '').strip()
    if len(tmd) != 6 or not tmd.isdigit():
        return float('inf')

    day = str(ord_dt or '').strip()
    try:
        if len(day) == 8 and day.isdigit():
            placed = datetime.strptime(f"{day}{tmd}", "%Y%m%d%H%M%S")
        else:
            placed = now.replace(hour=int(tmd[:2]), minute=int(tmd[2:4]),
                                 second=int(tmd[4:]), microsecond=0)
            if placed > now:
                placed -= timedelta(days=1)      # 자정을 넘겼다
    except ValueError:
        return float('inf')
    age = (now - placed).total_seconds()
    if age < 0:
        #  시계가 어긋났다 — 초 단위 오차까지 여기로 오지만, 그 경우 inf 는 '창 밖'이라
        #  미체결이면 취소하고 대사면 후보에서 뺀다. 둘 다 보수적인 쪽이다.
        logger.warning(f"[주문시각] 주문 시각이 현재보다 미래입니다"
                       f"(ord_dt={ord_dt!r} ord_tmd={ord_tmd!r}, {abs(age):.0f}초 앞) — "
                       f"'모름'으로 다룹니다. 시스템 시계(NTP)를 확인하세요.")
        return float('inf')
    return age


def get_tick_size(price, is_overseas=False, is_etf=False):
    """호가 단위(Tick Size) 반환.

    [ETF·ETN 은 격자가 다르다 · 2026-09-04] 주권은 가격대별 7단계지만 ETF·ETN 은
     **2,000원 미만 1원 / 2,000원 이상 5원** 두 단계다. 종전에는 ETF 에도 주권 표를
     썼고, 2,000~5,000 구간만 우연히(5원) 맞았다.

     KRX 원본 종가로 실측(pykrx, ETF 11종·2024-01~2026-09·7,161일):
       가격대            5원 배수   10원 배수
       0~2,000             18.8%       8.6%   → 1원 격자(무작위 수준)
       2,000~5,000        100.0%      50.8%   → 5원 격자
       5,000~20,000       100.0%      53.3%   → 5원 격자 (코드는 10원)
       20,000~50,000      100.0%      56.6%   → 5원 격자 (코드는 50원)
       50,000~200,000     100.0%      57.1%   → 5원 격자 (코드는 100원)
       200,000~           100.0%      69.2%   → 5원 격자 (코드는 500원)
     대조군 삼성전자(주권)는 같은 기간 50·500원 배수 100%로 주권 표와 일치했다.

     주권 표는 ETF 격자의 배수라 주문이 거부되지는 않는다. 대신 **주문가가 최대
     tick/2 만큼 어긋난다**(KODEX 200 기준 50원, KODEX 삼성그룹 25원 ≈ 0.05~0.11%).
     반올림은 양방향이라, 손절 매도 지정가가 위로 밀리면 체결이 늦어진다.
    """
    if not isinstance(price, (int, float)):
        return 0  # 숫자가 아니면 0을 반환

    if is_overseas:
        return 0.01

    if is_etf:
        return 1 if price < 2000 else 5

    if price < 2000: return 1
    if price < 5000: return 5
    if price < 20000: return 10
    if price < 50000: return 50
    if price < 200000: return 100
    if price < 500000: return 500
    return 1000

def adjust_to_tick(price, is_overseas=False, is_etf=False):
    """가격을 호가 단위에 맞춰 반올림 보정.

    is_etf: 국내 ETF·ETN 이면 True (판정은 `api.is_domestic_etf_etn`). core 계층은
     api 를 import 하지 않으므로 호출부가 넘긴다 — is_overseas 와 같은 규약이다.
    """
    tick = get_tick_size(price, is_overseas, is_etf)
    if not isinstance(price, (int, float)):
        return 0  # 숫자가 아니면 0을 반환

    return round(price / tick) * tick


def clamp_to_price_limit(price, upper=0, lower=0):
    """지정가를 가격제한폭(상한가~하한가) 안으로 되돌린다.

    [왜 필요한가] 주문가는 현재가 ± 슬리피지로 만든다. 평소엔 문제없지만 종목이
    상·하한가에 락되면 그 값이 제한폭 **밖**으로 나가 주문이 통째로 거부된다.
      · 하한가 70,000원에 락 → 매도 지정가 69,900원 → 거부
      · 상한가 130,000원에 락 → 매수 지정가 130,300원 → 거부
    하필 손절이 가장 필요한 -30% 폭락일에 매도 주문이 접수조차 되지 않는다. 게다가
    실패해도 상태가 정리되어 다음 주기에 같은 가격으로 재시도하므로, 하루 종일
    거부만 반복하며 포지션이 방치된다.

    체결을 보장하지는 않는다(하한가엔 매도 잔량이 쌓여 있다). 다만 **대기열에 들어가는
    것과 접수조차 안 되는 것은 다르다** — 락이 풀리는 순간을 잡으려면 주문이 걸려 있어야 한다.

    상·하한가를 못 구했으면(0) 클램프하지 않는다 — 잘못된 한도로 주문가를 흔드는 것이
    제한폭 밖 주문보다 위험하다(fail-open).
    """
    if not isinstance(price, (int, float)) or price <= 0:
        return price
    if upper and upper > 0:
        price = min(price, upper)
    if lower and lower > 0:
        price = max(price, lower)
    return price


def print_krx_fallback_warning(name_map=None):
    """KRX 공식 일봉 확보에 실패해 토스 캔들(NXT 포함)로 계산된 종목이 있으면 노란 경고를 띄운다.

    폴백하면 일봉 OHLC에 NXT 장전(08:00~09:00)·장후(15:30~20:00) 체결이 섞인다. 실측상
    ATR이 6~15% 부풀고 ADX가 최대 9.45 어긋나 손절폭·포지션 크기까지 영향을 받으므로,
    결과를 그대로 신뢰하지 않도록 출력 직전에 알린다. 폴백이 없으면 아무것도 출력하지 않는다.

    name_map: {종목코드: 종목명} — 있으면 이름을 함께 보여준다(없으면 코드만).
    """
    try:
        import api  # 지연 임포트 — core 는 상위 계층을 import 시점에 끌어오지 않는다
        fallback = api.get_krx_fallback()
    except Exception:
        return
    if not fallback:
        return

    name_map = name_map or {}
    items = []
    for code in sorted(fallback):
        nm = name_map.get(code)
        items.append(f"{nm}({code})" if nm else str(code))

    MAX_SHOW = 8
    shown = ", ".join(items[:MAX_SHOW])
    if len(items) > MAX_SHOW:
        shown += f" 외 {len(items) - MAX_SHOW}종목"

    reasons = sorted(set(fallback.values()))
    config.console.print(
        f"[bold yellow]⚠️  KRX 공식 일봉(Open API/FDR) 조회 실패 — 아래 {len(items)}종목은 "
        f"토스 캔들(NXT 장전·장후 포함)로 계산했습니다.[/bold yellow]")
    config.console.print(f"[yellow]   대상: {shown}[/yellow]")
    config.console.print(f"[yellow]   사유: {', '.join(reasons)}[/yellow]")
    config.console.print(
        "[yellow]   → ATR이 6~15% 부풀고 ADX가 최대 9.45 어긋날 수 있습니다"
        " (손절폭·포지션 크기에 영향). 지표를 그대로 신뢰하지 마세요.[/yellow]")
    config.console.print()


# ==========================================================
# [표 정렬] 한 셀에 여러 값을 담은 컬럼을 값 단위로 세로 정렬한다
# ==========================================================
#  [왜 필요한가 · 2026-09-04] '등락폭 (등락률) [강도]'처럼 한 컬럼에 값 세 개를 담으면,
#   rich 는 셀 **전체**를 우측 정렬하므로 오른쪽 끝만 맞고 안쪽 값들은 어긋난다.
#       +2000 (+0.80%) [111%]
#      +14000 (+0.88%) [89%]      ← 등락률·강도가 세로로 안 읽힌다
#   셀을 쪼개 컬럼을 늘리면 표가 넓어지고(터미널 폭 상한이 있다) 헤더도 셋이 된다.
#   대신 **셀 안에서** 값마다 폭을 맞춘다 — 같은 발상을 이미 '분류 (TQ)' 셀이 쓴다.
#   폭은 그 표에 실제로 담긴 값에서 잡으므로 컬럼이 지금보다 넓어지지 않는다.
CELL_PART_SEP = "\x00"      # 셀 안의 값 경계. 화면에 찍히지 않고 실제 데이터에 나올 수 없다.


def align_cell_parts(cells):
    """CELL_PART_SEP 으로 나뉜 셀들을 값 단위로 우측 정렬해 돌려준다.

    · 폭은 rich 마크업을 걷어낸 **표시폭**(cell_len)으로 잰다 — 한글은 2폭이라
      len() 으로 세면 어긋난다.
    · 구분자가 없는 셀('실패', '-')은 손대지 않는다. 그런 칸까지 늘리면 값이 없는 행이
      컬럼 폭을 끌어올린다.
    · 값이 빈 행(예: 체결강도 미표시)에는 공백을 채운다 — 그래야 그 행의 앞 값들이
      다른 행과 같은 자리에 선다.
    """
    from rich.cells import cell_len
    from rich.markup import render

    def _width(s):
        try:
            return cell_len(render(s).plain)
        except Exception:      # noqa: BLE001 - 마크업이 깨져 있어도 정렬 때문에 죽지 않는다
            return cell_len(s)

    split = [c.split(CELL_PART_SEP) if isinstance(c, str) else None for c in cells]
    n = max((len(p) for p in split if p and len(p) > 1), default=0)
    if n < 2:
        return list(cells)

    widths = [0] * n
    for parts in split:
        if not parts or len(parts) < 2:
            continue
        for i, p in enumerate(parts[:n]):
            widths[i] = max(widths[i], _width(p))

    out = []
    for cell, parts in zip(cells, split):
        if not parts or len(parts) < 2:
            out.append(cell)
            continue
        padded = []
        for i in range(n):
            p = parts[i] if i < len(parts) else ""
            padded.append(" " * max(0, widths[i] - _width(p)) + p)
        out.append(" ".join(padded))
    return out


def align_rows_column(rows, index):
    """행 목록(list of list)의 특정 컬럼을 값 단위로 정렬해 **제자리에서** 바꾼다.

    표에 넣기 전 행을 모아 두는 화면에서 쓴다(add_row 를 부르기 직전에 한 번).
    align_cell_parts 와 같은 규칙이며, 컬럼이 없는 짧은 행은 건너뛴다.
    """
    cells = [r[index] if len(r) > index else "" for r in rows]
    for r, c in zip(rows, align_cell_parts(cells)):
        if len(r) > index:
            r[index] = c
    return rows


# ==========================================================
# [AI 리포트 상자] 이모지를 걷어 내고 테두리 상자에 담아 출력한다
# ==========================================================
#  [왜 걷어 내는가 · 2026-11-01] 같은 리포트가 어떤 터미널에서는 상자가 반듯하고, 어떤
#   터미널(tmux 를 띄운 창)에서는 오른쪽 테두리가 한 칸 안으로 들어가고 줄 끝에 잔상이
#   남았다. 깨진 줄은 전부 이모지(⭐ 📊 🔍 ⚠️)가 든 줄이었다. rich 는 이모지를 2칸으로 세어
#   테두리 자리를 잡는데, 이모지 폭은 rich·tmux·터미널이 각자 다른 표로 정한다 — 1칸으로
#   그리는 터미널에서는 그 줄의 테두리만 한 칸 당겨진다. 한글·영문·괘선은 어디서나 폭이 같다.
#   원문은 캐시·텔레그램(이모지가 멀쩡하다)·'⚠️' 오류 표시에 그대로 쓰이므로
#   **터미널 상자에 그리기 직전에만** 걷어 낸다.
#  보조 평면의 그림 문자는 전부, BMP 기호 블록은 기본이 그림(EAW=W)이거나 뒤에 VS16(U+FE0F)이
#   붙어 그림으로 바뀐 것만 걷는다. ★ ✓ ☆ 같은 글자 기호는 어디서나 1칸이라 둔다.
_EMOJI_UNIT = "[⌀-⏿☀-➿⬀-⯿\U0001F000-\U0001FAFF][️‍⃣]*"
_EMOJI_UNIT_RE = re.compile(_EMOJI_UNIT)
_EMOJI_RUN_RE = re.compile(f"((?:{_EMOJI_UNIT})+)( ?)")   # 국기·ZWJ 처럼 붙은 묶음째로 본다
_EMOJI_JOINER_RE = re.compile("[️‍⃣]")   # 홀로 남은 VS16·ZWJ·키캡 꼬리


def _is_emoji_unit(unit):
    return ("️" in unit or ord(unit[0]) >= 0x1F000
            or unicodedata.east_asian_width(unit[0]) == "W")


def strip_emoji(text):
    """터미널마다 폭이 다른 이모지를 걷어 낸다. 경고(⚠)는 뜻이 남도록 ※ 로 바꾼다.

    이모지 묶음이 줄머리·공백·여는 괄호 뒤에 있으면 바로 뒤 공백 하나도 함께 지운다
    ('[📊 요약]' → '[요약]'). 낱말에 붙어 있으면 공백을 남겨 앞뒤 낱말이 붙지 않게 한다.
    """
    if not text:
        return text
    text = re.sub("⚠️?", "※", text)

    def _drop(m):
        run, space = m.groups()
        kept = "".join(u for u in _EMOJI_UNIT_RE.findall(run) if not _is_emoji_unit(u))
        if kept == run:
            return m.group(0)
        if kept:
            return kept + space
        prev = m.string[m.start() - 1] if m.start() else "\n"
        return "" if (prev.isspace() or prev in "[(") else space

    return _EMOJI_JOINER_RE.sub("", _EMOJI_RUN_RE.sub(_drop, text))


def print_ai_report(text, title):
    """AI 리포트(마크다운)를 테두리 상자에 담아 출력한다 — AI 리포트 출력부의 단일 소스.

    본문과 제목의 이모지를 strip_emoji 로 걷어 낸 뒤 그린다. 여백은 종전 그대로다
    (상자 안 padding=(1, 2), 폭 120, 좌우 마진 4).
    """
    from rich.markdown import Markdown
    from rich.padding import Padding
    from rich.panel import Panel

    panel = Panel(Markdown(strip_emoji(text)), title=strip_emoji(title),
                  border_style="cyan", padding=(1, 2), width=120)
    config.console.print()
    config.console.print(Padding(panel, (0, 4)))


def format_obv_cell(obv_val, obv_ma_val):
    """OBV 셀(축약 표기 + 추세 색). 표마다 복제돼 있던 블록의 단일 소스.

    [왜 모으는가 · 2026-09-04] 같은 블록이 세 곳(기간별 시세·관심종목 국내/해외 상세)에
     복제돼 있었고, **OBV 이동평균이 없을 때의 색이 갈렸다**.
       · 기간별 시세  — 판정 불가 → white(모른다)
       · 관심종목 상세 — 판정 불가 → True 로 폴백 → red(상승)
     모르는 것을 상승으로 칠하면 화면이 없는 신호를 만들어 낸다. 'white=모름'으로 통일한다.
     (지표 오버레이 게이트를 SSOT 로 되돌린 것과 같은 계열의 정리다.)
    """
    import pandas as pd

    if obv_val is None or pd.isna(obv_val):
        return "[dim]-[/dim]"

    if obv_ma_val is None or pd.isna(obv_ma_val):
        color = "white"                      # 판정 불가 — 상승도 하락도 아니다
    else:
        color = "red" if obv_val > obv_ma_val else "blue"

    abs_val = abs(obv_val)
    if abs_val >= 999_950_000_000:
        text = f"{obv_val / 1_000_000_000_000:,.1f}T"
    elif abs_val >= 999_950_000:
        text = f"{obv_val / 1_000_000_000:,.1f}B"
    elif abs_val >= 999_500:
        text = f"{obv_val / 1_000_000:,.1f}M"
    elif abs_val >= 999.5:
        text = f"{obv_val / 1_000:,.0f}K"
    else:
        text = f"{obv_val:,.0f}"
    return f"[{color}]{text}[/]"
