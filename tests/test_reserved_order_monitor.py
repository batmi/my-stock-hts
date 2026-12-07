import pytest
import config
import os
import sys
from unittest.mock import patch, MagicMock
from datetime import datetime, timedelta
import pandas as pd

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from modules.reserved_order_monitor import ReservedOrderMonitor


@pytest.fixture(autouse=True)
def _domestic_market_open():
    """예약 주문 감시는 국내 시장 개장(NXT 포함) 중에만 발동한다.

    아래 테스트들은 정규장(12:00) 시나리오이므로 개장으로 고정한다.
    (실제 시각에 따라 결과가 달라지는 플래키를 막는다)
    """
    with patch('modules.reserved_order_monitor.api.domestic_trading_session_open', return_value=True):
        yield


@pytest.fixture
def monitor():
    """싱글톤 인스턴스 초기화용 피스처"""
    m = ReservedOrderMonitor()
    m.is_running = False
    m.chart_cache = {}
    return m

def test_monitor_start_stop(monitor):
    """모니터 스레드 시작 및 중지 테스트"""
    monitor.start()
    assert monitor.is_running is True
    monitor.stop()
    assert monitor.is_running is False

@patch('modules.reserved_order_monitor.db_manager.db.get_pending_reserved_orders')
@patch('modules.reserved_order_monitor.db_manager.db.update_reserved_order_status')
@patch('modules.reserved_order_monitor.api.send_telegram_message')
def test_check_orders_expire(mock_tg, mock_update, mock_get_orders, monitor):
    """기간 만료된 예약 주문 처리 테스트"""
    past_date = (datetime.now() - timedelta(days=1)).strftime("%Y%m%d")
    mock_get_orders.return_value = [
        {'id': 1, 'code': '005930', 'condition_type': 'LIMIT', 'target_price': 80000, 
         'order_type': 'sell', 'market': 'KR', 'name': '삼성전자', 'qty': 10, 'order_price': 0, 'expire_dt': past_date}
    ]
    
    monitor._check_orders()
    mock_update.assert_called_with(1, 'EXPIRED')
    mock_tg.assert_called_once()

@patch('modules.reserved_order_monitor.db_manager.db.get_pending_reserved_orders')
@patch('modules.reserved_order_monitor.api.get_current_price')
@patch('modules.reserved_order_monitor.ReservedOrderMonitor._execute_order')
def test_check_orders_limit_trigger(mock_execute, mock_get_price, mock_get_orders, monitor):
    """지정가 도달 조건(LIMIT) 트리거 테스트 (매도)"""
    mock_get_orders.return_value = [
        {'id': 2, 'code': '000660', 'condition_type': 'LIMIT', 'target_price': 150000, 
         'order_type': 'sell', 'market': 'KR', 'name': 'SK하이닉스', 'qty': 10, 'order_price': 150000, 'expire_dt': '20991231'}
    ]
    # 현재가가 목표가보다 높으므로 매도 조건 충족
    mock_get_price.return_value = 155000
    
    with patch('modules.reserved_order_monitor.datetime') as mock_dt:
        mock_dt.now.return_value.strftime.side_effect = lambda x: '1000' if x == '%H%M' else '20991231'
        monitor._check_orders()
        
    mock_execute.assert_called_once()
    assert "지정가 도달" in mock_execute.call_args[0][1]

@patch('modules.reserved_order_monitor.db_manager.db.get_pending_reserved_orders')
@patch('modules.reserved_order_monitor.ReservedOrderMonitor._execute_order')
def test_check_orders_time_trigger(mock_execute, mock_get_orders, monitor):
    """특정 시간(TIME) 도달 트리거 테스트"""
    mock_get_orders.return_value = [
        {'id': 3, 'code': '005930', 'condition_type': 'TIME', 'target_time': '1520', 
         'order_type': 'buy', 'market': 'KR', 'name': '삼성전자', 'qty': 10, 'order_price': 0, 'expire_dt': '20991231', 'target_price': 0.0}
    ]
    
    with patch('modules.reserved_order_monitor.datetime') as mock_dt:
        mock_dt.now.return_value.strftime.side_effect = lambda x: '1521' if x == '%H%M' else '20991231'
        monitor._check_orders()
        
    mock_execute.assert_called_once()
    assert "지정 시간" in mock_execute.call_args[0][1]

