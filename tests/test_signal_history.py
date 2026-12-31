"""[2-6] 신호 흐름 — 그날 정규장 종가 기준의 날짜별 상태."""
import re
from datetime import datetime
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest
from rich.cells import cell_len
from rich.console import Console

import config
from core import context
from modules import analysis, judgment, signal_history as sh


def _bars(n, last="20261229", seed=0):
    rng = np.random.default_rng(seed)
    close = 10000 * np.exp(np.cumsum(rng.normal(0.001, 0.02, n)))
    dates = pd.bdate_range(end=pd.Timestamp(last), periods=n).strftime('%Y%m%d')
    return pd.DataFrame({'date': dates, 'open': close * 0.995, 'high': close * 1.01, 'low': close * 0.985,
                         'close': close, 'volume': rng.integers(1e5, 1e6, n).astype(float)})


def _day(date, state, score=5.0):
    return {"date": date, "close": 100.0, "diff": 1.0, "rate": 1.01, "state": state, "score": score, "reason": "이유"}


class _Clock(datetime):
    fixed = datetime(2026, 12, 29, 21, 0)

    @classmethod
    def now(cls, tz=None):
        return cls.fixed


@pytest.fixture
def clock(monkeypatch):
    monkeypatch.setattr(sh, 'datetime', _Clock)

    def _set(*a):
        monkeypatch.setattr(_Clock, 'fixed', datetime(*a))
    return _set


@pytest.fixture
def screen(monkeypatch):
    con = Console(width=135, record=True, theme=config.CONSOLE_THEME, file=open('/dev/null', 'w'))
    monkeypatch.setattr(config, 'console', con)
    return con


# ---------------------------------------------------------------- 판정
@pytest.mark.parametrize("seed", range(4))
@pytest.mark.parametrize("n", [90, 250])
def test_each_day_equals_menu2_judgment_on_bars_up_to_that_day(seed, n):
    """각 날짜의 상태 = 그날까지의 봉만 메뉴 2 방식(calculate_indicators + classify_stock_state)에 넣은 상태."""
    df = _bars(n, seed=seed)
    days = sh.daily_states(df.assign(smart_money=False))
    for d in days[-15:]:
        cut = df[df['date'] <= d['date']]
        ind = analysis.indicators.calculate_indicators(cut)
        hi, lo = analysis._w52_band(cut)
        pos = (cut['close'].iloc[-1] - lo) / (hi - lo) * 100
        state, _, _ = analysis.classify_stock_state(df=cut, ind=ind, prev_rsi=ind.get('prev_rsi'), w52_pos=pos)
        assert d['state'] == state, d['date']


def test_short_history_is_unknown_not_a_signal():
    """60봉이 안 되는 날은 '-' 다 — 지수이동평균은 첫 봉부터 값을 내므로 막지 않으면 매수로 나온다."""
    days = sh.daily_states(_bars(62).assign(smart_money=False))
    assert [d['state'] == '-' for d in days[-4:]] == [True, False, False, False]
    assert days[-4]['score'] is None and days[-1]['score'] is not None


def test_state_colors_match_the_judgment():
    src = open(judgment.__file__, encoding='utf-8').read()
    pairs = set(re.findall(r'return "([^"]+)", "\[(\w+)\]"', src))
    assert {s for s, _ in pairs} == set(sh.STATE_COLORS)
    assert all(sh.STATE_COLORS[s] == c for s, c in pairs)


def test_streak_counts_only_the_current_state():
    assert sh.streak([_day("1", "매수"), _day("2", "관심"), _day("3", "매수"), _day("4", "매수")]) == 2


# ---------------------------------------------------------------- 일봉
@pytest.mark.parametrize("before_open, provisional, last", [
    (False, False, "20261229"),
    (True, False, "20261228"),        # 개장 전의 오늘 봉은 종가가 없다
    (False, True, "20261228"),        # 정규장 종가를 못 받으면 애프터마켓 가격이 종가 자리에 있다
])
def test_domestic_today_bar_is_used_only_when_it_is_a_regular_close(clock, before_open, provisional, last):
    clock(2026, 12, 29, 21, 0)
    df = _bars(250)
    df['date'] = pd.to_datetime(df['date']).dt.strftime('%Y-%m-%d')
    if provisional:
        df.attrs['provisional_close'] = True
    with patch('api.get_chart_data', return_value=df), patch('api.get_investor_trend', return_value=[]), \
            patch('api._before_krx_regular_open', return_value=before_open):
        assert sh._domestic_frame("005930")['date'].iloc[-1] == last


