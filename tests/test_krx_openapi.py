"""KRX Open API 적재·조회 — 네트워크 없이 _call 을 흉내 내어 규약을 고정한다.

[배경 · 2026-09-17] data.krx.co.kr 스크래핑(pykrx)이 약관 위반으로 IP 차단 → 공식 Open API 로
옮겼다. 조회 단위가 '기준일 하루 × 전 종목'이라 날짜별 스냅샷을 SQLite 에 누적한다.
"""
from datetime import datetime
from unittest.mock import MagicMock, patch

import json
import os
import time

import pandas as pd
import pytest

import config
from modules import krx_openapi as oa

NOW = datetime(2026, 9, 18, 9, 0)          # 금요일 09:00 → 최신 가능일 = 09-17(목)


def _stock_rows(dd, closes):
    return [{"BAS_DD": dd, "ISU_CD": code, "ISU_NM": f"N{code}", "MKT_NM": "KOSPI", "SECT_TP_NM": "",
             "TDD_CLSPRC": str(c), "CMPPREVDD_PRC": "0", "FLUC_RT": "0", "TDD_OPNPRC": str(c - 1),
             "TDD_HGPRC": str(c + 2), "TDD_LWPRC": str(c - 2), "ACC_TRDVOL": "100", "ACC_TRDVAL": "1",
             "MKTCAP": str(c * 1000), "LIST_SHRS": "1000"} for code, c in closes.items()]


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "KRX_OPENAPI_DB_PATH", str(tmp_path / "oa.db"), raising=False)
    monkeypatch.setattr(config, "KRX_OPENAPI_CALL_INTERVAL_SEC", 0.0, raising=False)
    monkeypatch.setattr(config, "KRX_OPENAPI_MAX_INLINE_CALLS", 60, raising=False)
    monkeypatch.setattr(config, "KRX_OPENAPI_BACKGROUND_FILL", False, raising=False)   # 켜는 테스트만 켠다
    monkeypatch.setenv(oa.ENV_KEY, "TESTKEY")
    oa._DISABLED_UNTIL[0] = 0.0
    calls = []

    def fake_call(api_id, dd):
        calls.append((api_id, dd))
        if dd == "20260915":                       # 휴장일처럼 빈 응답
            return []
        if api_id in oa.STOCK_APIS:
            if api_id == "stk_bydd_trd":
                return _stock_rows(dd, {"005930": 100 + int(dd[-2:]), "000660": 150})
            if api_id == "ksq_bydd_trd":
                rows = _stock_rows(dd, {"247540": 500 + int(dd[-2:])})     # 코스닥은 다른 종목
                for r in rows:
                    r["MKT_NM"] = "KOSDAQ"
                return rows
            if api_id == "etf_bydd_trd":
                rows = _stock_rows(dd, {"0080G0": 9000})
                for r in rows:
                    r.pop("MKT_NM")                                    # ETF 응답엔 시장 칸이 없다
                return rows
            return []
        if api_id == "kospi_dd_trd":
            return [{"BAS_DD": dd, "IDX_CLSS": "KOSPI", "IDX_NM": "코스피 200", "CLSPRC_IDX": "1000.5",
                     "OPNPRC_IDX": "999", "HGPRC_IDX": "1001", "LWPRC_IDX": "998", "ACC_TRDVOL": "7"},
                    {"BAS_DD": dd, "IDX_CLSS": "KOSPI", "IDX_NM": "코스피", "CLSPRC_IDX": "6700",
                     "OPNPRC_IDX": "", "HGPRC_IDX": "", "LWPRC_IDX": "", "ACC_TRDVOL": ""}]
        if api_id == "fut_bydd_trd":
            return [{"BAS_DD": dd, "PROD_NM": "코스피200 선물", "MKT_NM": "정규", "ISU_CD": "A", "ISU_NM": "근월",
                     "TDD_CLSPRC": "250", "TDD_OPNPRC": "249", "TDD_HGPRC": "251", "TDD_LWPRC": "248",
                     "ACC_TRDVOL": "10", "ACC_OPNINT_QTY": "900"},
                    {"BAS_DD": dd, "PROD_NM": "코스피200 선물", "MKT_NM": "정규", "ISU_CD": "B", "ISU_NM": "차월",
                     "TDD_CLSPRC": "252", "TDD_OPNPRC": "251", "TDD_HGPRC": "253", "TDD_LWPRC": "250",
                     "ACC_TRDVOL": "1", "ACC_OPNINT_QTY": "100"},
                    {"BAS_DD": dd, "PROD_NM": "코스피200 선물", "MKT_NM": "야간", "ISU_CD": "A", "ISU_NM": "근월(야간)",
                     "TDD_CLSPRC": "251", "TDD_OPNPRC": "250", "TDD_HGPRC": "252", "TDD_LWPRC": "249",
                     "ACC_TRDVOL": "3", "ACC_OPNINT_QTY": ""}]
        if api_id == "gold_bydd_trd":
            return [{"BAS_DD": dd, "ISU_CD": oa.GOLD_ISU_CD, "ISU_NM": "금 99.99K", "TDD_CLSPRC": "190000",
                     "TDD_OPNPRC": "189000", "TDD_HGPRC": "191000", "TDD_LWPRC": "188000", "ACC_TRDVOL": "55"}]
        if api_id in oa.BASE_INFO_APIS:
            return [{"ISU_CD": "KR7005930003", "ISU_SRT_CD": "005930", "ISU_NM": "삼성전자보통주",
                     "ISU_ABBRV": "삼성전자", "MKT_TP_NM": "KOSPI", "SECUGRP_NM": "주권", "LIST_DD": "19750611",
                     "KIND_STKCERT_TP_NM": "보통주", "PARVAL": "100", "LIST_SHRS": "1000"}]
        return []

    #  monkeypatch 로 건다 — 테스트가 그 위에 monkeypatch 로 한 번 더 바꾸면 되돌리기가 한 스택(LIFO)에서
    #   이뤄져야 진짜 _call 로 돌아온다. patch.object 와 섞으면 patch 가 먼저 진짜를 되돌린 뒤
    #   monkeypatch 가 가짜를 다시 덮어써, 파일 뒤쪽 테스트에 가짜 _call 이 남았다(2026-12-12).
    monkeypatch.setattr(oa, "_call", MagicMock(side_effect=fake_call))
    yield calls