@patch('modules.reserved_order_monitor.db_manager.db.get_pending_reserved_orders')
@patch('modules.reserved_order_monitor.api.get_current_price')
@patch('modules.reserved_order_monitor.db_manager.db.update_reserved_order_lowest')
@patch('modules.reserved_order_monitor.ReservedOrderMonitor._execute_order')
def test_check_orders_trailing_buy(mock_execute, mock_update_low, mock_get_price, mock_get_orders, monitor):
    """트레일링 매수 조건 트리거 및 최저가 갱신 테스트"""
    mock_get_orders.return_value = [
        {'id': 4, 'code': 'AAPL', 'condition_type': 'TRAILING_BUY', 'target_price': 3.0, 'lowest_price': 100.0,
         'order_type': 'buy', 'market': 'US', 'name': 'Apple', 'qty': 5, 'order_price': 0, 'expire_dt': '20991231'}
    ]
    
    with patch('modules.reserved_order_monitor.datetime') as mock_dt, \
         patch('modules.reserved_order_monitor.api.us_session_phase', return_value='regular'):
        # 해외 감시 여부는 미국 세션 판정이 정한다(벽시계와 무관하게 '정규장'으로 고정)
        mock_dt.now.return_value.strftime.side_effect = lambda x: '2200' if x == '%H%M' else '20991231'
        
        # 1. 가격 하락 -> 최저가 갱신 트리거 안됨
        mock_get_price.return_value = 95.0
        monitor._check_orders()
        mock_update_low.assert_called_with(4, 95.0)
        mock_execute.assert_not_called()

        # 2. 가격 상승 (95.0 대비 3% 이상 반등) -> 98.0
        mock_get_orders.return_value[0]['lowest_price'] = 95.0
        mock_get_price.return_value = 98.0
        monitor._check_orders()
        mock_execute.assert_called_once()
        assert "반등 매수" in mock_execute.call_args[0][1]

@patch('modules.reserved_order_monitor.api.place_order')
@patch('modules.reserved_order_monitor.db_manager.db.update_reserved_order_status')
@patch('modules.reserved_order_monitor.api.send_telegram_message')
def test_execute_order_success(mock_tg, mock_update, mock_place, monitor):
    """_execute_order 성공 로직 검증"""
    order = {
        'id': 5, 'cano': '12345678', 'acnt': '01', 'code': '005930', 'market': 'KR', 'order_type': 'buy', 'name': '삼성전자', 'qty': 10, 'order_price': 80000
    }
    mock_place.return_value = {'rt_cd': '0', 'output': {'ODNO': '123456'}}
    
    monitor._execute_order(order, "테스트 사유")
    
    mock_place.assert_called_once_with('domestic', 'buy', '005930', 10, '80000', '00')
    mock_update.assert_any_call(5, 'TRIGGERED', '123456')
    mock_tg.assert_called_once()

# ---------------------------------------------------------------------------
# 원장에 적히는 것이 '실제로 발주한 것'인가
#
# [왜] 예약 매도는 발주 직전에 매도가능수량과 대사해 수량을 줄인다(_reconcile_sell_qty).
# 그런데 거래내역(trades)에는 등록 시점의 order['qty']와 order_price(시장가면 0)를
# 적고 있었다 — 텔레그램 알림은 대사된 수량을 쓰므로 원장과 알림이 서로 달랐다.
# 원장은 사후에 손익·체결을 대조하는 유일한 근거라 '주문한 적 없는 수량'이 남으면 안 된다.
# ---------------------------------------------------------------------------

