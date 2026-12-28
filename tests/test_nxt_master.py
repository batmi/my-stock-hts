import io
import time
import zipfile
from datetime import datetime

import pytest
from unittest.mock import patch, MagicMock
import api
from modules import auto_trade


@pytest.fixture(autouse=True)
def clean_nxt_state():
    """NXT 전역 상태를 매 테스트마다 초기화한다.

    [필수] 로드 실패 시 재시도 쿨다운(_NXT_MASTER_RETRY_AT)이 남으면, 뒤이은 테스트에서
    load_nxt_master()가 쿨다운에 걸려 **조회 자체를 하지 않는다**. 그러면 '마스터를 못
    받았다'가 아니라 '아예 시도하지 않았다'인데 증상이 같아 보인다. 실제로 파일 순서가
    바뀌자 test_load_nxt_master_success가 이 이유로 깨졌다.
    """
    api._NXT_MASTER_LOADED = False
    api._NXT_MASTER_DAY = None
    api._NXT_MASTER_RETRY_AT = 0.0
    api._NXT_TRADEABLE_CACHE.clear()
    api._NXT_REJECTED_CACHE.clear()
    yield
    api._NXT_MASTER_LOADED = False
    api._NXT_MASTER_DAY = None
    api._NXT_TRADEABLE_CACHE.clear()
    api._NXT_MASTER_RETRY_AT = 0.0
    api._NXT_REJECTED_CACHE.clear()


def _master(*codes):
    """한투 공개 마스터(nxt_*_code.mst.zip)와 같은 모양의 응답 — 앞 9바이트가 코드, 이름은 21바이트부터."""
    body = b"".join(c.ljust(9).encode() + b"KR7000000000" + "종목".encode("cp949").ljust(40) + b"ST" + b"0" * 225 + b"\n"
                    for c in codes)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("nxt_code.mst", body)
    return MagicMock(status_code=200, content=buf.getvalue())


def _serve(kospi, kosdaq):
    """주소를 보고 시장별 응답을 준다. 값이 예외면 던진다."""
    def get(url, **_):
        r = kospi if "kospi" in url else kosdaq
        if isinstance(r, Exception):
            raise r
        return r
    return get


# --- NXT Master Tests ---
@patch('api.requests.get')
def test_load_nxt_master_success(mock_get):
    """NXT 마스터 파일 정상 로드 및 파싱 테스트"""

    mock_get.side_effect = _serve(_master("005930", "000660"), _master("247540", "0008Z0"))

    api.load_nxt_master()

    assert api._NXT_MASTER_LOADED is True
    #  0008Z0 처럼 영문이 섞인 신규 코드도 종목이다
    assert api._NXT_TRADEABLE_CACHE == {"005930", "000660", "247540", "0008Z0"}
    assert api.is_nxt_tradeable("053800") is False


@pytest.mark.parametrize("broken", [Exception("timeout"), MagicMock(status_code=404, content=b""),
                                    MagicMock(status_code=200, content=b"<html>"), _master()])
@patch('api.requests.get')
def test_한_시장만_받으면_성공이_아니다(mock_get, broken):
    """코스피만 받고 성공으로 치면 코스닥 전체가 'NXT 불가'로 굳는다."""
    mock_get.side_effect = _serve(_master("005930"), broken)

    api.load_nxt_master()

    assert api._NXT_MASTER_LOADED is False
    assert api.is_nxt_tradeable("247540") is True, "못 받은 시장의 종목을 불가로 판정했다"


@patch('api.requests.get')
def test_목록은_아침마다_새로_받고_실패하면_직전_목록을_쓴다(mock_get):
    """파이는 며칠씩 켜져 있다. 파일은 거래일 07:35 에 새로 만들어진다."""
    def at(*hm):
        clock.now.return_value = datetime(*hm)

    with patch('api.instruments.datetime') as clock:
        at(2026, 12, 28, 9, 0)
        mock_get.side_effect = _serve(_master("005930"), _master("247540"))
        assert api.is_nxt_tradeable("005930") is True
        assert mock_get.call_count == 2

        at(2026, 12, 29, 7, 30)                     # 아직 새 파일이 없다
        assert api.is_nxt_tradeable("005930") is True
        assert mock_get.call_count == 2

        at(2026, 12, 29, 7, 59)
        mock_get.side_effect = Exception("boom")
        assert api.is_nxt_tradeable("053800") is False, "갱신에 실패했다고 직전 목록까지 버렸다"

        api._NXT_MASTER_RETRY_AT = 0.0
        mock_get.side_effect = _serve(_master("053800"), _master("247540"))
        assert api.is_nxt_tradeable("053800") is True
        assert api.is_nxt_tradeable("005930") is False, "빠진 종목이 목록에 남았다"


