# modules/signal_history.py
"""[2-6] 신호 흐름 — 관심 종목의 상태(매수·관심·매도 …)를 날짜별로 보여 준다(화면 전용).

[저장하지 않고 다시 계산한다] 지난 날의 상태는 어디에도 남지 않는다(신호 원장은 자동매매가 본 매수 신호만 센다).
 일봉이 있으면 그날 종가까지의 상태를 언제든 같은 값으로 다시 구할 수 있어, 켜지 않은 날도 빈칸이 없다.
 판정은 backtest.calculate_daily_status(= classify_stock_state)를 그대로 부른다.

[기준은 그날 정규장 종가다 — 2026-12-29 운용자 결정] 장중에 스친 신호는 보이지 않는다. 자동매매는 장중에 사므로
 실제로 산 날이 '관심'·'매도'로 나올 수 있다.
 · 국내 = 메뉴 2 와 같은 일봉(api.get_chart_data).
 · 미국 = yfinance 정규장 일봉. 메뉴 2 의 일봉은 프리·애프터·데이마켓 가격이 마지막 봉에 실려 종가가 아니다
   (2026-12-29 ET 08:31 실측: 한투 일봉에 거래량이 아직 적은 12-29 봉이 이미 있었다).

[오늘 칸] 정규장 중이면 '장중'. 국내는 수급이 점수에 들어가는데 그 값이 저녁에도 바뀌므로(kis_rankings._FINAL_HM)
 그때까지 '잠정'이다. 토스는 그날 수급을 다음날 06:50 에야 준다(analysis._toss_investor_suppressed).

[연속 일수의 한계] 한투 수급은 최근 30거래일뿐이라 그보다 앞의 상태는 수급 가점 없이 계산된다.
"""
import concurrent.futures
import logging
from datetime import datetime, timedelta

import pandas as pd
from rich import box
from rich.prompt import Prompt
from rich.table import Table
from rich.text import Text

import api
import config
from core import context
from core import utils
from modules import analysis
from modules import backtest
from modules import db_manager
from modules.manage.kis_rankings import _FINAL_HM
from modules.manage.toss_rankings import _progress

logger = logging.getLogger(__name__)

TABLE_DAYS = 10          # 전체 표의 날짜 칸 수
TABLE_WIDTH = 135        # 전체 표의 폭 상한 — 종목명 칸은 가장 긴 이름에 맞추고, 상한을 넘을 때만 이름이 줄을 바꾼다
REASON_WIDTH = 72        # 상세 표의 이유 칸 — 넘으면 줄을 바꾼다(같은 135열 상한)
DETAIL_DAYS = 20         # 종목 상세의 날짜 수
STREAK_DAYS = 60         # 연속 일수를 세는 창 — 꽉 차면 '60일+'
#  지표가 서는 봉 수 — core.indicators.calculate_indicators 와 같은 값이다. 60봉이 안 되면 메뉴 2 도 '-' 다.
_MIN_BARS, _EMA120_BARS = 60, 120
_BARS = 250              # 메뉴 2 일봉의 봉 수 — 지수이동평균은 시작 봉이 다르면 값이 달라진다
_WORKERS = 5             # 메뉴 2 표(analysis.print_table)와 같은 동시 조회 수

#  classify_stock_state 가 돌려주는 색과 같다(tests/test_signal_history.py 가 대조한다).
STATE_COLORS = {"강매수": "magenta", "역매수": "magenta", "매수": "red", "대기": "orange3", "상승": "orange3",
                "관심": "green", "관망": "white", "주의": "yellow", "매도": "blue", "-": "dim"}

_GROUPS = (("1", "stocks_kr", "국내 주식", "Domestic Stock"), ("2", "etfs_kr", "국내 ETF", "Domestic ETF"),
           ("3", "stocks_us", "미국 주식", "US Stock"), ("4", "etfs_us", "미국 ETF", "US ETF"))