@pytest.mark.parametrize("phase, today, last", [
    ('pre', '20261229', '20261228'), ('day', '20261229', '20261228'),
    ('regular', '20261229', '20261229'), ('after', '20261229', '20261229'), ('closed', '20261229', '20261229')])
def test_us_bar_of_an_unopened_session_is_dropped(phase, today, last):
    b = _bars(80)
    one = b.drop(columns='date').rename(columns=str.title).set_index(pd.to_datetime(b['date']))
    dead = one * np.nan
    raw = pd.concat({"AAPL": one, "DEAD": dead}, axis=1)
    with patch('api.fetch_yfinance_data', return_value=raw), patch('api.us_session_phase', return_value=phase), \
            patch.object(sh.utils, 'market_today', return_value=today):
        out = sh._us_frames(["AAPL", "DEAD", "NONE"])
    assert set(out) == {"AAPL"}                      # 못 받은 종목은 '없음'이 아니라 실패로 간다
    assert out["AAPL"]['date'].iloc[-1] == last


def _yahoo_blank_close():
    """마감 뒤 몇 시간 동안의 야후 일봉 — 마지막 날은 거래량만 있고 가격이 비어 있다(2026-12-31 10:05 KST 실측)."""
    b = _bars(80, last="20261230")
    one = b.drop(columns='date').rename(columns=str.title).set_index(pd.to_datetime(b['date']))
    one.loc[one.index[-1], ['Open', 'High', 'Low', 'Close']] = np.nan
    return pd.concat({"AAPL": one}, axis=1)


class _Ticker:
    def __init__(self, day="2026-12-30", low=338.12, price=339.98, sold="2026-12-30 16:00"):
        self.bar = pd.DataFrame({'Open': [342.28], 'High': [343.18], 'Low': [low], 'Close': [np.nan]},
                                index=pd.DatetimeIndex([day], tz='America/New_York'))
        self.history_metadata = {'regularMarketPrice': price,
                                 'regularMarketTime': int(pd.Timestamp(sold, tz='America/New_York').timestamp())}

    def history(self, **kw):
        assert kw['auto_adjust'] is False            # 수정주가로 받으면 시가·고가·저가까지 빈다
        return self.bar


@pytest.mark.parametrize("ticker, last", [
    (_Ticker(), "20261230"),
    (_Ticker(price=None), "20261229"),
    (_Ticker(sold="2026-12-29 16:00"), "20261229"),      # 전날 가격을 그날 종가로 쓰지 않는다
    (_Ticker(day="2026-12-29"), "20261229"),
    (_Ticker(low=np.nan), "20261229"),
    (None, "20261229"),                                  # 조회 자체가 실패
])
def test_us_blank_close_is_filled_with_the_regular_price(ticker, last):
    def call(code, fn):
        if ticker is None:
            raise RuntimeError("Too Many Requests")
        return fn(ticker)
    with patch('api.fetch_yfinance_data', return_value=_yahoo_blank_close()), \
            patch('api.us_session_phase', return_value='day'), patch('api.yf_ticker_call', side_effect=call), \
            patch.object(sh.utils, 'market_today', return_value='20261231'):
        df = sh._us_frames(["AAPL"])["AAPL"]
    assert df['date'].iloc[-1] == last and not df['close'].isna().any()
    if last == "20261230":
        assert df[['open', 'high', 'low', 'close']].iloc[-1].tolist() == [342.28, 343.18, 338.12, 339.98]


def test_us_blank_rows_do_not_shorten_the_bars():
    """다른 종목에만 있는 날의 빈 줄은 250봉에 세지 않는다 — 봉 수가 다르면 지수이동평균이 달라진다."""
    b = _bars(300)
    one = b.drop(columns='date').rename(columns=str.title).set_index(pd.to_datetime(b['date']))
    one.iloc[-5] = np.nan
    with patch('api.fetch_yfinance_data', return_value=pd.concat({"AAPL": one}, axis=1)), \
            patch('api.us_session_phase', return_value='after'):
        assert len(sh._us_frames(["AAPL"])["AAPL"]) == sh._BARS