@patch('api.requests.get')
def test_load_nxt_master_fail(mock_get):
    """NXT 마스터 파일 로드 실패 시 Fallback 동작 테스트

    [변경] 종전에는 실패해도 로드 완료로 못 박아 프로세스 수명 내내 재시도하지 않았다.
     그 상태에서는 NXT 미지원 종목의 주문(매도 포함)이 계속 거부될 수 있으므로,
     실패는 '완료'가 아니라 '쿨다운 후 재시도'로 바뀌었다.
    """
    api._NXT_MASTER_LOADED = False
    api._NXT_MASTER_RETRY_AT = 0.0
    api._NXT_TRADEABLE_CACHE.clear()

    # API 통신 에러 발생 시뮬레이션
    mock_get.side_effect = Exception("API Connection Error")

    api.load_nxt_master()

    # 실패는 완료가 아니다 — 다음 기회에 다시 받아야 한다
    assert api._NXT_MASTER_LOADED is False
    # 캐시는 비어있어야 함
    assert len(api._NXT_TRADEABLE_CACHE) == 0
    # 다만 매 주문마다 5초씩 붙잡히면 안 되므로 쿨다운이 걸려야 한다
    assert api._NXT_MASTER_RETRY_AT > time.time()

def test_is_nxt_tradeable():
    """NXT 거래 대상 종목 확인 로직 테스트"""
    api._NXT_MASTER_LOADED = True
    api._NXT_TRADEABLE_CACHE = {"005930"}
    api._NXT_REJECTED_CACHE.clear()

    # 1. 마스터 파일 캐시에 종목이 존재할 때
    assert api.is_nxt_tradeable("005930") is True
    # 2. 마스터 파일 캐시에 종목이 없을 때
    assert api.is_nxt_tradeable("000660") is False

    # 3. 마스터 파일 로드 실패로 캐시가 완전히 비어있는 경우 Fallback (모두 통과)
    api._NXT_TRADEABLE_CACHE.clear()
    assert api.is_nxt_tradeable("000660") is True


@patch('api.requests.get')
def test_load_nxt_master_retries_after_the_cooldown(mock_get):
    """[핵심] 쿨다운이 지나면 다시 받아야 한다 — 영구 포기면 종전과 같아진다.

    라즈베리파이는 패키지 적용으로 수시로 재시작되고, 기동 시 5초 타임아웃 한 번에
    실패하면 그 세션 내내 거래소 코드가 낙관 배정으로 고정됐다.
    """
    api._NXT_MASTER_LOADED = False
    api._NXT_MASTER_RETRY_AT = 0.0
    api._NXT_TRADEABLE_CACHE.clear()
    mock_get.side_effect = Exception("boom")

    api.load_nxt_master()
    assert mock_get.call_count == 1
    api.load_nxt_master()          # 쿨다운 중이라 API를 다시 때리지 않는다
    assert mock_get.call_count == 1, "쿨다운을 무시하고 매번 5초씩 붙잡는다"

    # 쿨다운이 지나면 재시도하고, 이번엔 성공한다
    api._NXT_MASTER_RETRY_AT = time.time() - 1
    mock_get.side_effect = _serve(_master("005930"), _master("247540"))
    api.load_nxt_master()
    assert api._NXT_MASTER_LOADED is True, "쿨다운 후 재시도가 일어나지 않았다"
    assert "005930" in api._NXT_TRADEABLE_CACHE


@patch('api.requests.get')
def test_empty_master_response_is_not_success(mock_get):
    """HTTP 200이어도 종목이 하나도 없으면 성공이 아니다(스펙 변경·빈 응답)."""
    api._NXT_MASTER_LOADED = False
    api._NXT_MASTER_RETRY_AT = 0.0
    api._NXT_TRADEABLE_CACHE.clear()
    mock_get.return_value = _master()

    api.load_nxt_master()

    assert api._NXT_MASTER_LOADED is False, "빈 응답을 로드 성공으로 확정했다"