def _domestic_frame(code):
    """국내 일봉. 아직 열리지 않은 오늘 봉과 정규장 종가를 못 받은 오늘 봉은 뺀다. 실패하면 None."""
    df = api.get_chart_data(code, False)
    if df is None or df.empty:
        return None
    provisional = df.attrs.get('provisional_close')
    df = df.copy()
    df['date'] = df['date'].astype(str).str.replace('-', '').str[:8]
    if provisional or api._before_krx_regular_open():
        df = df[df['date'] < datetime.now().strftime('%Y%m%d')]
    df = df.reset_index(drop=True)
    return backtest._append_smart_money_signal(df, code, False, quiet=True)


def _us_frames(codes):
    """{코드: 미국 정규장 일봉}. 받지 못한 종목은 넣지 않는다."""
    raw = api.fetch_yfinance_data(codes, period="2y", group_by='ticker', threads=True)
    if raw is None or raw.empty:
        return {}
    out = {}
    for code in codes:
        if code not in raw.columns.get_level_values(0):
            continue
        df = raw[code].rename(columns=str.lower)
        df.insert(0, 'date', df.index.strftime('%Y%m%d'))
        if api.us_session_phase() in ('pre', 'day'):        # 아직 열리지 않은 정규장의 봉은 종가가 없다
            df = df[df['date'] < utils.market_today(True)]
        out[code] = df.reset_index(drop=True)
    _fill_blank_close(out)
    out = {code: df.dropna(subset=['close']).tail(_BARS).reset_index(drop=True) for code, df in out.items()}
    return {code: df for code, df in out.items() if not df.empty}


def _fill_blank_close(frames):
    """마지막 봉에 거래량만 있고 종가가 빈 종목을 야후 종목 정보의 정규장 가격으로 채운다. 못 받으면 빈 채로 둔다.

    야후는 장 마감 뒤 몇 시간 동안 그날 종가를 비워 준다(2026-12-31 10:07 KST 에 비어 있었고 17:19 에는 차 있었다).
    """
    try:
        for code, df in frames.items():
            if df.empty or not df['volume'].iloc[-1] > 0 or pd.notna(df['close'].iloc[-1]):
                continue
            bars, meta = api.yf_ticker_call(
                code, lambda t: (t.history(period="5d", auto_adjust=False), t.history_metadata))
            price, sold = meta.get('regularMarketPrice'), meta.get('regularMarketTime')
            if bars.empty or not price or not sold:
                continue
            sold_day = pd.Timestamp(sold, unit='s', tz='America/New_York').strftime('%Y%m%d')
            bar = [*bars[['Open', 'High', 'Low']].iloc[-1], price]
            if df['date'].iloc[-1] == sold_day == bars.index[-1].strftime('%Y%m%d') and not pd.isna(bar).any():
                df.loc[df.index[-1], ['open', 'high', 'low', 'close']] = bar
    except Exception as e:      # noqa: BLE001 - 요청 제한이면 남은 종목도 실패한다. 빠진 날은 _print_groups 가 말한다
        logger.warning(f"[신호 흐름] 미국 종가 보충 실패: {e}")


def _us_last_open_day():
    """미국 정규장이 마지막으로 열린 날(YYYYMMDD). 정규장 중이면 오늘이다."""
    et = api.now_us_eastern()
    if et.strftime('%H%M') < "0930":
        et -= timedelta(days=1)
    return api.last_trading_day(et, 'US')


def daily_states(df, thresholds=None):
    """일봉 → 최근 STREAK_DAYS 일의 [{date, close, diff, rate, state, score, reason}] (과거→최신).

    봉이 모자라 판정할 수 없는 날은 state '-' · score None 이다.
    """
    recs = backtest.compute_price_indicators(df).to_dict('records')
    out = []
    for i in range(max(0, len(recs) - STREAK_DAYS), len(recs)):
        row, prev = recs[i], recs[i - 1] if i else None
        state, score, reason = "-", None, "데이터 부족"
        if i + 1 >= _MIN_BARS:
            if i + 1 < _EMA120_BARS:
                row = {**row, 'EMA120': None}
            score, _, _, state, reason = backtest.calculate_daily_status(row, prev, thresholds=thresholds)
        diff = row['close'] - prev['close'] if prev and prev['close'] else None
        out.append({"date": row['date'], "close": row['close'], "diff": diff,
                    "rate": None if diff is None else diff / prev['close'] * 100,
                    "state": state, "score": score, "reason": reason})
    return out