def _execute(monitor, order, sellable=None, price=0.0, excd='NAS'):
    """_execute_order 를 한 번 태우고 (insert_trade Mock, place_order Mock)을 돌려준다."""
    with patch('modules.reserved_order_monitor.db_manager.db.update_reserved_order_status'), \
         patch('modules.reserved_order_monitor.api.find_best_exchange_code', return_value=excd), \
         patch('modules.reserved_order_monitor.db_manager.db.cancel_other_reserved_orders',
               return_value=[]), \
         patch('modules.reserved_order_monitor.db_manager.db.insert_trade') as insert, \
         patch('modules.reserved_order_monitor.analysis.get_snapshot', return_value=None), \
         patch('modules.reserved_order_monitor.api.send_telegram_message'), \
         patch('modules.reserved_order_monitor.api.fetch_sellable_quantity',
               return_value=sellable), \
         patch('modules.reserved_order_monitor.api.get_current_price', return_value=price), \
         patch('modules.auto_trade.AutoTrader'), \
         patch('modules.auto_trade.ConclusionMonitor'), \
         patch('modules.reserved_order_monitor.api.place_order',
               return_value={'rt_cd': '0', 'output': {'ODNO': '123456'}}) as place:
        monitor._execute_order(order, "테스트 사유")
    return insert, place


def test_ledger_records_the_reconciled_sell_quantity(monitor):
    """외부 매매로 보유가 줄면 원장도 줄어든 수량을 적어야 한다."""
    order = {'id': 7, 'cano': '12345678', 'acnt': '01', 'code': '005930', 'market': 'KR',
             'order_type': 'sell', 'name': '삼성전자', 'qty': 10, 'order_price': 80000,
             'condition_type': 'PRICE_BELOW'}
    insert, place = _execute(monitor, order, sellable=4)
    assert place.call_args[0][3] == 4, "대조 조건이 깨졌다 — 발주 수량이 축소되지 않았다"
    assert insert.call_args[0][3] == 4, "원장에 주문한 적 없는 수량(등록 수량)이 남았다"


def test_ledger_records_the_price_actually_ordered_for_a_market_order(monitor):
    """시장가(등록가 0)로 현재가를 계산해 발주했으면 그 단가가 원장에 남아야 한다."""
    order = {'id': 8, 'cano': '12345678', 'acnt': '01', 'code': 'AAPL', 'market': 'US',
             'order_type': 'buy', 'name': 'AAPL', 'qty': 3, 'order_price': 0,
             'condition_type': 'PRICE_ABOVE'}
    insert, place = _execute(monitor, order, price=200.0)
    sent = float(place.call_args[0][4])
    assert sent > 0, "대조 조건이 깨졌다 — 시장가 단가가 계산되지 않았다"
    assert float(insert.call_args[0][4]) == pytest.approx(sent), "원장 단가가 0으로 남았다"


# ─────────────────────────────────────────────
# [2026-12-07] 해외 예약은 미국 장이 열린 구간에만 감시한다 — KST 08~16시 고정 생략 폐지
# ─────────────────────────────────────────────

_US_LIMIT_SELL = {'id': 21, 'code': 'NVDA', 'condition_type': 'LIMIT', 'target_price': 140.0,
                  'order_type': 'sell', 'market': 'US', 'name': 'NVIDIA', 'qty': 1, 'order_price': 0,
                  'expire_dt': '20991231'}


def _run_us(monitor, phase, kst_hhmm, toss=False):
    """해외 지정가 매도 예약 하나를 kst_hhmm 시각·phase 세션에서 한 주기 돌린다 → (발동 mock, 시세 mock)."""
    phase_kw = ({'side_effect': phase} if isinstance(phase, Exception) else {'return_value': phase})
    with patch('modules.reserved_order_monitor.db_manager.db.get_pending_reserved_orders',
               return_value=[dict(_US_LIMIT_SELL)]), \
         patch('modules.reserved_order_monitor.api.get_current_price', return_value=150.0) as price, \
         patch('modules.reserved_order_monitor.ReservedOrderMonitor._execute_order') as execute, \
         patch('modules.reserved_order_monitor.api.us_session_phase', **phase_kw), \
         patch('api.now_us_eastern', return_value=datetime(2026, 12, 8, 12, 0)), \
         patch.object(config.session, 'is_toss', toss), \
         patch('modules.reserved_order_monitor.datetime') as mock_dt:
        mock_dt.now.return_value.strftime.side_effect = lambda x: kst_hhmm if x == '%H%M' else '20991231'
        monitor._check_orders()
    return execute, price