# ── 날짜 규약 ────────────────────────────────────────────
def test_latest_available_is_the_previous_weekday_after_publish_hour():
    assert oa.latest_available_dd(datetime(2026, 9, 18, 9, 0)) == "20260917"
    assert oa.latest_available_dd(datetime(2026, 9, 18, 7, 59)) == "20260916"   # 08:00 전엔 하루 더 전
    assert oa.latest_available_dd(datetime(2026, 9, 21, 10, 0)) == "20260918"   # 월요일 → 금요일


def test_weekends_are_never_asked(store):
    oa.ensure(["kospi_dd_trd"], "20260912", "20260917", now=NOW)
    asked = {dd for _, dd in store}
    assert "20260912" not in asked and "20260913" not in asked
    assert asked == {"20260914", "20260915", "20260916", "20260917"}


# ── 적재·재사용 ──────────────────────────────────────────
def test_stock_daily_is_cut_from_the_daily_snapshots(store):
    df = oa.stock_daily("005930", 4, now=NOW)
    assert list(df["date"]) == ["20260914", "20260916", "20260917"]   # 09-15 는 휴장(빈 응답)
    assert df.attrs["source"] == "OPENAPI"
    assert float(df["close"].iloc[-1]) == 117.0
    n_first = len(store)
    oa.stock_daily("000660", 4, now=NOW)
    assert len(store) == n_first, "같은 날짜 스냅샷을 다시 받았다 — 종목이 달라도 호출은 0이어야 한다"


def test_an_empty_day_is_remembered_as_a_holiday_but_recent_ones_are_retried(store, monkeypatch):
    oa.ensure(oa.STOCK_APIS, "20260914", "20260917", now=NOW)
    n = len(store)
    oa.ensure(oa.STOCK_APIS, "20260914", "20260917", now=NOW)
    assert len(store) == n                                    # TTL 안에서는 다시 묻지 않는다
    with oa._DB_LOCK, oa._connect() as conn:
        conn.execute("UPDATE fetched SET ts = ts - 7200 WHERE bas_dd='20260915'")
    oa.ensure(oa.STOCK_APIS, "20260914", "20260917", now=NOW)
    assert [dd for _, dd in store[n:]] == ["20260915"] * len(oa.STOCK_APIS)  # 최근 빈 날만 TTL 뒤 재확인


def test_a_gap_larger_than_the_inline_cap_returns_none_not_a_partial_history(store, monkeypatch, caplog):
    monkeypatch.setattr(config, "KRX_OPENAPI_MAX_INLINE_CALLS", 2, raising=False)
    assert oa.stock_daily("005930", 10, now=NOW) is None
    assert any("krx_openapi_backfill" in r.getMessage() for r in caplog.records)


def test_unauthorized_disables_the_client_for_a_while(tmp_path, monkeypatch):
    """미승인 서비스의 401 은 10분 쿨다운 — 매 요청마다 KRX 를 두드리지 않는다."""
    import requests

    class _Resp:
        status_code = 401
        text = '{"respMsg":"Unauthorized API Call","respCode":"401"}'

        def json(self):
            return {"respMsg": "Unauthorized API Call", "respCode": "401"}

    monkeypatch.setattr(config, "KRX_OPENAPI_DB_PATH", str(tmp_path / "oa.db"), raising=False)
    monkeypatch.setenv(oa.ENV_KEY, "TESTKEY")
    monkeypatch.setattr(requests, "get", lambda *a, **k: _Resp())
    monkeypatch.setattr(oa, "_throttle", lambda: None)
    oa._DISABLED_UNTIL[0] = 0.0
    with pytest.raises(oa.OpenAPIError) as ei:
        oa._call("kospi_dd_trd", "20260917")
    assert ei.value.status == 401
    assert not oa.is_available()
    assert oa.index_daily("KOSPI", 4, now=NOW) is None     # 쿨다운 중이고 저장소도 비었다 → None
    oa._DISABLED_UNTIL[0] = 0.0


def test_cooldown_still_serves_the_stored_history_and_trims_only_the_tail(store):
    """429/401 쿨다운은 네트워크만 막는다 — 받아 둔 확정분은 그대로 읽고, 비어 있는 최신 날만 잘라 낸다."""
    oa.ensure(oa.STOCK_APIS + ("kospi_dd_trd", "gold_bydd_trd"), "20260910", "20260916", now=NOW)
    n = len(store)
    oa._DISABLED_UNTIL[0] = time.time() + 600
    try:
        assert not oa.is_available() and oa.is_configured()
        df = oa.stock_daily("005930", 7, now=NOW)         # 09-17 이 비었지만 그 앞은 완전하다
        assert list(df["date"])[-1] == "20260916"
        assert oa.index_daily("KOSPI", 7, now=NOW)["date"].iloc[-1] == "20260916"
        assert oa.gold_daily(7, now=NOW)["date"].iloc[-1] == "20260916"
        assert len(store) == n                               # 쿨다운 중엔 한 번도 부르지 않았다
        # 중간에 구멍이 있으면 부분 이력 대신 None
        with oa._DB_LOCK, oa._connect() as conn:
            conn.execute("DELETE FROM fetched WHERE bas_dd='20260914'")
        assert oa.stock_daily("005930", 7, now=NOW) is None
    finally:
        oa._DISABLED_UNTIL[0] = 0.0