def streak(days):
    """마지막 날과 같은 상태가 며칠째인가."""
    n = 0
    for d in reversed(days):
        if d["state"] != days[-1]["state"]:
            break
        n += 1
    return n


def _basis(last, is_us):
    """마지막 날짜 칸의 상태 — '장중' / '잠정' / '확정'."""
    if is_us:
        return "장중" if api.us_session_phase() == 'regular' and last == utils.market_today(True) else "확정"
    now = datetime.now()
    if last == now.strftime('%Y%m%d') and api.domestic_session_phase() == 'krx':
        return "장중"
    final_after = timedelta(days=1, hours=7) if config.session.is_toss else timedelta(hours=_FINAL_HM[0],
                                                                                      minutes=_FINAL_HM[1])
    return "잠정" if now < datetime.strptime(last, '%Y%m%d') + final_after else "확정"


def _marks_of():
    """코드 → 종목명 뒤 표시 기호('-' 제한 · '+' 개별 룰 · '=' 메모 · '*' 예약). 메뉴 2 표와 같은 순서다."""
    from modules import auto_trade
    try:
        reserved = {o['code'] for o in db_manager.db.get_pending_reserved_orders()}
    except Exception as e:      # noqa: BLE001 - 표시 보조 정보 — 실패해도 표는 그린다
        logger.debug(f"[신호 흐름] 예약 주문 조회 실패(표시만 생략): {e}")
        reserved = set()
    sets = (("-", auto_trade.get_restricted_stocks()),
            ("+", {r['code'] for r in db_manager.db.get_all_stock_strategies()}),
            ("=", utils.get_memo_codes()), ("*", reserved))
    return lambda code: "".join(m for m, codes in sets if code in codes)


def _name_color(df):
    """종목명 색 — 메뉴 2 와 같은 국면 룰. 판정하지 못하면 기본색."""
    try:
        return analysis.REGIME_DISPLAY[analysis.classify_regime_from_df(df)['regime']][1]
    except Exception:      # noqa: BLE001 - 색은 보조 정보다
        return "white"


def _collect(groups):
    """그룹마다 (이름, 미국 여부, 종목 목록). 종목 = {name, code, color, marks, days(실패면 None), no_flow}."""
    from modules.auto_trade.engine import build_buy_thresholds
    rules = {r['code']: r for r in db_manager.db.get_all_stock_strategies()}
    marks_of = _marks_of()
    stocks = [(key, s) for _, key, _, _ in groups for s in config.session.stock_data.get(key, [])]
    us_codes = [s['code'] for key, s in stocks if key.endswith('_us')]

    with _progress() as progress:
        task = progress.add_task("[cyan]일봉 조회 및 날짜별 신호 계산 중...[/cyan]", total=len(stocks) + bool(us_codes))
        us = {}
        if us_codes:
            try:
                us = _us_frames(us_codes)
            except Exception as e:
                logger.error(f"[신호 흐름] 미국 일봉 조회 실패: {e}")
            progress.advance(task)

        def _one(key, s):
            code, is_us = s['code'], key.endswith('_us')
            row = {"name": s['name'], "code": code, "color": "white", "marks": marks_of(code),
                   "days": None, "no_flow": False}
            try:
                df = us.get(code) if is_us else _domestic_frame(code)
                if df is not None and not df.empty:
                    row["color"] = _name_color(df)
                    rule = rules.get(code)
                    row["days"] = daily_states(df, build_buy_thresholds(rule) if rule else None)
                    row["no_flow"] = not is_us and backtest._SMART_MONEY_SOURCE.get(code) is None
            except Exception as e:
                logger.error(f"[신호 흐름] {s['name']}({code}) 계산 실패: {e}")
            progress.advance(task)
            return row

        with concurrent.futures.ThreadPoolExecutor(max_workers=_WORKERS) as ex:
            rows = list(ex.map(lambda a: _one(*a), stocks))

    result = []
    for _, key, label, _ in groups:
        members = [r for (k, _), r in zip(stocks, rows) if k == key]        # 관심 종목에 등록된 순서
        if members:
            result.append((label, key.endswith('_us'), members))
    return result