@patch('api.requests.get')
def test_load_failure_is_logged_where_the_operator_can_see_it(mock_get, caplog):
    """[가시화] 종전에는 debug 레벨이라 기본 설정(INFO)에서 파일에 남지 않았다."""
    api._NXT_MASTER_LOADED = False
    api._NXT_MASTER_RETRY_AT = 0.0
    api._NXT_TRADEABLE_CACHE.clear()
    mock_get.side_effect = Exception("API Connection Error")

    with caplog.at_level("WARNING", logger=api.logger.name):
        api.load_nxt_master()

    assert any("NXT 마스터" in r.message for r in caplog.records), \
        "로드 실패가 WARNING 이상으로 남지 않는다 — 운영자가 알 방법이 없다"


# ─────────── 거래소 코드 오배정 복구 (실계좌 전용 경로) ───────────
#
# 이 분기는 실전 KIS 경로 안에 있어 토스 모드에서는
# 한 번도 실행되지 않는다. 실계좌 첫날에 처음 도는 코드라 테스트로만 검증할 수 있다.

REJECT = {'rt_cd': '1', 'msg_cd': 'APBK3026', 'msg1': '종목정보를 확인할 수 없습니다', 'output': {}}
ACCEPT = {'rt_cd': '0', 'msg_cd': '0000', 'msg1': '주문 접수 완료', 'output': {'ODNO': 'X1'}}
NO_CASH = {'rt_cd': '1', 'msg_cd': 'APBK1234', 'msg1': '주문가능금액이 부족합니다', 'output': {}}


@pytest.fixture
def real_account():
    """실계좌 세션(모의 아님) — SOR 분기가 실제로 도는 조건."""
    api._NXT_REJECTED_CACHE.clear()
    with patch.object(api.config.session, 'is_toss', False), \
         patch.object(api, '_paper_active', return_value=False), \
         patch.object(api, '_prepare_account_params', return_value=("12345678", "01")), \
         patch.object(api, 'krx_after_window', return_value=False), \
         patch.object(api, 'is_nxt_tradeable', return_value=True):
        yield
    api._NXT_REJECTED_CACHE.clear()


SOR_UNAVAILABLE = {'rt_cd': '7', 'msg_cd': 'APBK3009',
                   'msg1': 'SOR 시장에서 거래가 불가능한 종목입니다. [경쟁매매 거래 불가 종목]', 'output': {}}


def test_after_market_orders_go_straight_to_krx(real_account):
    """[2026-09-14 실측] 16:00~20:00 은 NXT 가 닫혀 SOR 이 APBK3009 로 거부된다 — 처음부터 KRX 로.
    폴백에 맡기면 거부 학습 캐시가 그 종목을 'NXT 불가'로 굳혀 다음 날 프리마켓 주문까지 KRX 로 나간다."""
    with patch.object(api, 'krx_after_window', return_value=True), \
         patch.object(api, 'call_api', side_effect=[ACCEPT]) as call:
        res = _order("sell")
    assert call.call_count == 1
    assert call.call_args_list[0].kwargs['data']['EXCG_ID_DVSN_CD'] == "KRX"
    assert res['rt_cd'] == '0'
    assert "069500" not in api._NXT_REJECTED_CACHE, "KRX 직행은 NXT 에 대해 아무것도 배운 게 없다"


def test_apbk3009_is_an_exchange_routing_reject_too(real_account):
    """SOR 이 성립하지 않는 시간·종목의 거부(APBK3009)도 KRX 재시도 대상이다 — 그냥 실패로 끝내면 청산이 막힌다."""
    with patch.object(api, 'call_api', side_effect=[SOR_UNAVAILABLE, ACCEPT]) as call:
        res = _order("sell")
    assert call.call_count == 2
    assert call.call_args_list[1].kwargs['data']['EXCG_ID_DVSN_CD'] == "KRX"
    assert res['rt_cd'] == '0'


def _order(action="sell"):
    return api.place_order("domestic", action, "069500", 10, 30000, "00")


def test_sell_rejected_by_sor_is_retried_on_krx(real_account):
    """[핵심] 매도가 거래소 코드 때문에 거부되면 KRX로 재시도해야 한다.

    매수 거부는 기회 손실로 끝나지만 매도 거부는 보유 포지션의 청산이 막힌 것이다.
    """
    with patch.object(api, 'call_api', side_effect=[REJECT, ACCEPT]) as call:
        res = _order("sell")

    assert call.call_count == 2, "거부로 끝났다 — 청산이 막힌다"
    assert res['rt_cd'] == '0'
    assert call.call_args_list[0].kwargs['data']['EXCG_ID_DVSN_CD'] == "SOR"
    assert call.call_args_list[1].kwargs['data']['EXCG_ID_DVSN_CD'] == "KRX"


