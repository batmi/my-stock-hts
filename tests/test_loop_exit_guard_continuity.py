"""주 루프가 '매수만 막을 일'로 손절까지 멈추거나, '모름'을 '없음'으로 넘기지 않는가.

[배경 · 2026-12-26 점검] 두 자리 모두 가드는 있었는데 주 루프가 그 가드를 비켜 갔다.
  ① 체결 감시 이상 — 신규 주문만 막으려던 장치가 주기 첫머리에서 예외를 던져, 매도 검사(손절·트레일링)까지
     한 번도 돌지 않았다(30주기 재현: 매도 검사 0회). 감시 스레드가 죽었거나, 시세는 정상인데 체결 조회만
     계속 실패하면 그 상태가 이어진다. 그때 나간 알림은 '매도·손절 감시 유지'였다.
  ② 개별 룰 조회 실패 — _check_sell_conditions·_check_buy_conditions 안의 strict 조회는 rules_map 이 None 일
     때만 도는데, 주 루프가 strict 없이 읽은 빈 목록을 넘겨 한 번도 돌지 않았다.
     (test_named_swallow_risks 는 두 함수의 소스만 봐서 이 상태를 통과시켰다 — 여기서는 주 루프를 실제로 돌린다.)
"""
import sqlite3
import sys
import threading
import time
from unittest.mock import patch

import pytest

import api
import config
from modules import auto_trade, db_manager

CODE, NAME = '005930', '삼성전자'
HOLDINGS = [{'pdno': CODE, 'prdt_name': NAME, 'hldg_qty': '10', 'ord_psbl_qty': '10',
             'pchs_avg_pric': '50000', 'prpr': '40000'}]
SUMMARY = [{'dnca_tot_amt': '9000000', 'prvs_rcdl_excc_amt': '9000000'}]


class _Stop(BaseException):
    """정해 둔 주기를 돌면 루프를 빠져나온다 — 루프의 except Exception 에 잡히지 않아야 한다."""


@pytest.fixture
def loop(monkeypatch):
    """주 루프를 실제로 돌린다. 매도·매수 검사는 불렸는지와 넘겨받은 값만 적는다."""
    trader, monitor = auto_trade.AutoTrader(), auto_trade.ConclusionMonitor()
    trader.is_running, trader.thread = True, threading.current_thread()
    trader.consecutive_errors = 0
    trader.initial_holdings = None
    monitor.consecutive_errors, monitor.loop_died_at = 0, None
    seen = {'sell': [], 'buy': [], 'logs': [], 'alerts': []}

    monkeypatch.setattr(config, 'SYSTEM_TRADING_INTERVAL', 0)
    monkeypatch.setattr(config, 'SYSTEM_MAX_CONSECUTIVE_ERRORS', 5)
    monkeypatch.setattr(time, 'sleep', lambda s: None)
    for name in ('_update_market_indices_status', '_update_risk_scale', '_update_vol_regime',
                 '_monitor_account_status', '_check_db_write_failures'):
        monkeypatch.setattr(trader, name, lambda *a, **k: None)
    monkeypatch.setattr(trader, 'log', lambda msg, *a, **k: seen['logs'].append(str(msg)))
    monkeypatch.setattr(trader, '_check_sell_conditions', lambda *a, **k: seen['sell'].append(k))
    monkeypatch.setattr(trader, '_check_buy_conditions', lambda *a, **k: seen['buy'].append(k))
    monkeypatch.setattr(trader.order_manager, 'manage_unfilled_orders', lambda *a, **k: None)
    monkeypatch.setattr(monitor, 'check_now', lambda *a, **k: None)
    monkeypatch.setattr(api, 'check_server_health', lambda: True)       # 시세 서버는 멀쩡하다
    monkeypatch.setattr(api, 'get_domestic_balance', lambda *a, **k: (HOLDINGS, SUMMARY))
    monkeypatch.setattr(auto_trade, 'alert_delivered',
                        lambda msg, urgent=False: seen['alerts'].append(msg) or True)

    def run(cycles):
        left = [cycles]

        def _open():
            if left[0] == 0:
                raise _Stop
            left[0] -= 1
            return True
        monkeypatch.setattr(trader, 'is_market_open', _open)
        with pytest.raises(_Stop):
            trader._run_loop()
        return seen
    run.trader, run.monitor = trader, monitor
    yield run
    monitor.consecutive_errors, monitor.loop_died_at = 0, None
    trader.conclusion_unhealthy = False


# ─────────────────────────── ① 체결 감시 이상 ───────────────────────────

def test_체결_감시가_정상이면_매도와_매수를_모두_점검한다(loop):
    seen = loop(3)
    assert (len(seen['sell']), len(seen['buy'])) == (3, 3)
    assert not seen['alerts']


