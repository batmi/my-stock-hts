import pytest
from unittest.mock import patch, MagicMock
from modules import market
import pandas as pd

@patch('modules.market.api.fetch_yfinance_data')
@patch('modules.market.yf.Tickers')
def test_show_market_indices_full_coverage(mock_tickers, mock_fetch):
    """시장 지수 조회 전체 커버리지 테스트"""
    # 1. Mock yfinance data (Daily & Intraday)
    dates = pd.date_range(start='2023-01-01', periods=10)
    
    # MultiIndex Mocking for fetch_yfinance_data (Ticker, Price)
    cols = pd.MultiIndex.from_product([['^KS11', '^KQ11', 'KRW=X'], ['Open', 'High', 'Low', 'Close', 'Volume']])
    data = pd.DataFrame(100, index=dates, columns=cols)
    mock_fetch.return_value = data
    
    # 2. Mock Tickers fast_info
    mock_ticker_obj = MagicMock()
    mock_ticker_obj.fast_info.last_price = 2500.0
    mock_ticker_obj.fast_info.regular_market_previous_close = 2490.0
    mock_ticker_obj.fast_info.year_high = 2600.0
    
    mock_tickers.return_value.tickers = {
        '^KS11': mock_ticker_obj,
        '^KQ11': mock_ticker_obj,
        'KRW=X': mock_ticker_obj
    }
    
    # 3. Run
    with patch('rich.prompt.Prompt.ask', side_effect=["8", "q"]):
        with patch('config.console.print') as mock_print:
            market.show_market_indices()
            assert mock_print.call_count > 0

@patch('modules.market.api.fetch_yfinance_data')
@patch('modules.market.yf.Tickers')
def test_index_daily_bulk_asks_for_unadjusted_prices(mock_tickers, mock_fetch):
    """[2026-12-13] 표의 MSCI 대용 ETF(URTH·EEM·ACWI)는 배당을 준다 — 일봉을 수정주가로 받으면 fast_info 가 실패해
    일봉으로 대신할 때 52주 고점·배당락 날 전일가가 비수정 현재가와 섞인다. 일괄 일봉은 auto_adjust=False 로 받는다."""
    dates = pd.date_range(start='2023-01-01', periods=10)
    cols = pd.MultiIndex.from_product([['ACWI'], ['Open', 'High', 'Low', 'Close', 'Volume']])
    mock_fetch.return_value = pd.DataFrame(100, index=dates, columns=cols)
    mock_tickers.return_value.tickers = {}
    market._MARKET_YF_CACHE.clear()
    with patch('config.console.print'):
        market._show_market_indices_core(["MSCI 전세계"])
    daily = [c for c in mock_fetch.call_args_list if c.kwargs.get("period") == "1y"]
    assert daily, "일괄 일봉 조회가 불려야 한다"
    assert all(c.kwargs.get("auto_adjust") is False for c in daily)
