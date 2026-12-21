from unittest.mock import patch
from core import utils
import config
from core import context


def test_get_tick_size_domestic():
    """국내 주식 호가 단위 테스트"""
    assert utils.get_tick_size(1000, False) == 1
    assert utils.get_tick_size(3000, False) == 5
    assert utils.get_tick_size(15000, False) == 10
    assert utils.get_tick_size(40000, False) == 50
    assert utils.get_tick_size(150000, False) == 100
    assert utils.get_tick_size(300000, False) == 500
    assert utils.get_tick_size(1000000, False) == 1000


def test_get_tick_size_overseas():
    """해외 주식 호가 단위 테스트"""
    assert utils.get_tick_size(150.50, True) == 0.01


def test_adjust_to_tick():
    """호가 단위에 맞춘 가격 보정 테스트"""
    # Domestic
    assert utils.adjust_to_tick(1234, False) == 1234  # 1 unit
    # 3456 / 5 = 691.2 -> 691 * 5 = 3455
    assert utils.adjust_to_tick(3456, False) == 3455

    # Overseas
    assert utils.adjust_to_tick(150.123, True) == 150.12


def test_account_context():
    """계좌 컨텍스트 매니저 테스트"""
    # 1. 설정: 가짜 계좌 정보 설정
    config.session.cano = "11111111"
    config.session.auto_cano = "22222222"
    context.trade_context.use_auto_account = False

    # 2. 테스트: 자동 계좌 컨텍스트 진입 시 use_auto_account가 True로 설정되는지 확인
    with utils.AccountContext("22222222"):
        assert context.trade_context.use_auto_account is True

    # 3. 테스트: 컨텍스트 종료 후 use_auto_account가 원래대로 돌아오는지 확인
    assert context.trade_context.use_auto_account is False

    # 4. 테스트: 메인 계좌 컨텍스트 진입 시 use_auto_account가 False로 설정되는지 확인
    context.trade_context.use_auto_account = True  # 다시 True로 설정
    with utils.AccountContext("11111111"):
        assert context.trade_context.use_auto_account is False

    # 5. 최종 확인: 컨텍스트 종료 후 use_auto_account가 원래대로 돌아오는지 확인
    assert context.trade_context.use_auto_account is True


@patch("yfinance.Ticker")
def test_get_exchange_rate_failure(mock_ticker):
    """환율 조회 실패 시 기본 환율 반환 테스트"""
    mock_ticker.side_effect = Exception("Connection Error")
    original_default_exchange_rate = config.DEFAULT_EXCHANGE_RATE
    config.DEFAULT_EXCHANGE_RATE = 1450.0  # 테스트를 위해 임시로 설정
    assert utils.get_exchange_rate() == 1450.0
    config.DEFAULT_EXCHANGE_RATE = original_default_exchange_rate # 원래 값으로 복원


def test_adjust_to_tick_invalid_input():
    """adjust_to_tick에 잘못된 입력이 들어왔을 때 0을 반환하는지 확인"""
    assert utils.adjust_to_tick("abc", False) == 0

def _render_list(monkeypatch, call):
    """목록 선택 함수를 b(이전)로 바로 빠져나오게 하고, 찍힌 화면을 글자로 돌려준다."""
    from rich.console import Console
    rec = Console(width=120, record=True)
    monkeypatch.setattr(config, 'console', rec)
    monkeypatch.setattr(utils.Prompt, 'ask', lambda *a, **k: 'b')
    call()
    return rec.export_text()


def test_market_index_list_prints_in_two_columns(monkeypatch):
    """시장 지수 목록(55개)은 두 열로 — 세로로 먼저 채우고(왼쪽 1..28, 오른쪽 29..55) 번호 폭을 맞춘다."""
    from modules import market
    dict_list = [{'name': n, 'code': c} for n, c in market.ALL_INDICES]
    n = len(dict_list)
    rows = -(-n // 2)
    fmt = lambda i, s: f"[{i+1:>2}] {s['name']}"
    text = _render_list(monkeypatch, lambda: utils.search_stock_in_list(
        dict_list, title="시장 지수 목록", display_func=fmt, columns=2))
    lines = [l for l in text.splitlines() if l.strip().startswith("[")]

    assert len(lines) == rows, "두 열이면 줄 수가 절반(올림)이어야 한다"
    assert lines[0].startswith(fmt(0, dict_list[0])) and fmt(rows, dict_list[rows]) in lines[0]
    assert fmt(rows - 1, dict_list[rows - 1]) in lines[-1] and fmt(n - 1, dict_list[n - 1]) in text
    #  번호 폭이 같아 이름이 같은 칸에서 시작한다([ 1] 과 [10]).
    assert lines[0].index(dict_list[0]['name']) == lines[9].index(dict_list[9]['name'])
    #  오른쪽 열도 같은 칸에서 시작한다.
    from rich.cells import cell_len   # 한글은 두 칸이라 글자 위치가 아니라 화면 칸으로 잰다
    right = [cell_len(lines[r][:lines[r].index(fmt(rows + r, dict_list[rows + r]))]) for r in range(n - rows)]
    assert len(set(right)) == 1


def test_list_default_is_one_per_line(monkeypatch):
    """columns 를 주지 않는 다른 목록(종목 등)은 종전처럼 한 줄에 하나다."""
    items = [{'name': f"종목{i}", 'code': f"{i:06d}"} for i in range(5)]
    for fn in (utils.search_stock_in_list, utils.select_multiple_from_list):
        text = _render_list(monkeypatch, lambda: fn(items, title="t"))
        lines = [l.rstrip() for l in text.splitlines() if l.startswith("[")]
        assert lines == [f"[{i+1}] 종목{i} ({i:06d})" for i in range(5)]


def test_select_multiple_also_takes_columns(monkeypatch):
    """일괄 차트의 지수 고르기(select_multiple_from_list)도 같은 두 열 배치를 쓴다."""
    items = [{'name': f"지수{i}", 'code': str(i)} for i in range(5)]
    text = _render_list(monkeypatch, lambda: utils.select_multiple_from_list(
        items, title="t", display_func=lambda i, s: f"[{i+1:>2}] {s['name']}", columns=2))
    lines = [l.rstrip() for l in text.splitlines() if l.startswith("[")]
    assert len(lines) == 3 and "[ 4] 지수3" in lines[0] and lines[2] == "[ 3] 지수2"
