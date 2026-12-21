import pytest
from unittest.mock import patch, MagicMock
from modules.auto_trade import AutoTrader, ConclusionMonitor
import config
import time
import threading

@pytest.fixture
def trader():
    t = AutoTrader()
    t.is_running = False
    return t

@pytest.fixture(autouse=True)
def reset_singletons():
    ConclusionMonitor._instance = None
    AutoTrader._instance = None
    yield


@patch('modules.auto_trade.AutoTrader.initialize', return_value=True)
@patch('modules.auto_trade.threading.Thread')
def test_autotrader_start_stop(mock_thread_cls, mock_initialize, trader):
    """AutoTrader 시작 및 중지 로직 테스트"""
    # Mock 설정
    trader.initial_asset = 1000000 # initialize가 모의되었으므로 수동 설정

    # Thread Mock (실제 스레드 생성 방지 및 join 호출 검증용)
    mock_thread_instance = MagicMock()
    mock_thread_cls.return_value = mock_thread_instance

    # Start
    trader.start(interactive=False)
    assert trader.is_running is True
    mock_initialize.assert_called_once()
    assert mock_thread_instance.start.called

    # Stop
    trader.stop(use_status=False)
    assert trader.is_running is False
    mock_thread_instance.join.assert_called()

@patch('modules.auto_trade.api.get_domestic_balance')
@patch('modules.auto_trade.api.get_deposit_balance')
def test_print_status(mock_deposit, mock_balance, trader):
    """상태 출력 함수 테스트"""
    mock_balance.return_value = (
        [{'prdt_name': 'Samsung', 'pdno': '005930', 'hldg_qty': '10', 'pchs_avg_pric': '50000', 'prpr': '60000', 'evlu_amt': '600000', 'evlu_pfls_amt': '100000', 'evlu_pfls_rt': '20.0'}],
        [{'scts_evlu_amt': '600000', 'dnca_tot_amt': '400000'}]
    )
    mock_deposit.return_value = {'d2_deposit': 400000, 'foreign_deposit': 0}
    
    trader.initial_asset = 1000000
    
    with patch('config.console.print') as mock_print:
        trader.print_status()
        # 호출 여부만 확인 (내용 검증은 복잡함)
        assert mock_print.called

@patch('modules.auto_trade.api.get_domestic_balance', return_value=([], []))
@patch('modules.auto_trade.api.get_deposit_balance', return_value={'d2_deposit': 400000})
@patch('modules.auto_trade.api.is_holiday_today', return_value=False)
@patch('modules.analysis.get_market_regime_detail', side_effect=Exception("재생 안 함"))
def test_print_status_shows_market_filter_basis(_regime, _hol, _dep, _bal, trader, monkeypatch):
    """메뉴 5-3 상태표에 /status 와 같은 시장 필터 판정 근거 줄(지수/SMA·사유·지속 봉 수)이 나온다."""
    import pandas as pd
    from rich.console import Console
    from rich.table import Table
    from rich.cells import cell_len
    from core import indicators

    monkeypatch.setattr(config, 'USE_MARKET_FILTER', True)
    up = indicators.get_market_filter_detail(pd.Series([2000.0 + i for i in range(120)]), 80, 1.0)
    down = indicators.get_market_filter_detail(pd.Series([1000.0 - i for i in range(120)]), 80, 1.0)
    up.update(asof="2026-12-19", source="KRX")
    trader.market_index_status = {
        "KOSPI": {"is_healthy": True, "unknown": False, "current": up["close"], "filter": up},
        "KOSDAQ": {"is_healthy": False, "unknown": False, "current": down["close"], "filter": down},
    }

    tables = []
    with patch('config.console.print', side_effect=lambda *a, **k: tables.extend(x for x in a if isinstance(x, Table))):
        trader.print_status()
    rec = Console(width=200, record=True)
    for t in tables:
        rec.print(t)
    text = rec.export_text()

    assert "필터 근거" in text
    for basis in trader._format_market_filter_basis(up) + trader._format_market_filter_basis(down):
        assert basis in text, f"근거 줄이 빠졌다: {basis}"
    assert "12/19 KRX" in text
    assert max(cell_len(l.rstrip()) for l in text.splitlines()) <= 135, "상태표가 135열을 넘는다"