@pytest.mark.parametrize("kst,phase", [("0700", "after"), ("0859", "after"), ("0930", "day")])
def test_한투가_주문을_받지_않는_KST_07_10시에는_발동하지_않는다(monitor, kst, phase):
    """[2026-12-07] 한투 FAQ — 애프터 07:00 종료, 주간거래 10:00 시작(여름 09~10시는 세션상 'day')."""
    execute, price = _run_us(monitor, phase, kst)
    execute.assert_not_called()
    price.assert_not_called()


def test_토스는_KST_07_10시에도_발동한다(monitor):
    execute, _ = _run_us(monitor, "after", "0800", toss=True)
    execute.assert_called_once()


@pytest.mark.parametrize("kst,phase", [("1200", "day"), ("1030", "day"), ("1500", "day"),
                                       ("1900", "pre"), ("0100", "regular"), ("0630", "after")])
def test_해외_예약은_미국_장이_열린_모든_구간에서_발동한다(monitor, kst, phase):
    """종전 KST 08~16시 생략 창(데이마켓·거래소 야간 세션)에서도 발동해야 한다."""
    execute, _ = _run_us(monitor, phase, kst)
    execute.assert_called_once()
    assert "지정가 도달" in execute.call_args[0][1]


def test_미국_장이_닫혀_있으면_시세도_묻지_않고_발동하지_않는다(monitor):
    """주말·휴장 — 종전에는 KST 08~16시 밖이면 감시해 발동했고, 거부되어 FAILED 로 굳었다."""
    execute, price = _run_us(monitor, "closed", "2200")
    execute.assert_not_called()
    price.assert_not_called()


def test_세션_판정이_실패하면_발동하지_않는다(monitor):
    execute, price = _run_us(monitor, RuntimeError("calendar"), "2200")
    execute.assert_not_called()
    price.assert_not_called()


def test_국내_예약은_미국_세션을_보지_않는다(monitor):
    """국내 경로는 종전 게이트(domestic_trading_session_open) 그대로다."""
    kr = {'id': 22, 'code': '000660', 'condition_type': 'LIMIT', 'target_price': 150000,
          'order_type': 'sell', 'market': 'KR', 'name': 'SK하이닉스', 'qty': 1, 'order_price': 0,
          'expire_dt': '20991231'}
    with patch('modules.reserved_order_monitor.db_manager.db.get_pending_reserved_orders', return_value=[kr]), \
         patch('modules.reserved_order_monitor.api.get_current_price', return_value=155000), \
         patch('modules.reserved_order_monitor.ReservedOrderMonitor._execute_order') as execute, \
         patch('modules.reserved_order_monitor.api.us_session_phase',
               side_effect=AssertionError("국내 예약이 미국 세션을 물었다")), \
         patch('modules.reserved_order_monitor.datetime') as mock_dt:
        mock_dt.now.return_value.strftime.side_effect = lambda x: '1000' if x == '%H%M' else '20991231'
        monitor._check_orders()
    execute.assert_called_once()


# ─────────────────────────────────────────────
# [2026-12-07] 해외 예약 발주에 거래소 코드를 싣는다 — 종전에는 OVRS_EXCG_CD 가 null 로 나갔다
# ─────────────────────────────────────────────

_US_BUY = {'id': 31, 'cano': '12345678', 'acnt': '01', 'code': 'KO', 'market': 'US',
           'order_type': 'buy', 'name': 'Coca-Cola', 'qty': 2, 'order_price': 60.5,
           'condition_type': 'PRICE_BELOW'}