def test_the_rejected_code_is_remembered(real_account):
    """다음 주문(특히 손절)이 왕복 없이 곧바로 KRX로 나가야 한다."""
    with patch.object(api, 'call_api', side_effect=[REJECT, ACCEPT]):
        _order("sell")

    assert "069500" in api._NXT_REJECTED_CACHE, "거부 이력을 기록하지 않아 매번 왕복한다"


def test_a_rejection_history_outranks_the_master():
    """[배선] 기록만 하고 판정이 안 보면 소용이 없다 — 증권사 응답이 마스터를 이긴다.

    (real_account 픽스처는 is_nxt_tradeable을 mock 하므로 여기서는 쓰지 않는다.)
    """
    api._NXT_REJECTED_CACHE.clear()
    with patch.object(api, '_NXT_MASTER_LOADED', True), \
         patch.object(api, '_NXT_TRADEABLE_CACHE', {"069500"}):
        assert api.is_nxt_tradeable("069500") is True     # 전제: 마스터는 가능하다고 본다
        api._NXT_REJECTED_CACHE.add("069500")
        assert api.is_nxt_tradeable("069500") is False, "실제 거부 이력을 무시한다"
    api._NXT_REJECTED_CACHE.clear()


def test_other_failures_are_never_retried(real_account):
    """[안전] 다른 실패는 재시도하지 않는다 — 접수됐을 수 있어 이중 주문이 된다."""
    with patch.object(api, 'call_api', side_effect=[NO_CASH, ACCEPT]) as call:
        res = _order("buy")

    assert call.call_count == 1, "무관한 실패에 재시도했다 — 이중 주문 위험"
    assert res['msg_cd'] == 'APBK1234'


def test_success_does_not_trigger_a_second_order(real_account):
    """대조군 — 정상 접수는 한 번만 나가야 한다."""
    with patch.object(api, 'call_api', side_effect=[ACCEPT]) as call:
        res = _order("buy")
    assert call.call_count == 1
    assert res['output']['ODNO'] == 'X1'


def test_retry_happens_only_once(real_account):
    """KRX 재시도까지 실패하면 거기서 멈춘다 — 무한 재주문 방지."""
    with patch.object(api, 'call_api', side_effect=[REJECT, REJECT]) as call:
        res = _order("sell")
    assert call.call_count == 2
    assert res['rt_cd'] == '1'


def test_krx_routed_orders_skip_the_fallback(real_account):
    """이미 KRX로 나가는 주문은 재시도 대상이 아니다(거래소 문제가 아니므로)."""
    with patch.object(api, 'is_nxt_tradeable', return_value=False), \
         patch.object(api, 'call_api', side_effect=[REJECT, ACCEPT]) as call:
        res = _order("sell")
    assert call.call_count == 1
    assert call.call_args_list[0].kwargs['data']['EXCG_ID_DVSN_CD'] == "KRX"
    assert res['rt_cd'] == '1'


# [Fix] 시각을 직접 고정하지 않고 판정을 고정한다. NXT 주문 구간의 정본은
#  api.nxt_order_window() 하나이며(2026-09-04), trader 는 더 이상 datetime 을 보지 않는다.
#  종전에는 modules.auto_trade.trader.datetime 을 패치했는데, 그 앞에는 아예 잘못된 경로를
#  패치하고 있어 '실행 시각이 실제 NXT 시간대일 때만 통과하는' 시간의존 테스트였다.
@patch('modules.auto_trade.api.nxt_order_window', return_value=True)
@patch('modules.auto_trade.api.is_nxt_tradeable', return_value=False)
def test_nxt_market_skip_logic(mock_nxt_tradeable, mock_window):
    """NXT 장 시간대에 거래 불가 종목(ETF 등) 분석 스킵 테스트"""
    trader = auto_trade.AutoTrader()
    trader.is_running = True
    # 시장 필터(fail-closed)가 NXT 스킵보다 먼저 걸리지 않도록 정상 지수 상태를 세팅한다
    trader.buy_halted = False
    trader.market_index_status = {
        "KOSPI": {"is_healthy": True, "unknown": False, "current": 2500.0},
        "KOSDAQ": {"is_healthy": True, "unknown": False, "current": 800.0},
    }

    # 1. 매수 후보 분석 워커 스킵 테스트
    item = {'code': '000660', 'name': 'SK하이닉스', 'group': 'stocks_kr'}
    res = trader._analyze_candidate_worker(
        item=item,
        holding_codes=set(),
        rules_map={},
        restricted_stocks={},
        market_regime_adj={},
        safe_delay=0,
        reentry_hurdles={},
        holdings_dfs={},
        holding_groups_map={}
    )
    
    # NXT 거래 불가 종목이므로 스킵 로그 객체 반환 확인
    assert res is not None
    assert res.get('type') == 'log_only'
    assert '대체거래소(NXT) 거래 불가' in res.get('log')
    
    # 2. 매도 후보 분석 로직 스킵 테스트
    holdings = [{'pdno': '000660', 'prdt_name': 'SK하이닉스', 'ord_psbl_qty': '10', 'evlu_pfls_rt': '5.0', 'prpr': '60000', 'pchs_avg_pric': '55000'}]
    with patch.object(trader, 'set_stock_state') as mock_set_state:
        trader._check_sell_conditions(holdings)
        # NXT 불가 종목으로 스킵되며, 상태가 None으로 세팅되었는지 확인
        mock_set_state.assert_called_with('000660', None)