@pytest.mark.parametrize("et, expected", [
    ((2026, 12, 30, 9, 29), "20261229"), ((2026, 12, 30, 9, 30), "20261230"), ((2026, 12, 30, 20, 5), "20261230"),
    ((2026, 12, 28, 3, 0), "20261224"), ((2027, 1, 1, 12, 0), "20261231")])       # 주말·성탄절 · 새해 첫날
def test_us_last_open_day(et, expected):
    with patch('api.now_us_eastern', return_value=datetime(*et)):
        assert sh._us_last_open_day() == expected


def test_missing_us_day_is_told(monkeypatch, screen):
    """마지막 정규장 날의 봉이 없으면 하루 전 상태임을 표 아래에 말한다."""
    monkeypatch.setattr(sh, '_us_last_open_day', lambda: "20261230")
    monkeypatch.setattr(sh, '_basis', lambda last, is_us: "확정")
    rows = [{"name": c, "code": c, "color": "red", "marks": "", "no_flow": False, "days": [_day(d, "매수")]}
            for c, d in (("AAPL", "20261229"), ("NVDA", "20261230"))]
    sh._print_groups([("미국 주식", True, rows)])
    assert "미국 12-30 종가를 받지 못해 그 전 거래일까지만 계산한 1종목: AAPL" in screen.export_text()


@pytest.mark.parametrize("now, phase, toss, expected", [
    ((2026, 12, 29, 10, 0), 'krx', False, "장중"),
    ((2026, 12, 29, 15, 45), 'nxt_after', False, "잠정"),
    ((2026, 12, 29, 20, 19), 'closed', False, "잠정"),
    ((2026, 12, 29, 20, 20), 'closed', False, "확정"),
    ((2026, 12, 29, 22, 0), 'closed', True, "잠정"),        # 토스 수급은 다음날 아침에 온다
    ((2026, 12, 30, 7, 0), 'closed', True, "확정"),
    ((2026, 12, 30, 10, 0), 'krx', False, "확정"),          # 어제 봉이 마지막이면 장중이 아니다
])
def test_domestic_label(clock, monkeypatch, now, phase, toss, expected):
    clock(*now)
    monkeypatch.setattr(config.session, 'is_toss', toss, raising=False)
    with patch('api.domestic_session_phase', return_value=phase):
        assert sh._basis("20261229", False) == expected


@pytest.mark.parametrize("phase, expected", [('regular', "장중"), ('after', "확정"), ('day', "확정")])
def test_us_label(phase, expected):
    with patch('api.us_session_phase', return_value=phase), \
            patch.object(sh.utils, 'market_today', return_value="20261229"):
        assert sh._basis("20261229", True) == expected


# ---------------------------------------------------------------- 화면
def _run(monkeypatch, answers, stocks, frames, rules=()):
    monkeypatch.setattr(config.session, 'stock_data', stocks)
    monkeypatch.setattr(context, 'USER_ACTION_BREADCRUMB', ["[2]", "[6] 신호 흐름"])
    monkeypatch.setattr(sh, '_domestic_frame', lambda code: frames[code])
    monkeypatch.setattr(sh, '_basis', lambda last, is_us: "확정")
    with patch('rich.prompt.Prompt.ask', side_effect=answers), \
            patch.object(sh.db_manager.db, 'get_all_stock_strategies', return_value=list(rules)):
        return sh.show_signal_history()


def test_screen_lists_all_stocks_and_shows_reasons(monkeypatch, screen):
    stocks = {"stocks_kr": [{"name": "실패종목", "code": "000001"}, {"name": "정상종목", "code": "000002"}]}
    frames = {"000001": None, "000002": _bars(250).assign(smart_money=False)}
    assert _run(monkeypatch, ["1", "9", "1", "", "2", "", "b"], stocks, frames) is False
    out = screen.export_text()
    assert "조회 실패 1종목: 실패종목" in out          # 실패한 종목을 표에서 빼지 않고 말한다
    assert "표에 있는 번호를 입력해주세요" in out
    assert "국내 주식 신호 흐름 (종가 기준 · 12-29 확정)" in out
    assert out.count("정상종목 (000002) 날짜별 신호") == 1
    assert out.count("국내 주식 신호 흐름") == 3        # 상세를 보고 나면 표로 돌아온다