def test_overseas_reserved_order_sends_the_exchange_code(monitor):
    """해외 예약은 탐색한 거래소 코드를 place_order 에 넘긴다(한투 주문 본문의 OVRS_EXCG_CD)."""
    _, place = _execute(monitor, dict(_US_BUY), excd='NYS')
    place.assert_called_once()
    assert place.call_args.kwargs.get('exchange_code') == 'NYS'


def test_overseas_reserved_order_without_exchange_is_not_sent_and_stays_pending(monitor):
    """거래소를 못 찾으면 발주하지 않고 PENDING 으로 되돌린다(아무것도 안 나갔으므로 재시도해도 안전)."""
    with patch('modules.reserved_order_monitor.db_manager.db.update_reserved_order_status') as status, \
         patch('modules.reserved_order_monitor.api.find_best_exchange_code', return_value=None), \
         patch('modules.reserved_order_monitor.api.send_telegram_message'), \
         patch('modules.reserved_order_monitor.api.place_order') as place:
        monitor._execute_order(dict(_US_BUY), "테스트 사유")
    place.assert_not_called()
    assert status.call_args_list[-1].args == (31, 'PENDING'), status.call_args_list


def test_domestic_reserved_order_does_not_look_up_an_exchange(monitor):
    """국내 예약은 거래소 탐색을 타지 않고 호출 모양도 그대로다."""
    order = {'id': 32, 'cano': '12345678', 'acnt': '01', 'code': '005930', 'market': 'KR',
             'order_type': 'buy', 'name': '삼성전자', 'qty': 1, 'order_price': 80000,
             'condition_type': 'PRICE_BELOW'}
    with patch('modules.reserved_order_monitor.api.find_best_exchange_code') as lookup:
        _, place = _execute(monitor, order)
    lookup.assert_not_called()
    assert place.call_args.kwargs == {}


def test_overseas_reserved_order_body_carries_the_trade_exchange(monitor):
    """끝까지 — 한투 주문 본문의 OVRS_EXCG_CD 가 주문용 표기(NYSE)로 채워진다(정규장 창구)."""
    from api import orders as api_orders
    sent = {}

    def fake_call_api(url_path, market, category, action, data=None, method=None, tr_id=None, **kw):
        sent.update(url=url_path, data=dict(data or {}))
        return {'rt_cd': '0', 'output': {'ODNO': '0000123'}}

    with patch('modules.reserved_order_monitor.db_manager.db.update_reserved_order_status'), \
         patch('modules.reserved_order_monitor.db_manager.db.cancel_other_reserved_orders', return_value=[]), \
         patch('modules.reserved_order_monitor.db_manager.db.insert_trade'), \
         patch('modules.reserved_order_monitor.analysis.get_snapshot', return_value=None), \
         patch('modules.reserved_order_monitor.api.send_telegram_message'), \
         patch('modules.reserved_order_monitor.api.find_best_exchange_code', return_value='NYS'), \
         patch('modules.auto_trade.AutoTrader'), \
         patch('modules.auto_trade.ConclusionMonitor'), \
         patch.object(api_orders, '_us_day_session', return_value=False), \
         patch('api._paper_active', return_value=False), \
         patch('api.config.session.is_toss', False), \
         patch('api._prepare_account_params', return_value=('12345678', '01')), \
         patch('api.call_api', side_effect=fake_call_api):
        monitor._execute_order(dict(_US_BUY), "테스트 사유")
    assert sent['data']['OVRS_EXCG_CD'] == 'NYSE', sent
    assert sent['url'].endswith('/trading/order')