def test_cooldown_listing_uses_the_last_stored_snapshot(store):
    oa.ensure(list(oa.BASE_INFO_APIS) + list(oa.STOCK_APIS), "20260916", "20260916", now=NOW)
    n = len(store)
    oa._DISABLED_UNTIL[0] = time.time() + 600
    try:
        lm = oa.listing_map(now=NOW)
        assert lm["005930"]["name"] == "삼성전자" and lm["0080G0"]["market"] == "ETF"
        assert len(store) == n
    finally:
        oa._DISABLED_UNTIL[0] = 0.0


def test_krx_daily_reads_the_store_during_cooldown_and_tops_up_from_fdr(store, monkeypatch):
    from modules import krx_daily
    oa.ensure(oa.STOCK_APIS, "20260910", "20260916", now=NOW)
    monkeypatch.setattr(oa, "latest_available_dd", lambda now=None: "20260917")
    today = datetime.now().strftime("%Y%m%d")
    tail = pd.DataFrame({"date": ["20260916", "20260917", today], "open": [1, 1, 1], "high": [1, 1, 1],
                         "low": [1, 1, 1], "close": [116, 117, 118], "volume": [1, 1, 1]})
    monkeypatch.setattr(krx_daily, "_fetch_fdr", lambda code, s, e: tail.copy())
    krx_daily.clear_cache()
    oa._DISABLED_UNTIL[0] = time.time() + 600
    try:
        df = krx_daily.get_daily("005930", lookback_days=7, use_cache=False)
    finally:
        oa._DISABLED_UNTIL[0] = 0.0
    assert df.attrs["source"] == "OPENAPI+FDR"
    assert df.attrs["official_close_upto"] == "20260916"
    assert list(df["date"])[-3:] == ["20260916", "20260917", today]


# ── 지수·선물·금·목록 ──────────────────────────────────────
def test_index_name_matching_ignores_spaces(store):
    df = oa.index_daily("KOSPI200", 4, now=NOW)
    assert float(df["close"].iloc[-1]) == 1000.5
    flat = oa.index_daily("KOSPI", 4, now=NOW)         # 시·고·저 빈값 → 종가로 평탄화
    assert float(flat["open"].iloc[-1]) == 6700.0


def test_front_month_is_the_contract_with_the_largest_open_interest(store):
    day = oa.k200_futures_daily("F", 4, now=NOW)
    night = oa.k200_futures_daily("CM", 4, now=NOW)
    assert float(day["close"].iloc[-1]) == 250.0        # OI 900 인 A, 252(B) 아님
    assert float(night["close"].iloc[-1]) == 251.0      # 같은 계약의 야간 봉


def test_gold_and_listing(store):
    g = oa.gold_daily(4, now=NOW)
    assert float(g["high"].iloc[-1]) == 191000.0 and float(g["volume"].iloc[-1]) == 55.0
    lst = oa.listing_map(now=NOW)
    assert lst["005930"]["name"] == "삼성전자" and lst["005930"]["market"] == "KOSPI"
    assert lst["005930"]["marcap"] == 117.0 * 1000
    assert lst["0080G0"]["market"] == "ETF" and lst["0080G0"]["name"] == "N0080G0"   # ETF 도 이름·시장이 나온다
    etf = oa.stock_daily("0080G0", 4, now=NOW)
    assert float(etf["close"].iloc[-1]) == 9000.0