def _md(date):
    return f"{date[4:6]}-{date[6:]}"


def _state_cell(state):
    return f"[{STATE_COLORS.get(state, 'white')}]{state}[/]"


def _name_cell(r):
    """국면 색 종목명 + 표시 기호. 이름은 자르지 않는다."""
    cell = Text(r["name"], style=r["color"])
    for m in r["marks"]:
        cell.append(m, style="magenta" if m == "*" else "dim")
    return cell


def _title(head, last, is_us):
    return f"{head} (종가 기준 · {_md(last)} {_basis(last, is_us)})"


def _group_table(label, is_us, members, first_no):
    """한 그룹의 표(메뉴 2 표와 같은 모양 + 번호). 날짜 칸은 그룹 안 종목들의 날짜를 모아 정한다(거래정지로 봉이 없는 날은 '-')."""
    dates = sorted({d["date"] for r in members for d in (r["days"] or [])})[-TABLE_DAYS:]
    title = _title(f"{label} 신호 흐름", dates[-1], is_us) if dates else f"{label} 신호 흐름"
    table = Table(title=f"\n{title}", box=box.HORIZONTALS, header_style="dim", border_style="dim",
                  collapse_padding=True)
    table.add_column("No.", justify="right", no_wrap=True)
    table.add_column("종목명", style="white", overflow="fold")
    table.add_column("코드", justify="center", style="dim", no_wrap=True)
    for d in dates:
        table.add_column(_md(d), justify="center", no_wrap=True)
    table.add_column("점수", justify="right", no_wrap=True)
    table.add_column("연속", justify="right", no_wrap=True)

    for i, r in enumerate(members):
        no = first_no + i
        if i and i % 5 == 0:
            table.add_section()
        if not r["days"]:
            table.add_row(str(no), _name_cell(r), r["code"], *["[dim]-[/dim]"] * (len(dates) + 1), "[red]조회 실패[/red]")
            continue
        by_date = {d["date"]: d["state"] for d in r["days"]}
        last, n = r["days"][-1], streak(r["days"])
        current = last["score"] is not None and last["date"] == dates[-1]
        table.add_row(str(no), _name_cell(r), r["code"], *[_state_cell(by_date.get(d, "-")) for d in dates],
                      f"{last['score']:.1f}" if current else "[dim]-[/dim]",
                      f"{n}일{'+' if n >= STREAK_DAYS else ''}" if current else "[dim]-[/dim]")
    return table


def _change_cell(d, is_us):
    """'+7,000 (+2.25%)' — 메뉴 2 의 등락폭 (등락률) 칸과 같은 모양. 전날 봉이 없으면 '-'."""
    if d["diff"] is None:
        return "[dim]-[/dim]"
    color = "red" if d["diff"] > 0 else ("blue" if d["diff"] < 0 else "white")
    diff = f"{d['diff']:+,.2f}" if is_us else f"{d['diff']:+,.0f}"
    return f"[{color}]{diff}[/]{utils.CELL_PART_SEP}[{color}]({d['rate']:+.2f}%)[/]"