# [2026-12-07] 시장가 예약(등록가 0)이 현재가를 못 받으면 0원·0달러 지정가로 나가지 않는다
@pytest.mark.parametrize("market,code,nxt", [("US", "NVDA", False), ("KR", "005930", True)])
def test_market_reserved_order_without_a_price_is_not_sent_and_stays_pending(monitor, market, code, nxt):
    order = {'id': 41, 'cano': '12345678', 'acnt': '01', 'code': code, 'market': market,
             'order_type': 'buy', 'name': code, 'qty': 1, 'order_price': 0,
             'condition_type': 'PRICE_BELOW'}
    with patch('modules.reserved_order_monitor.db_manager.db.update_reserved_order_status') as status, \
         patch('modules.reserved_order_monitor.api.find_best_exchange_code', return_value='NAS'), \
         patch('modules.reserved_order_monitor.api.nxt_order_window', return_value=nxt), \
         patch('modules.reserved_order_monitor.api.get_current_price', return_value=0), \
         patch('modules.reserved_order_monitor.api.send_telegram_message'), \
         patch('modules.reserved_order_monitor.api.place_order') as place:
        monitor._execute_order(order, "테스트 사유")
    place.assert_not_called()
    assert status.call_args_list[-1].args == (41, 'PENDING'), status.call_args_list


# [2026-12-07] 해외 예약 만료는 미국 세션 귀속일 기준 — 한국 자정에 '당일' 예약이 끊기지 않는다
def _run_expiry(monitor, market, expire_dt, kst_today, us_day):
    order = dict(_US_LIMIT_SELL, id=51, market=market, expire_dt=expire_dt,
                 code='NVDA' if market == 'US' else '005930')
    with patch('modules.reserved_order_monitor.db_manager.db.get_pending_reserved_orders',
               return_value=[order]), \
         patch('modules.reserved_order_monitor.db_manager.db.update_reserved_order_status') as status, \
         patch('modules.reserved_order_monitor.db_manager.db.insert_trade'), \
         patch('modules.reserved_order_monitor.api.send_telegram_message'), \
         patch('modules.reserved_order_monitor.api.get_current_price', return_value=0.0), \
         patch('modules.reserved_order_monitor.api.us_session_phase', return_value='closed'), \
         patch('modules.reserved_order_monitor.api.domestic_trading_session_open', return_value=False), \
         patch('modules.reserved_order_monitor.api.market_today', **(
             {'side_effect': us_day} if isinstance(us_day, Exception) else {'return_value': us_day})) as mt, \
         patch('modules.reserved_order_monitor.datetime') as mock_dt:
        mock_dt.now.return_value.strftime.side_effect = (
            lambda f: '0010' if f == '%H%M' else kst_today + ('0010' if f == '%Y%m%d%H%M' else ''))
        monitor._check_orders()
    expired = any(c.args[1:2] == ('EXPIRED',) for c in status.call_args_list)
    return expired, mt


def test_해외_당일_예약은_한국_자정을_넘겨도_미국_세션이_끝날_때까지_산다(monitor):
    """KST 12-08 00:10 = ET 12-07 10:10(정규장) — '당일(12-07)' 예약이 개장 40분 만에 만료되면 안 된다."""
    expired, _ = _run_expiry(monitor, 'US', '20261207', kst_today='20261208', us_day='20261207')
    assert not expired


def test_해외_예약은_미국_세션_귀속일이_넘어가면_만료된다(monitor):
    expired, _ = _run_expiry(monitor, 'US', '20261207', kst_today='20261208', us_day='20261208')
    assert expired


def test_귀속일_판정이_실패하면_한국_날짜로_만료를_본다(monitor):
    expired, _ = _run_expiry(monitor, 'US', '20261207', kst_today='20261208', us_day=RuntimeError('cal'))
    assert expired


def test_국내_예약_만료는_한국_날짜_그대로이고_귀속일을_묻지_않는다(monitor):
    expired, mt = _run_expiry(monitor, 'KR', '20261207', kst_today='20261208', us_day='20261207')
    assert expired
    assert not [c for c in mt.call_args_list if c.args[:1] == (True,)], mt.call_args_list


def test_무기한_해외_예약은_귀속일을_묻지_않는다(monitor):
    expired, mt = _run_expiry(monitor, 'US', '20991231', kst_today='20261208', us_day='20261207')
    assert not expired
    mt.assert_not_called()