@patch('modules.auto_trade.api.get_domestic_balance', return_value=([], []))
@patch('modules.auto_trade.api.get_deposit_balance', return_value={'d2_deposit': 400000})
@patch('modules.auto_trade.api.is_holiday_today', return_value=False)
@patch('modules.analysis.get_market_regime_detail', side_effect=Exception("재생 안 함"))
def test_print_status_shows_basis_when_filter_off(_regime, _hol, _dep, _bal, trader, monkeypatch):
    """필터가 꺼져 있어도 메뉴 5-3 에 판정 근거가 나온다 — 새로 판정하고, (미적용)을 밝히고, 보류 종목 수는 없다.

    꺼져 있으면 루프가 캐시를 갱신하지 않으므로 남은 캐시(끄기 전 판정)를 쓰면 안 되고, 화면이 캐시를 바꿔도 안 된다.
    """
    import pandas as pd
    from rich.console import Console
    from rich.table import Table
    from core import indicators

    monkeypatch.setattr(config, 'USE_MARKET_FILTER', False)
    down = indicators.get_market_filter_detail(pd.Series([1000.0 - i for i in range(120)]), 80, 1.0)
    fresh = {"KOSPI": {"is_healthy": False, "unknown": False, "current": down["close"], "filter": down},
             "KOSDAQ": {"is_healthy": False, "unknown": True, "current": 0}}
    stale = {"KOSPI": {"is_healthy": True, "unknown": False, "current": 9999.0, "filter": None}}
    trader.market_index_status = dict(stale)
    monkeypatch.setattr('modules.auto_trade.market_filter_status', lambda m, df=None: fresh[m])

    tables = []
    with patch('config.console.print', side_effect=lambda *a, **k: tables.extend(x for x in a if isinstance(x, Table))), \
         patch.object(trader, '_get_skipped_stocks_count', return_value=(5, 5)) as skipped:
        trader.print_status()
    rec = Console(width=200, record=True)
    for t in tables:
        rec.print(t)
    text = rec.export_text()

    for basis in trader._format_market_filter_basis(down):
        assert basis in text, f"근거 줄이 빠졌다: {basis}"
    assert "9,999" not in text, "끄기 전 캐시 판정을 보였다"
    assert "미적용" in text
    assert "신규 매수 보류" not in text and "매수 보류" not in text.split("지수 추세")[1].split("\n")[0]
    assert "종목 매수 보류" not in text, "필터가 꺼져 있는데 보류 종목 수를 그렸다"
    skipped.assert_not_called()
    assert trader.market_index_status == stale, "화면 조회가 매매 루프의 캐시를 바꿨다"


def test_conclusion_monitor_loop():
    """체결 감시자 루프 테스트"""
    monitor = ConclusionMonitor()
    monitor.is_running = True
    monitor.thread = threading.current_thread() # 스레드 컨텍스트 설정
    
    # _check_conclusions를 Mocking하여 루프가 한 번 돌고 종료되도록 유도
    with patch.object(monitor, '_check_conclusions', return_value=(False, False)) as mock_check:
        # _is_market_open을 True로 고정하여 대기 로직 회피
        with patch.object(monitor, '_is_market_open', return_value=True):
            # time.sleep (초기 지연) 모킹
            with patch('time.sleep'):
                # event.wait를 모킹하여 루프 탈출 유도 (첫 번째 호출은 정상, 두 번째 호출에서 예외 발생)
                with patch.object(monitor.event, 'wait', side_effect=[None, Exception("Stop Loop")]):
                    try:
                        monitor._run_loop()
                    except Exception:
                        pass
                    
                    assert mock_check.called