def test_rows_keep_the_watchlist_order(monkeypatch):
    """상태·점수·조회 실패와 상관없이 관심 종목에 등록된 순서다(메뉴 2 와 같다)."""
    days = {"A": [_day("20261228", "매도"), _day("20261229", "매도")],
            "B": [_day("20261228", "매도"), _day("20261229", "매수", 7.0)],
            "C": [_day("20261228", "관심"), _day("20261229", "매수", 9.0)], "D": None}
    monkeypatch.setattr(sh, 'daily_states', lambda df, thresholds=None: days[df['code'].iloc[0]])
    monkeypatch.setattr(config.session, 'stock_data', {"stocks_kr": [{"name": c, "code": c} for c in "DABC"]})
    monkeypatch.setattr(sh, '_domestic_frame',
                        lambda code: pd.DataFrame({'code': [code]}) if days[code] else None)
    with patch.object(sh.db_manager.db, 'get_all_stock_strategies', return_value=[]):
        (_, _, members), = sh._collect([sh._GROUPS[0]])
    assert [m['code'] for m in members] == ["D", "A", "B", "C"]


def test_table_follows_menu2_format(monkeypatch, screen):
    """5줄마다 구분선 · 종목명 뒤 표시 기호 · 나온 기호의 뜻만 아래에 적는다."""
    rows = [{"name": f"종목{i}" if i else "아주긴종목이름" * 2, "code": f"00000{i}", "color": "red",
             "marks": "" if i else "+=", "days": [_day("20261229", "매수")], "no_flow": False} for i in range(7)]
    monkeypatch.setattr(sh, '_basis', lambda last, is_us: "확정")
    sh._print_groups([("국내 주식", False, rows)])
    lines = screen.export_text().splitlines()
    assert "아주긴종목이름" * 2 + "+=" in next(x for x in lines if "000000" in x)
    at = {c: next(i for i, x in enumerate(lines) if c in x) for c in ("000004", "000005", "000006")}
    assert at["000005"] - at["000004"] == 2 and "───" in lines[at["000004"] + 1]
    assert at["000006"] - at["000005"] == 1
    legend = next(x for x in lines if "※" in x)
    assert "개별 룰" in legend and "메모" in legend and "제한" not in legend and "예약" not in legend


@pytest.mark.parametrize("is_us", [False, True])
def test_detail_follows_the_same_format(monkeypatch, is_us):
    """종목명 뒤 표시 기호 · 5줄마다 구분선 · 등락폭 (등락률) · 폭 135열 이내."""
    monkeypatch.setattr(sh, '_basis', lambda last, is_us: "확정")
    days = [dict(_day(f"202612{d:02d}", "강매수", 10.0), close=1234567.0, diff=-123456.0, rate=-12.34,
                 reason="추세 전환 초기 신호, " * 12) for d in range(1, 13)]
    days[0]["diff"] = days[0]["rate"] = None
    row = {"name": "종목", "code": "000001", "color": "red", "marks": "+=", "days": days}
    table = sh._detail_table(row, is_us)
    con = Console(width=300, record=True, file=open('/dev/null', 'w'))
    assert con.measure(table).maximum <= 135
    con.print(table)
    lines = con.export_text().splitlines()
    assert "…" not in "\n".join(lines)               # 이유는 잘리지 않고 줄이 바뀐다
    assert any("종목+= (000001) 날짜별 신호 (종가 기준 · 12-12 확정)" in x for x in lines)
    assert ("-123,456.00 (-12.34%)" if is_us else "-123,456 (-12.34%)") in "\n".join(lines)
    at = [next(i for i, x in enumerate(lines) if x.split()[:1] == [f"12-{d:02d}"]) for d in (12, 8, 7)]
    assert any("───" in x for x in lines[at[1]:at[2]]) and not any("───" in x for x in lines[at[0]:at[1]])


