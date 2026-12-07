"""한투 미국 주문의 세션별 창구 — 주간거래는 전용 API, 그 밖은 일반 API 에 지정가(2026-12-07).

[배경] 수동 주문 화면이 세션마다 ORD_DVSN 을 32/34/31 로 바꿔 일반 주문 API 로 보냈다. 한투 공식
 예제(open-trading-api examples_llm/overseas_stock/order.py)에서 그 값은 주문 유형이다 —
 32=LOO(장개시지정가)·34=LOC(장마감지정가)·31=MOO(장개시시장가, 매도 전용). 주간거래는 별도 API
 (daytime_order: /trading/daytime-order, TTTS6036U 매수·TTTS6037U 매도, 지정가 00 만)로만 받고,
 정정·취소도 별도(daytime_order_rvsecncl: TTTS6038U)다.
계약:
 ① 주간거래(us_session_phase == 'day') 중 한투 해외 주문은 주간 창구·주간 TR 에 지정가 00 으로 간다.
 ② 그 밖의 세션은 종전 창구 그대로(tr_id 는 TR 표에서 고른다), 넘겨받은 주문구분을 그대로 쓴다.
 ③ 정정·취소도 같은 규칙으로 창구를 고른다.
 ④ 세션 판정이 실패하면 일반 창구로 보낸다.
 ⑤ 국내 주문·토스 경로는 이 판정을 타지 않는다.
"""
import pytest

import api
from core import constants


@pytest.fixture
def kis(monkeypatch):
    calls = []

    def fake_call_api(url_path, market, category, action, **k):
        calls.append({"url": url_path, "market": market, "category": category, "action": action, **k})
        return {"rt_cd": "0", "msg1": "ok", "output": {"ODNO": "0000123"}}
    monkeypatch.setattr(api, "call_api", fake_call_api)
    monkeypatch.setattr(api, "_paper_active", lambda: False)
    monkeypatch.setattr(api, "_prepare_account_params", lambda a, b: ("12345678", "01"))
    monkeypatch.setattr(api.config.session, "is_toss", False, raising=False)
    return calls


def _phase(monkeypatch, value):
    def f():
        if isinstance(value, Exception):
            raise value
        return value
    monkeypatch.setattr(api, "us_session_phase", f)


@pytest.mark.parametrize("action,tr", [("buy", "TTTS6036U"), ("sell", "TTTS6037U")])
def test_주간거래_주문은_주간_창구에_지정가로_간다(kis, monkeypatch, action, tr):
    _phase(monkeypatch, "day")
    res = api.place_order("overseas", action, "AAPL", 2, "201.50", "31", exchange_code="NAS")
    assert res["rt_cd"] == "0"
    (c,) = kis
    assert c["url"] == "/uapi/overseas-stock/v1/trading/daytime-order"
    assert c["tr_id"] == tr and c["method"] == "POST"
    d = c["data"]
    assert d["ORD_DVSN"] == "00", "주간거래는 지정가만 — 넘겨받은 값이 무엇이든"
    assert d["OVRS_EXCG_CD"] == "NASD" and d["PDNO"] == "AAPL"
    assert d["ORD_QTY"] == "2" and d["OVRS_ORD_UNPR"] == "201.50"
    assert {"CTAC_TLNO", "MGCO_APTM_ODNO", "ORD_SVR_DVSN_CD"} <= set(d)


@pytest.mark.parametrize("phase", ["pre", "regular", "after", "closed"])
def test_주간거래가_아니면_종전_창구다(kis, monkeypatch, phase):
    _phase(monkeypatch, phase)
    api.place_order("overseas", "buy", "AAPL", 1, "200", "00", exchange_code="NYS")
    (c,) = kis
    assert c["url"] == constants.API_URLS["OVERSEAS"]["TRADING"]["ORDER"]
    assert c["tr_id"] is None, "TR 표(TTTT1002U)에서 고른다"
    assert c["data"]["ORD_DVSN"] == "00" and c["data"]["OVRS_EXCG_CD"] == "NYSE"
    assert "CTAC_TLNO" not in c["data"]


def test_세션_판정이_실패하면_일반_창구다(kis, monkeypatch):
    _phase(monkeypatch, RuntimeError("calendar"))
    api.place_order("overseas", "sell", "AAPL", 1, "200", "00", exchange_code="NAS")
    assert kis[0]["url"] == constants.API_URLS["OVERSEAS"]["TRADING"]["ORDER"]


@pytest.mark.parametrize("action,type_cd", [("cancel", "02"), ("revise", "01")])
def test_주간거래_정정취소는_주간_창구다(kis, monkeypatch, action, type_cd):
    _phase(monkeypatch, "day")
    res = api.revise_cancel_order("overseas", action, "0000777", "AAPL", 1, "199", type_cd, "00",
                                  exchange_code="AMS")
    assert res["rt_cd"] == "0"
    (c,) = kis
    assert c["url"] == "/uapi/overseas-stock/v1/trading/daytime-order-rvsecncl"
    assert c["tr_id"] == "TTTS6038U"
    d = c["data"]
    assert d["ORGN_ODNO"] == "0000777" and d["RVSE_CNCL_DVSN_CD"] == type_cd
    assert d["OVRS_EXCG_CD"] == "AMEX" and d["ORD_SVR_DVSN_CD"] == "0"


def test_주간거래가_아니면_정정취소도_종전_창구다(kis, monkeypatch):
    _phase(monkeypatch, "regular")
    api.revise_cancel_order("overseas", "cancel", "0000777", "AAPL", 1, "199", "02", "00", exchange_code="NAS")
    assert kis[0]["url"] == constants.API_URLS["OVERSEAS"]["TRADING"]["REVISE_CANCEL"]
    assert kis[0]["tr_id"] is None


def test_국내_주문은_미국_세션을_보지_않는다(kis, monkeypatch):
    _phase(monkeypatch, "day")
    monkeypatch.setattr(api, "krx_after_window", lambda *a: False)
    monkeypatch.setattr(api, "is_nxt_tradeable", lambda code: False)
    api.place_order("domestic", "buy", "005930", 1, "70000", "00")
    assert kis[0]["url"] == constants.API_URLS["DOMESTIC"]["TRADING"]["BUY"]
    assert kis[0]["tr_id"] is None


def test_토스는_이_경로를_타지_않는다(monkeypatch):
    monkeypatch.setattr(api, "_paper_active", lambda: False)
    monkeypatch.setattr(api.config.session, "is_toss", True, raising=False)
    monkeypatch.setattr(api, "call_api", lambda *a, **k: pytest.fail("토스 모드에서 한투 API 호출"))
    monkeypatch.setattr(api, "_toss_place_order",
                        lambda *a: {"rt_cd": "0", "msg1": "ok", "output": {"ODNO": "T1"}})
    _phase(monkeypatch, "day")
    assert api.place_order("overseas", "buy", "AAPL", 1, "200", "00", exchange_code="NAS")["rt_cd"] == "0"


def test_TR_표에_주간_TR_이_있다():
    t = constants.TR_ID_CONFIG["overseas"]
    assert t["day_trade"] == {"buy": "TTTS6036U", "sell": "TTTS6037U"}
    assert t["day_modify"] == {"cancel": "TTTS6038U", "revise": "TTTS6038U"}