# ----------------------------------------------------------------------------
# [2026-09-14] KRX 애프터마켓 주문 유형코드 — 정규장 코드는 APBK3061 로 거부된다(16:43 실측)
# ----------------------------------------------------------------------------

@pytest.mark.parametrize("regular, after", [("00", "41"), ("01", "44"), ("03", "44"), ("04", "47")])
def test_after_market_maps_regular_order_types(regular, after):
    with patch.object(api, 'krx_after_window', return_value=True):
        assert api.after_market_ord_dvsn(regular) == after
    with patch.object(api, 'krx_after_window', return_value=False):
        assert api.after_market_ord_dvsn(regular) == regular, "정규장에서는 손대지 않는다"


def test_after_market_code_is_not_double_mapped():
    with patch.object(api, 'krx_after_window', return_value=True):
        assert api.after_market_ord_dvsn("41") == "41"
        assert api.after_market_ord_dvsn("44") == "44"


def test_place_order_sends_after_market_code_and_krx(real_account):
    """애프터에 낸 지정가(00)는 41 로, 거래소는 KRX 로 나간다 — 시장가(01)는 최유리(44)·단가 0."""
    with patch.object(api, 'krx_after_window', return_value=True), \
         patch.object(api, 'call_api', side_effect=[ACCEPT, ACCEPT]) as call:
        api.place_order("domestic", "buy", "018880", 1, 3400, "00")
        api.place_order("domestic", "buy", "018880", 1, 0, "01")
    d0 = call.call_args_list[0].kwargs['data']; d1 = call.call_args_list[1].kwargs['data']
    assert (d0['ORD_DVSN'], d0['EXCG_ID_DVSN_CD'], d0['ORD_UNPR']) == ("41", "KRX", "3400")
    assert (d1['ORD_DVSN'], d1['EXCG_ID_DVSN_CD'], d1['ORD_UNPR']) == ("44", "KRX", "0")


def test_revise_cancel_uses_after_market_code_too(real_account):
    """정정취소도 같은 ORD_DVSN 필드를 쓴다(KIS 공지) — 미체결 자동취소가 애프터에서 거부되면 주문이 매달린다."""
    with patch.object(api, 'krx_after_window', return_value=True), \
         patch.object(api, 'call_api', return_value={'rt_cd': '0', 'output': {'ODNO': 'C1'}}) as call:
        api.revise_cancel_order("domestic", "cancel", "0001", "018880", 1, "0", "02", "00")
    assert call.call_args.kwargs['data']['ORD_DVSN'] == "41"


def test_toss_after_market_market_order_becomes_limit_at_current_price():
    """[2026-09-14] 토스 경로엔 KIS 의 01→44 매핑이 닿지 않는다 — 16~20시 MARKET 은 현재가 지정가로."""
    with patch.object(api.config.session, 'is_toss', True), \
         patch.object(api, 'krx_after_window', return_value=True), \
         patch.object(api, 'get_current_price', return_value=3455), \
         patch('api.toss.toss_api.create_order', return_value={'orderId': 'T1'}) as co:
        res = api._toss_place_order("domestic", "sell", "018880", 1, 0, "01")
    assert res['rt_cd'] == '0'
    body = co.call_args.kwargs
    assert body['order_type'] == 'LIMIT' and body['price'] == 3455
    # 정규장에서는 종전대로 MARKET
    with patch.object(api.config.session, 'is_toss', True), \
         patch.object(api, 'krx_after_window', return_value=False), \
         patch('api.toss.toss_api.create_order', return_value={'orderId': 'T2'}) as co:
        api._toss_place_order("domestic", "sell", "018880", 1, 0, "01")
    assert co.call_args.kwargs['order_type'] == 'MARKET'