def test_reason_wraps_without_losing_characters(monkeypatch):
    """줄이 바뀌는 자리의 쉼표가 '…' 로 바뀌던 것(2026-12-29 현대차 12-28 줄)."""
    monkeypatch.setattr(sh, '_basis', lambda last, is_us: "확정")
    base = "추세 전환 초기 신호 5개 (단기 골든크로스(5>20), MACD 골든크로스, +DI 우위, 수급 유입, 60일선 근접/돌파)"
    for pad in range(8):
        reason = "가" * pad + "a" * (pad % 2) + base
        row = {"name": "종목", "code": "000001", "color": "red", "marks": "",
               "days": [dict(_day("20261228", "관심"), reason=reason)]}
        con = Console(width=135, record=True, file=open('/dev/null', 'w'))
        con.print(sh._detail_table(row, False))
        body = con.export_text().split("관심", 1)[1].split("5.0", 1)[1].split("───")[0]
        assert "".join(body.split()) == "".join(reason.split())


def test_marks_come_from_the_same_sources_as_menu2(monkeypatch):
    from modules import auto_trade
    monkeypatch.setattr(auto_trade, 'get_restricted_stocks', lambda: {"A": {}})
    monkeypatch.setattr(sh.utils, 'get_memo_codes', lambda: {"A", "B"})
    with patch.object(sh.db_manager.db, 'get_all_stock_strategies', return_value=[{'code': 'A'}]), \
            patch.object(sh.db_manager.db, 'get_pending_reserved_orders', return_value=[{'code': 'B'}]):
        marks = sh._marks_of()
    assert (marks("A"), marks("B"), marks("C")) == ("-+=", "=*", "")


def test_individual_rule_reaches_the_judgment(monkeypatch):
    got = {}
    monkeypatch.setattr(sh, 'daily_states', lambda df, thresholds=None: got.update({df['code'].iloc[0]: thresholds}))
    monkeypatch.setattr(config.session, 'stock_data', {"stocks_kr": [{"name": c, "code": c} for c in "AB"]})
    monkeypatch.setattr(sh, '_domestic_frame', lambda code: pd.DataFrame({'code': [code]}))
    with patch.object(sh.db_manager.db, 'get_all_stock_strategies', return_value=[{'code': 'A', 'buy_score': 9.5}]):
        sh._collect([sh._GROUPS[0]])
    assert got['A']['BUY_SCORE'] == 9.5 and got['B'] is None


@pytest.mark.parametrize("width", [135, 120])
def test_long_name_is_never_cut(monkeypatch, width):
    """긴 이름은 '…' 로 자르지 않는다. 135열(또는 더 좁은 터미널)을 넘으면 이름만 줄을 바꾼다."""
    con = Console(width=width, record=True, theme=config.CONSOLE_THEME, file=open('/dev/null', 'w'))
    monkeypatch.setattr(config, 'console', con)
    monkeypatch.setattr(sh, '_basis', lambda last, is_us: "확정")
    days = [_day("20261101", "강매수")] * 60 + [_day(f"202612{d:02d}", "강매수", 10.0) for d in range(1, 11)]
    name = "Direxion Semiconductor Bull 3X Shares ETF"
    rows = [{"name": name, "code": "0080G0", "color": "red", "marks": "-+=*", "days": days, "no_flow": False}] * 100
    sh._print_groups([("미국 ETF", True, rows)])
    text = con.export_text()
    table = text.split("※")[0]
    assert "…" not in table and max(cell_len(x.rstrip()) for x in table.splitlines()) <= width
    lines = table.splitlines()
    at = next(i for i, x in enumerate(lines) if x.split()[:1] == ["100"])
    first = lines[at]
    assert first.count("강매수") == 10 and "10.0" in first and "70일+" in first
    left = first.index("Direxion")
    got = first[left:first.index("0080G0")] + "".join(x for x in lines[at + 1:] if "───" not in x)
    assert "".join(got.split()) == name.replace(" ", "") + "-+=*"


def test_menu2_number6_opens_signal_history():
    with patch('rich.prompt.Prompt.ask', side_effect=["6", "q"]), \
            patch.object(sh, 'show_signal_history', return_value=False) as show:
        analysis.show_stock_analysis()
    show.assert_called_once()