def test_a_trading_halt_bar_with_zero_ohlc_is_dropped_but_empty_ohlc_is_flattened(store):
    oa.stock_daily("005930", 4, now=NOW)               # 먼저 적재해 두고 한 봉을 거래정지 모양으로 바꾼다
    with oa._DB_LOCK, oa._connect() as conn:
        conn.execute("INSERT OR REPLACE INTO stock_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     ("20260916", "005930", "KOSPI", "n", 0.0, 0.0, 0.0, 116.0, 0.0, 0.0, 0.0, 1000.0, None))
    df = oa.stock_daily("005930", 4, now=NOW)
    assert "20260916" not in list(df["date"])          # 거래정지(0원 봉)는 버린다
    flat = oa.index_daily("KOSPI", 4, now=NOW)         # 빈 시·고·저(None)는 종가로 평탄화
    assert float(flat["low"].iloc[-1]) == 6700.0


# ── 수정주가 ─────────────────────────────────────────────
def test_a_split_rescales_prior_bars_but_a_rights_issue_does_not():
    rows = [("20180502", 50000, 51000, 49000, 50000, 100, 1000), ("20180503", 50500, 51500, 49500, 50500, 100, 1000),
            ("20180504", 1010, 1030, 990, 1000, 5000, 50000)]
    out = oa.adjust_splits(rows)
    assert out[0][4] == pytest.approx(1000.0) and out[0][5] == pytest.approx(5000.0)
    assert out[2][4] == 1000
    rights = [("20200101", 100, 110, 90, 100, 10, 1000), ("20200102", 100, 110, 90, 100, 10, 2000)]
    assert oa.adjust_splits(rights)[0][4] == 100


# ── 호출부 통합 ──────────────────────────────────────────
def test_krx_daily_prefers_openapi_and_tops_up_today_from_fdr(store, monkeypatch):
    from modules import krx_daily
    krx_daily.clear_cache()
    today = datetime.now().strftime("%Y%m%d")
    tail = pd.DataFrame({"date": [today], "open": [1.0], "high": [2.0], "low": [0.5], "close": [1.5], "volume": [9.0]})
    monkeypatch.setattr(krx_daily, "_fetch_fdr", lambda code, s, e: tail)
    monkeypatch.setattr(oa, "latest_available_dd", lambda now=None: "20260917")
    df = krx_daily.get_daily("005930", lookback_days=4, use_cache=False)
    assert df.attrs["source"] == "OPENAPI+FDR"
    assert list(df["date"])[-2:] == ["20260917", today]


def test_a_blank_body_is_retried_but_a_401_is_not(tmp_path, monkeypatch):
    """백필 5,350콜째의 빈 본문('') 한 번이 배치를 멈추면 안 된다 — 일시 오류만 짧게 재시도."""
    import requests
    monkeypatch.setattr(config, "KRX_OPENAPI_DB_PATH", str(tmp_path / "oa.db"), raising=False)
    monkeypatch.setenv(oa.ENV_KEY, "TESTKEY")
    monkeypatch.setattr(oa, "_throttle", lambda: None)
    monkeypatch.setattr(oa, "TRANSIENT_RETRY_WAIT_SEC", 0.0)
    oa._DISABLED_UNTIL[0] = 0.0
    bodies = ["", "", '{"OutBlock_1": [{"BAS_DD": "20190426", "IDX_NM": "코스피", "CLSPRC_IDX": "1"}]}']

    class _Resp:
        status_code = 200

        def __init__(self, text):
            self.text = text

        def json(self):
            import json
            return json.loads(self.text)

    calls = []
    monkeypatch.setattr(requests, "get", lambda *a, **k: calls.append(1) or _Resp(bodies[len(calls) - 1]))
    assert oa._call("kospi_dd_trd", "20190426")[0]["IDX_NM"] == "코스피"
    assert len(calls) == 3                                   # 빈 본문 2회 뒤 성공

    calls.clear()
    monkeypatch.setattr(requests, "get", lambda *a, **k: calls.append(1) or _Resp(""))
    with pytest.raises(oa.OpenAPIError) as ei:
        oa._call("kospi_dd_trd", "20190426")
    assert ei.value.transient and len(calls) == oa.TRANSIENT_RETRIES + 1

    class _Denied(_Resp):
        status_code = 401
    calls.clear()
    monkeypatch.setattr(requests, "get", lambda *a, **k: calls.append(1) or _Denied(""))
    with pytest.raises(oa.OpenAPIError) as ei:
        oa._call("kospi_dd_trd", "20190426")
    assert ei.value.status == 401 and len(calls) == 1        # 인증 거부는 재시도하지 않는다
    oa._DISABLED_UNTIL[0] = 0.0


def test_a_delisted_stock_gets_no_fdr_tail(store, monkeypatch):
    """마지막 확정 봉이 최신 게시일보다 앞이면(폐지·정지) FDR 유령 봉을 덧대지 않는다."""
    from modules import krx_daily
    oa.ensure(oa.STOCK_APIS, "20260910", "20260917", now=NOW)
    with oa._DB_LOCK, oa._connect() as conn:                 # 005930 이 09-16 부터 사라졌다고 치자
        conn.execute("DELETE FROM stock_daily WHERE code='005930' AND bas_dd >= '20260916'")
    monkeypatch.setattr(oa, "latest_available_dd", lambda now=None: "20260917")
    called = []
    monkeypatch.setattr(krx_daily, "_fetch_fdr", lambda code, s, e: called.append(code))
    krx_daily.clear_cache()
    df = krx_daily.get_daily("005930", lookback_days=7, use_cache=False)
    assert df.attrs["source"] == "OPENAPI" and not called
    assert str(df["date"].iloc[-1]) == "20260914"


def test_exchange_base_price_drives_the_adjustment_and_shares_rule_is_the_fallback():
    """기준가(종가−전일대비)가 직전 종가와 다르면 그 배율로 이전 봉을 되감는다 — 권리락·인적분할도.

    SKT 2021-11-29 형: 주식수 ×3.04 인데 가격은 ÷5.8(분할+인적분할) → 종전 규칙은 갭 47% 로 기각.
    현대일렉트릭 2017-11-17 형: 주식수 불변·기준가 ÷2(권리락) → 종전 규칙은 아예 못 봄.
    """
    skt = [("20211025", 315500, 316000, 309000, 309500, 100, 72_060_143, 1000),
           ("20211129", 53400, 58000, 53000, 57900, 11_000_000, 218_833_144, 4500)]
    out = oa.adjust_splits(skt)
    assert out[0][4] == pytest.approx(309500 * 53400 / 309500) and out[0][4] == pytest.approx(53400)
    assert out[0][5] == pytest.approx(100 * 309500 / 53400)
    assert out[1][4] == 57900

    rights = [("20171116", 225500, 230000, 225000, 229500, 100, 3_710_107, 4000),
              ("20171117", 117500, 118000, 115000, 117500, 200, 3_710_107, 2000)]
    out = oa.adjust_splits(rights)
    assert out[0][4] == pytest.approx(229500 * 115500 / 229500)

    ordinary = [("20200101", 100, 110, 90, 100, 10, 1000, 1), ("20200102", 101, 111, 91, 103, 10, 1000, 3)]
    assert oa.adjust_splits(ordinary)[0][4] == 100                     # 기준가 = 직전 종가 → 보정 없음

    legacy = [("20180503", 50500, 51500, 49500, 50500, 100, 1000), ("20180504", 1010, 1030, 990, 1000, 5000, 50000)]
    assert oa.adjust_splits(legacy)[0][4] == pytest.approx(1010.0)     # chg 없으면 주식수 규칙


def test_days_without_chg_lists_legacy_rows_and_refetch_fills_them(store):
    oa.ensure(oa.STOCK_APIS, "20260916", "20260917", now=NOW)
    with oa._DB_LOCK, oa._connect() as conn:
        conn.execute("UPDATE stock_daily SET chg=NULL WHERE bas_dd='20260916'")
    todo = oa.days_without_chg()
    assert {dd for _, dd in todo} == {"20260916"} and ("stk_bydd_trd", "20260916") in todo
    n = len(store)
    remaining, calls = oa.refetch(todo, 10)
    assert remaining == 0 and calls == len(todo) and len(store) == n + calls
    assert oa.days_without_chg() == []


# ── 2026-09-20 감사: 빈 꼬리 날·동시 ensure ──────────────────────
def test_a_holiday_or_unpublished_tail_day_does_not_cut_the_fdr_top_up(store, monkeypatch):
    """어제가 휴장(또는 아직 게시 전)이면 span_end 가 빈 날이다 — 살아 있는 종목의 오늘 봉 덧대기를
    끊으면 안 된다. 폐지 판정의 기준은 '남들은 봉이 있는 마지막 날'이다."""
    from modules import krx_daily
    oa.ensure(oa.STOCK_APIS, "20260910", "20260915", now=NOW)      # 09-15 는 빈 응답(휴장)
    monkeypatch.setattr(oa, "latest_available_dd", lambda now=None: "20260915")
    base = oa.stock_daily("005930", 7, now=NOW)
    assert base.attrs["span_end"] == "20260914" and str(base["date"].iloc[-1]) == "20260914"
    today = datetime.now().strftime("%Y%m%d")
    tail = pd.DataFrame({"date": ["20260914", today], "open": [1, 1], "high": [1, 1], "low": [1, 1],
                         "close": [114, 200], "volume": [1, 1]})
    called = []
    monkeypatch.setattr(krx_daily, "_fetch_fdr", lambda code, s, e: (called.append(code), tail.copy())[1])
    krx_daily.clear_cache()
    df = krx_daily.get_daily("005930", lookback_days=7, use_cache=False)
    assert called and df.attrs["source"] == "OPENAPI+FDR"
    assert list(df["date"])[-2:] == ["20260914", today]
    # 같은 상황에서 정말로 폐지된 종목(남들이 봉을 가진 09-14 에 없다)은 여전히 덧대지 않는다
    with oa._DB_LOCK, oa._connect() as conn:
        conn.execute("DELETE FROM stock_daily WHERE code='005930' AND bas_dd >= '20260912'")
    called.clear()
    krx_daily.clear_cache()
    df = krx_daily.get_daily("005930", lookback_days=7, use_cache=False)
    assert not called and df.attrs["source"] == "OPENAPI"


def test_concurrent_callers_do_not_fetch_the_same_missing_days_twice(store, monkeypatch):
    """분석 워커 N 개가 같은 아침에 stock_daily 를 부르면 빠진 날짜를 한 번만 받는다."""
    import threading
    real = oa._call
    monkeypatch.setattr(oa, "_call", lambda a, d: (time.sleep(0.02), real(a, d))[1])
    errors = []

    def worker(code):
        try:
            oa.stock_daily(code, 5, now=NOW)
        except Exception as e:      # noqa: BLE001
            errors.append(e)
    threads = [threading.Thread(target=worker, args=(c,)) for c in ("005930", "000660", "247540", "005930")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert len(store) == len(set(store)), "같은 (서비스, 날짜)를 두 번 받았다"


def test_a_large_gap_is_filled_in_the_background_without_blocking_the_caller(store, monkeypatch):
    """[2026-10-02] 캡을 넘는 결손은 호출한 스레드가 받지 않는다 — 백그라운드 한 스레드가 채운다.

    종전엔 캡(60콜·건당 2초)을 다 받고서야 None 을 돌려줘 자동매매 주기가 종목당 2분 멈췄다.
    """
    import threading
    monkeypatch.setattr(config, "KRX_OPENAPI_BACKGROUND_FILL", True, raising=False)
    monkeypatch.setattr(config, "KRX_OPENAPI_MAX_INLINE_CALLS", 2, raising=False)
    caller = threading.current_thread().name
    seen = []
    orig = oa._call                                  # 픽스처의 가짜 _call — 누가 불렀는지 기록
    monkeypatch.setattr(oa, "_call", lambda a, d: seen.append(threading.current_thread().name) or orig(a, d))
    try:
        assert oa.stock_daily("005930", 10, now=NOW) is None          # 즉시 폴백(부분 이력 금지)
        assert oa.wait_background_fill(10)
    finally:
        oa.wait_background_fill(10)
    assert seen and caller not in seen, "호출한 스레드가 직접 받았다 — 기다리지 않아야 한다"
    df = oa.stock_daily("005930", 10, now=NOW)                         # 채워진 뒤엔 저장소로 답한다
    assert df is not None and list(df["date"])[-1] == "20260917"


def test_only_one_background_fill_runs_at_a_time(store, monkeypatch):
    import threading
    monkeypatch.setattr(config, "KRX_OPENAPI_BACKGROUND_FILL", True, raising=False)
    gate = threading.Event()
    orig = oa._call
    monkeypatch.setattr(oa, "_call", lambda a, d: (gate.wait(5), orig(a, d))[1])
    try:
        assert oa._start_background_fill(list(oa.STOCK_APIS), "20260910", "20260917", now=NOW)
        assert not oa._start_background_fill(list(oa.STOCK_APIS), "20260910", "20260917", now=NOW)
        assert oa.stock_daily("005930", 7, now=NOW) is None             # 도는 동안엔 저장소만(비어 있음)
    finally:
        gate.set()
        assert oa.wait_background_fill(10)


def test_status_text_reports_a_store_gap(store, monkeypatch):
    """파이 저장소가 비어 있어도 기동 점검은 '사용'만 찍었다 — 결손을 보이게 한다."""
    monkeypatch.setattr(oa, "latest_available_dd", lambda now=None: "20260917")
    ok, msg = oa.status_text()
    assert ok and "저장소 결손" in msg and "krx_openapi_backfill" in msg
    monkeypatch.setattr(oa, "stock_gap", lambda *a, **k: 0)
    ok, msg = oa.status_text()
    assert ok and "결손" not in msg


# ---------------------------------------------------------------------------
# [2026-10-02] 백그라운드 적재가 잠금을 쥔 동안 화면·판정 경로가 멈추지 않는다
#  재현(수정 전): 300콜 백그라운드 적재 중 listing_map() 이 적재가 끝날 때까지 20.7초 멈췄다.
#  운영 환산(3,000콜·건당 2초·워커 3) 최대 약 33분 — 마스터에 없는 종목의 시장 판정·종목명·테마 화면이 선다.
# ---------------------------------------------------------------------------
def _slow_bg_setup(tmp_path, monkeypatch, per_call=0.05, budget=300):
    import time as _t
    monkeypatch.setattr(config, "KRX_OPENAPI_DB_PATH", str(tmp_path / "oa.db"), raising=False)
    monkeypatch.setattr(config, "KRX_OPENAPI_BACKGROUND_FILL", True, raising=False)
    monkeypatch.setattr(config, "KRX_OPENAPI_BACKGROUND_MAX_CALLS", budget, raising=False)
    monkeypatch.setattr(oa, "api_key", lambda: "x")
    monkeypatch.setattr(oa, "_call", lambda api_id, dd: (_t.sleep(per_call), [])[1])
    monkeypatch.setattr(oa, "ENSURE_WAIT_SEC", 0.5)


def test_listing_map_does_not_wait_for_the_background_fill(tmp_path, monkeypatch):
    import time as _t
    from datetime import datetime as _dt
    _slow_bg_setup(tmp_path, monkeypatch)
    now = _dt(2026, 10, 2, 12, 0)
    try:
        oa.stock_daily("005930", 400, now=now)            # 결손이 커서 백그라운드 적재가 뜬다
        _t.sleep(0.2)
        assert oa.background_fill_running()
        t0 = _t.time()
        oa.listing_map(now=now)
        assert _t.time() - t0 < 2.0, "listing_map 이 백그라운드 적재를 기다렸다"
        assert oa.background_fill_running(), "적재가 이미 끝나 버려 검증이 성립하지 않는다"
    finally:
        oa.wait_background_fill(60)


def test_inline_ensure_gives_up_after_the_wait_cap(tmp_path, monkeypatch):
    import threading
    import time as _t
    _slow_bg_setup(tmp_path, monkeypatch)
    held = threading.Event()
    release = threading.Event()

    def _hold():
        with oa._ENSURE_LOCK:
            held.set()
            release.wait(5)

    th = threading.Thread(target=_hold, daemon=True)
    th.start()
    held.wait(2)
    try:
        t0 = _t.time()
        with pytest.raises(oa.EnsureBusy):
            oa.ensure(list(oa.STOCK_APIS), "20260901", "20260902", lock_timeout=0.3)
        assert _t.time() - t0 < 1.5
    finally:
        release.set()
        th.join(2)


# ── 소속부·주식 종류 (탐색 메뉴가 FDR 대신 쓴다 · 2026-10-04) ─────────────
def test_listing_map_carries_dept_and_kind(store):
    real = oa._call.side_effect

    def with_sect(api_id, dd):
        rows = real(api_id, dd)
        if api_id in oa.BASE_INFO_APIS:
            rows = [dict(r, SECT_TP_NM="관리종목(소속부없음)") for r in rows]
        return rows

    with patch.object(oa, "_call", side_effect=with_sect):
        lm = oa.listing_map(now=NOW)
    assert lm["005930"]["dept"] == "관리종목(소속부없음)"
    assert lm["005930"]["kind"] == "보통주"
    assert lm["0080G0"]["dept"] == ""                    # ETF 는 기본정보가 없어 빈 칸


def test_old_db_without_dept_column_refetches_base_info(store):
    import sqlite3
    oa.listing_map(now=NOW)
    path = config.KRX_OPENAPI_DB_PATH
    with sqlite3.connect(path) as c:                      # 칸이 없던 옛 파일로 되돌린다
        c.execute("ALTER TABLE isu_base DROP COLUMN sect")
    n = len(store)
    oa.listing_map(now=NOW)
    again = [a for a, _ in store[n:]]
    assert set(again) == set(oa.BASE_INFO_APIS), "소속부가 빈 기본정보를 다시 받아야 한다"


# ── 이음매 재기준: 오늘 권리락·분할 (2026-10-04) ───────────────────────
def _tail_with_last(today, last_open, today_open):
    return pd.DataFrame({"date": ["20260917", today], "open": [last_open, today_open],
                         "high": [last_open + 1, today_open + 1], "low": [last_open - 1, today_open - 1],
                         "close": [last_open, today_open], "volume": [9.0, 9.0]})


def test_split_today_rebases_the_confirmed_history(store, monkeypatch):
    """50:1 분할 당일 — 네이버는 어제 봉까지 새 기준, Open API 는 다음 날 08:00 까지 옛 기준이다."""
    from modules import krx_daily
    krx_daily.clear_cache()
    today = datetime.now().strftime("%Y%m%d")
    monkeypatch.setattr(oa, "latest_available_dd", lambda now=None: "20260917")
    monkeypatch.setattr(krx_daily, "_fetch_fdr", lambda code, s, e: _tail_with_last(today, 116 / 50, 2.4))
    df = krx_daily.get_daily("005930", lookback_days=4, use_cache=False)
    assert df.attrs["seam_rebase"] == pytest.approx(1 / 50)
    assert float(df["close"].iloc[-2]) == pytest.approx(117 / 50)       # 어제 종가가 새 기준
    assert list(df["date"])[-1] == today
    gap = float(df["open"].iloc[-1]) / float(df["close"].iloc[-2]) - 1
    assert abs(gap) < 0.05, f"분할이 가짜 갭({gap:.0%})으로 남았다"


def test_ordinary_day_is_not_rebased(store, monkeypatch):
    from modules import krx_daily
    krx_daily.clear_cache()
    today = datetime.now().strftime("%Y%m%d")
    monkeypatch.setattr(oa, "latest_available_dd", lambda now=None: "20260917")
    #  같은 날 시가는 같다(네이버는 정수 반올림 — 0.01% 안)
    monkeypatch.setattr(krx_daily, "_fetch_fdr", lambda code, s, e: _tail_with_last(today, 116.004, 118))
    df = krx_daily.get_daily("005930", lookback_days=4, use_cache=False)
    assert "seam_rebase" not in df.attrs
    assert float(df["close"].iloc[-2]) == 117.0


# ---------------------------------------------------------------------------
# [2026-10-22] 병렬 적재가 받아 두고 못 저장한 응답을 무한히 쌓지 않는다
#  파이(1GB)에서 606건 백필(워커 3)이 앱 옆에서 가용 116MB 경고를 냈다 — pool.map 이 전부를
#  한꺼번에 제출해 저장(소비)보다 빠른 수신분이 메모리에 쌓였다. 앱 백그라운드 적재도 같은 길.
# ---------------------------------------------------------------------------
def test_parallel_ensure_bounds_responses_held_before_store(tmp_path, monkeypatch):
    import threading
    import time as _t
    monkeypatch.setattr(config, "KRX_OPENAPI_DB_PATH", str(tmp_path / "oa.db"), raising=False)
    monkeypatch.setattr(oa, "api_key", lambda: "x")
    lock = threading.Lock()
    started = [0]

    def fast_call(api_id, dd):              # 받기는 빠르고
        with lock:
            started[0] += 1
        return []

    peak = [0]

    def slow_store(api_id, dd, n, calls, total):   # 저장(소비)은 느리다 — 파이 조건
        with lock:
            peak[0] = max(peak[0], started[0] - calls)
        _t.sleep(0.005)

    monkeypatch.setattr(oa, "_call", fast_call)
    workers = 3
    remaining, calls = oa.ensure(["stk_bydd_trd"], "20250101", "20250930", max_calls=150,
                                 progress=slow_store, workers=workers)
    assert calls == 150 and started[0] == 150
    # 수정 전: 소비 1건째에 이미 거의 전부(≈150)가 받아져 있었다
    assert peak[0] <= workers * oa.PREFETCH_PER_WORKER, f"저장 전 응답 {peak[0]}건이 쌓였다"


def test_bounded_map_keeps_order_and_stops_submitting_on_error():
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=3) as pool:
        assert list(oa._bounded_map(pool, lambda x: x * 2, range(20), 4)) == [x * 2 for x in range(20)]
        assert list(oa._bounded_map(pool, lambda x: x, [], 4)) == []

    seen = []

    def boom(x):
        seen.append(x)
        if x == 2:
            raise RuntimeError("x")
        return x

    with ThreadPoolExecutor(max_workers=1) as pool:
        gen = oa._bounded_map(pool, boom, range(100), 3)
        assert next(gen) == 0 and next(gen) == 1
        with pytest.raises(RuntimeError):
            next(gen)
    assert max(seen) < 10, "실패 뒤에도 나머지를 다 제출했다"


def test_top_by_value_reads_both_markets_by_trading_value(store, monkeypatch):
    """6-9 후보 보강용 — 그날 코스피·코스닥 거래대금 상위 n 씩, ETF 는 빼고, 한 시장이라도 없으면 모름."""
    ensured = []
    monkeypatch.setattr(oa, "ensure", lambda apis, s, e, **k: ensured.append((tuple(apis), s, e, k)) or (0, 0))
    with oa._connect() as conn:
        conn.executemany(
            "INSERT INTO stock_daily (bas_dd, code, market, name, close, value) VALUES (?,?,?,?,?,?)",
            [("20261210", "005930", "KOSPI", "삼성전자", 1, 900), ("20261210", "000660", "KOSPI", "SK하이닉스", 1, 950),
             ("20261210", "079550", "KOSPI", "LIG", 1, 100), ("20261210", "247540", "KOSDAQ GLOBAL", "에코프로비엠", 1, 300),
             ("20261210", "196170", "KOSDAQ", "알테오젠", 1, 200), ("20261210", "069500", "ETF", "KODEX 200", 1, 99999),
             ("20261211", "005930", "KOSPI", "삼성전자", 1, 1)])
    assert oa.top_by_value("20261210", 2) == [("000660", "SK하이닉스"), ("005930", "삼성전자"),
                                             ("247540", "에코프로비엠"), ("196170", "알테오젠")]
    assert ensured[0][:3] == (("stk_bydd_trd", "ksq_bydd_trd"), "20261210", "20261210"), "그날 두 시장만 채운다"
    assert ensured[0][3]["max_calls"] == 2 and ensured[0][3]["lock_timeout"] == 5
    assert oa.top_by_value("20261211", 2) is None, "코스닥 행이 없으면 반쪽 목록을 주지 않는다"


def test_top_by_value_without_key_is_unknown(store, monkeypatch):
    monkeypatch.delenv(oa.ENV_KEY, raising=False)
    assert oa.top_by_value("20261210", 50) is None


def test_a_timeout_cools_down_instead_of_retrying(tmp_path, monkeypatch):
    """[2026-12-12] 서버가 TLS 연결만 받고 응답을 안 주면 30초×3회씩 기다려 기동이 3분 넘게 멈췄다.
    타임아웃은 재시도하지 않고 쿨다운을 건다 — 다음 호출은 네트워크를 타지 않는다. 연결 끊김은 종전대로 재시도."""
    import requests
    monkeypatch.setattr(config, "KRX_OPENAPI_DB_PATH", str(tmp_path / "oa.db"), raising=False)
    monkeypatch.setenv(oa.ENV_KEY, "TESTKEY")
    monkeypatch.setattr(oa, "_throttle", lambda: None)
    monkeypatch.setattr(oa, "TRANSIENT_RETRY_WAIT_SEC", 0.0)
    oa._DISABLED_UNTIL[0] = 0.0
    calls = []

    def timeout(*a, **k):
        calls.append(1)
        raise requests.exceptions.ReadTimeout("Read timed out. (read timeout=30)")

    monkeypatch.setattr(requests, "get", timeout)
    try:
        with pytest.raises(oa.OpenAPIError) as ei:
            oa._call("kospi_dd_trd", "20261211")
        assert not ei.value.transient and len(calls) == 1, "타임아웃은 다시 묻지 않는다"
        assert oa._DISABLED_UNTIL[0] - time.time() > oa.NO_RESPONSE_COOLDOWN_SEC - 5
        assert not oa.is_available() and "서버 응답 없음" in oa._DISABLED_REASON[0]

        with pytest.raises(oa.OpenAPIError, match="쿨다운 중"):
            oa._call("kosdaq_dd_trd", "20261211")
        assert len(calls) == 1, "쿨다운 동안은 네트워크를 타지 않는다"

        oa._DISABLED_UNTIL[0] = 0.0
        calls.clear()

        def reset(*a, **k):
            calls.append(1)
            raise requests.exceptions.ConnectionError("Connection reset by peer")

        monkeypatch.setattr(requests, "get", reset)
        with pytest.raises(oa.OpenAPIError) as ei:
            oa._call("kospi_dd_trd", "20261211")
        assert ei.value.transient and len(calls) == oa.TRANSIENT_RETRIES + 1
        assert oa.is_available(), "연결 끊김은 쿨다운을 걸지 않는다"
    finally:
        oa._DISABLED_UNTIL[0] = 0.0


def test_requests_use_short_connect_and_read_timeouts(tmp_path, monkeypatch):
    """[2026-12-12] 무응답 서버에 기동이 30초씩 서던 자리 — 연결 5초·응답 10초(평소 응답 2초의 5배)로 묻는다."""
    import requests
    monkeypatch.setattr(config, "KRX_OPENAPI_DB_PATH", str(tmp_path / "oa.db"), raising=False)
    monkeypatch.setenv(oa.ENV_KEY, "TESTKEY")
    monkeypatch.setattr(oa, "_throttle", lambda: None)
    oa._DISABLED_UNTIL[0] = 0.0
    seen = {}

    def fake_get(url, **k):
        seen.update(k)
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"OutBlock_1": []}
        return resp

    monkeypatch.setattr(requests, "get", fake_get)
    assert oa._call("kospi_dd_trd", "20261211") == []
    assert seen["timeout"] == (5, 10) == (oa.CONNECT_TIMEOUT_SEC, oa.READ_TIMEOUT_SEC)