@pytest.mark.parametrize("break_monitor", [
    lambda m: setattr(m, 'loop_died_at', time.time()),      # 감시 스레드가 죽었다
    lambda m: setattr(m, 'consecutive_errors', 99),         # 체결 조회만 계속 실패한다
], ids=["스레드_사망", "체결_조회_연속_실패"])
def test_체결_감시가_이상해도_손절_점검은_매_주기_돈다(loop, break_monitor):
    break_monitor(loop.monitor)
    seen = loop(12)
    assert len(seen['sell']) == 12, "매수만 막아야 하는데 손절·트레일링 감시까지 멈췄다"
    assert not seen['buy'], "체결을 확인하지 못하는데 신규 매수를 점검했다"
    assert loop.trader.consecutive_errors == 0, "주기는 정상이다 — 서버 장애 대기로 넘어가면 손절이 멈춘다"


def test_체결_감시_이상_알림은_실제_상태를_한_번만_말한다(loop):
    loop.monitor.loop_died_at = time.time()
    seen = loop(12)
    assert len(seen['alerts']) == 1, "매 주기 같은 알림이 나간다"
    msg = seen['alerts'][0]
    assert "매수" in msg and "보류" in msg and "손절" in msg and "계속" in msg
    assert "신규 매수는 계속" not in msg
    assert "재시작" in msg, "죽은 감시 스레드는 스스로 돌아오지 않는다 — 할 일을 알려야 한다"


def test_못_닿은_알림은_다음_주기에_다시_보낸다(loop, monkeypatch):
    tried = []
    monkeypatch.setattr(auto_trade, 'alert_delivered', lambda msg, urgent=False: tried.append(msg) and False)
    loop.monitor.consecutive_errors = 99
    loop(3)
    assert len(tried) == 3


def test_체결_감시가_돌아오면_매수_점검도_다시_돈다(loop):
    loop.monitor.consecutive_errors = 99
    loop(2)
    loop.monitor.consecutive_errors = 0
    seen = loop(2)
    assert len(seen['sell']) == 4 and len(seen['buy']) == 2
    assert loop.trader.conclusion_unhealthy is False


# ─────────────────────────── ② 개별 룰 조회 실패 ───────────────────────────

@pytest.fixture
def broken_rules(monkeypatch):
    """개별 룰 조회의 DB 접근만 실패시킨다 — 함수 자체를 바꿔 끼우면 strict 여부를 검증할 수 없다."""
    cls = type(db_manager.db)       # 인스턴스에 걸면 되돌린 뒤에도 인스턴스 속성이 남아 다음 테스트를 가린다
    orig = cls._get_conn

    def _conn(self, *a, **k):
        if sys._getframe(1).f_code.co_name == 'get_all_stock_strategies':
            raise sqlite3.OperationalError('disk I/O error')
        return orig(self, *a, **k)
    monkeypatch.setattr(cls, '_get_conn', _conn)


def test_룰을_못_읽으면_빈_룰이_아니라_모름을_넘긴다(loop, broken_rules):
    seen = loop(1)
    assert len(seen['sell']) == 1, "룰을 못 읽어도 매도 점검은 돌아야 한다"
    assert seen['sell'][0]['rules_map'] is None, "빈 룰로 넘기면 '룰 없음'으로 읽힌다"
    assert seen['buy'][0]['rules_map'] is None


def test_룰을_읽었으면_읽은_룰을_넘긴다(loop, monkeypatch):
    monkeypatch.setattr(db_manager.db, 'get_all_stock_strategies', lambda strict=False: [{'code': CODE}])
    seen = loop(1)
    assert list(seen['sell'][0]['rules_map']) == [CODE] and list(seen['buy'][0]['rules_map']) == [CODE]


def test_룰을_못_읽은_주기의_매도_점검은_남기고_증액을_막는다(broken_rules, monkeypatch):
    trader = auto_trade.AutoTrader()
    logs = []
    monkeypatch.setattr(trader, 'log', lambda msg, *a, **k: logs.append(str(msg)))
    #  룰을 읽은 바로 다음 단계에서 멈춘다 — 이 테스트는 그 앞까지만 본다.
    monkeypatch.setattr(db_manager.db, 'get_latest_buy_trades', lambda *a, **k: (_ for _ in ()).throw(_Stop))
    with pytest.raises(_Stop):
        trader._check_sell_conditions(HOLDINGS, True, rules_map=None, restricted_stocks={})
    assert any("[개별 룰] 읽지 못했습니다" in x for x in logs)
    assert trader.rules_unknown is True

    with pytest.raises(_Stop):      # 다음 주기에 룰을 읽었다
        trader._check_sell_conditions(HOLDINGS, True, rules_map={}, restricted_stocks={})
    assert trader.rules_unknown is False