def _detail_table(row, is_us):
    """한 종목의 날짜별 표. 모양은 전체 표와 같다(국면 색 종목명 + 표시 기호, 5줄마다 구분선)."""
    days = row["days"]
    title = Text("\n").append_text(_name_cell(row))
    title.append_text(Text.from_markup(_title(f" ({row['code']}) 날짜별 신호", days[-1]["date"], is_us)))
    table = Table(title=title, box=box.HORIZONTALS, header_style="dim", border_style="dim", collapse_padding=True)
    for head, justify in (("일자", "center"), ("종가", "right"), ("등락폭 (등락률)", "right"), ("상태", "center"),
                          ("점수", "right")):
        table.add_column(head, justify=justify, no_wrap=True)
    table.add_column("이유", justify="left", max_width=REASON_WIDTH, overflow="fold")
    shown = days[-DETAIL_DAYS:][::-1]
    changes = utils.align_cell_parts([_change_cell(d, is_us) for d in shown])
    for i, (d, change) in enumerate(zip(shown, changes)):
        if i and i % 5 == 0:
            table.add_section()
        table.add_row(_md(d["date"]), f"${d['close']:,.2f}" if is_us else f"{d['close']:,.0f}", change,
                      _state_cell(d["state"]), "[dim]-[/dim]" if d["score"] is None else f"{d['score']:.1f}",
                      d["reason"])
    return table


def _print_groups(result):
    """표들을 이어서 그리고 (번호 → (종목, 미국 여부)) 목록을 돌려준다."""
    numbered = []
    for label, is_us, members in result:
        config.console.print(_group_table(label, is_us, members, len(numbered) + 1), width=TABLE_WIDTH, crop=False)
        numbered.extend((r, is_us) for r in members)
    analysis.print_mark_legend({m for r, _ in numbered for m in r["marks"]})
    failed = [r["name"] for r, _ in numbered if not r["days"]]
    if failed:
        config.console.print(f"[red]조회 실패 {len(failed)}종목: {', '.join(failed)}[/red]")
    if any(is_us for _, is_us in numbered):
        day = _us_last_open_day()
        late = [r["code"] for r, is_us in numbered if is_us and r["days"] and r["days"][-1]["date"] < day]
        if late:
            config.console.print(f"[yellow]미국 {_md(day)} 종가를 받지 못해 그 전 거래일까지만 계산한 {len(late)}종목: "
                                 f"{', '.join(late)}[/yellow]")
    no_flow = [r["name"] for r, _ in numbered if r["no_flow"]]
    if no_flow:
        config.console.print(f"[yellow]수급을 받지 못해 수급 가점 없이 계산한 {len(no_flow)}종목: "
                             f"{', '.join(no_flow)}[/yellow]")
    return numbered


def show_signal_history():
    """[2-6] 신호 흐름 화면."""
    choice = utils.show_menu("신호 흐름을 볼 종목을 선택하세요",
                             [(no, label, desc) for no, _, label, desc in _GROUPS] + [("5", "전체 보기", "View All")],
                             default_choice="5")
    if choice.lower() in ('b', 'q'):
        return False
    groups = [g for g in _GROUPS if choice in (g[0], "5")]
    context.USER_ACTION_BREADCRUMB.append(f"[{choice}] {groups[0][2] if len(groups) == 1 else '전체 보기'}")
    logger.info(f"운영자 실행: {' - '.join(context.USER_ACTION_BREADCRUMB)}")

    result = _collect(groups)
    if not result:
        config.console.print("[yellow]선택한 분류에 등록된 종목이 없습니다.[/yellow]")
        return True

    while True:
        numbered = _print_groups(result)
        while True:
            config.console.print("\n[dim]날짜별 이유를 보려면 종목 번호를 입력하세요 (이전: b, 메인: q)[/dim]")
            sel = Prompt.ask("선택", default="b", show_default=False).strip()
            if sel.lower() in ('b', 'q'):
                return False
            if sel.isdigit() and 1 <= int(sel) <= len(numbered):
                break
            config.console.print("[red]표에 있는 번호를 입력해주세요.[/red]")
        row, is_us = numbered[int(sel) - 1]
        if row["days"]:
            config.console.print(_detail_table(row, is_us), crop=False)
            analysis.print_mark_legend(row["marks"])
        else:
            config.console.print(f"[red]{row['name']}: 일봉을 받지 못했습니다. 메뉴를 다시 열면 다시 조회합니다.[/red]")
        if Prompt.ask("\n[dim]Enter 를 누르면 표로 돌아갑니다 (메인: q)[/dim]", default="",
                      show_default=False).strip().lower() == 'q':
            return False