def test_cooldown_survives_a_restart_and_expires(tmp_path, monkeypatch):
    """[2026-12-12] 쿨다운이 메모리에만 있으면 재기동마다 첫 호출이 타임아웃을 다시 채운다 — 파일에 남겨 이어받는다.
    지난 기록은 무시하고, 이미 더 긴 쿨다운이 걸려 있으면 짧은 기록으로 줄이지 않는다."""
    monkeypatch.setattr(config, "KRX_OPENAPI_DB_PATH", str(tmp_path / "oa.db"), raising=False)
    monkeypatch.setenv(oa.ENV_KEY, "TESTKEY")
    monkeypatch.setattr(oa, "_COOLDOWN_LOADED", [True])
    monkeypatch.setattr(oa, "_DISABLED_UNTIL", [0.0])
    monkeypatch.setattr(oa, "_DISABLED_REASON", [""])

    oa._disable(600, "서버 응답 없음(kospi_dd_trd 20261211)")
    assert os.path.exists(oa._cooldown_path())

    # 재기동: 메모리는 비고 아직 읽지 않은 상태
    oa._COOLDOWN_LOADED[0], oa._DISABLED_UNTIL[0], oa._DISABLED_REASON[0] = False, 0.0, ""
    assert not oa.is_available(), "직전 실행의 쿨다운을 이어받는다"
    assert "서버 응답 없음" in oa._DISABLED_REASON[0] and "직전 실행" in oa._DISABLED_REASON[0]
    with pytest.raises(oa.OpenAPIError, match="쿨다운 중"):
        oa._call_once("kospi_dd_trd", "20261211")

    # 지난 기록은 무시
    with open(oa._cooldown_path(), "w", encoding="utf-8") as f:
        json.dump({"until": time.time() - 1, "reason": "옛 기록"}, f)
    oa._COOLDOWN_LOADED[0], oa._DISABLED_UNTIL[0] = False, 0.0
    assert oa.is_available()

    # 더 긴 쿨다운(429 자정까지)을 짧은 기록으로 줄이지 않는다
    with open(oa._cooldown_path(), "w", encoding="utf-8") as f:
        json.dump({"until": time.time() + 60, "reason": "짧은 것"}, f)
    long_until = time.time() + 3600
    oa._COOLDOWN_LOADED[0], oa._DISABLED_UNTIL[0] = False, long_until
    assert oa._cooling_down() and oa._DISABLED_UNTIL[0] == long_until
