"""미국 반일장·CME 매일 휴식 — 세션 표기·주문 안내·지수 개장 점이 실제 시간표를 따른다(2026-12-07).

[배경] 휴장일 판정(holidays 라이브러리)은 반일장을 모른다. 그래서 추수감사절 다음 날·크리스마스
 이브(13:00 ET 정규장 마감, 17:00 연장거래 마감)에도 16:00 까지 '정규장', 20:00 까지 '애프터'로
 표기하고 수동 주문도 그 세션으로 안내했다. 지수 표의 개장 점(∙)은 CME 선물의 매일 한 시간 휴식
 (월~목 17:00~18:00 ET)을 몰라 거래가 멈춘 동안에도 켜져 있었다.
계약:
 ① us_early_close_day: 추수감사절 다음 날, 월~목인 7월 3일·12월 24일, config.US_EARLY_CLOSE_DAYS.
    2019~2027 공시 일정과 일치한다.
 ② 반일장 us_session_phase: ~13:00 regular, 13:00~17:00 after, 17:00~20:00 closed(라벨 '장 마감(반일장)').
 ③ 반일장 휴장 기준선(_us_close_passed_at)은 17:00 ET — 20:00 까지 기다리지 않는다.
 ④ 지수 표: 미국 지수는 반일장 13:00 에 닫히고, CME 선물·원자재는 월~목 17시대에 닫힌다.
    미국채 금리·달러인덱스·환율은 CME 시간표가 아니라 각자의 실측 시간표를 따른다
    (2026-12-09, test_index_open_mark.py).
"""
from datetime import date, datetime

import pytest

import api
import config
from modules import market

pytestmark = pytest.mark.real_us_session   # 휴장 판정 자체를 검증한다(conftest 자동 고정 제외)

EARLY = ["20190703", "20191129", "20191224", "20201127", "20201224", "20211126", "20221125",
         "20230703", "20231124", "20240703", "20241129", "20241224", "20250703", "20251128",
         "20251224", "20261127", "20261224", "20271126"]
NOT_EARLY = ["20200703",   # 금 — 독립기념일 대체 휴장
             "20211224",   # 금 — 성탄절 대체 휴장
             "20221223", "20230705", "20261223", "20261225", "20261126", "20271224", "20260702"]


@pytest.mark.parametrize("d", EARLY)
def test_반일장_규칙이_공시_일정과_맞는다(d):
    assert api.us_early_close_day(datetime.strptime(d, "%Y%m%d").date())


@pytest.mark.parametrize("d", NOT_EARLY)
def test_반일장이_아닌_날(d):
    assert not api.us_early_close_day(datetime.strptime(d, "%Y%m%d").date())


def test_규칙_밖_임시_반일장은_설정으로_넣는다(monkeypatch):
    monkeypatch.setattr(config, "US_EARLY_CLOSE_DAYS", ["20260309"])
    assert api.us_early_close_day(date(2026, 3, 9))
    assert api.us_early_close_day(datetime(2026, 3, 9, 14, 0)), "datetime 도 받는다"


def _at(monkeypatch, et):
    monkeypatch.setattr(api, "now_us_eastern", lambda: et)


@pytest.mark.parametrize("hm,phase", [("0929", "pre"), ("1259", "regular"), ("1300", "after"),
                                      ("1659", "after"), ("1700", "closed"), ("1959", "closed")])
def test_크리스마스_이브_세션(monkeypatch, hm, phase):
    _at(monkeypatch, datetime(2026, 12, 24, int(hm[:2]), int(hm[2:])))
    assert api.us_session_phase() == phase


@pytest.mark.parametrize("hm,phase", [("1300", "regular"), ("1559", "regular"), ("1700", "after"),
                                      ("1959", "after")])
def test_평일은_종전_그대로(monkeypatch, hm, phase):
    _at(monkeypatch, datetime(2026, 12, 23, int(hm[:2]), int(hm[2:])))
    assert api.us_session_phase() == phase


def test_반일장_이브_밤은_성탄절_귀속이라_휴장(monkeypatch):
    _at(monkeypatch, datetime(2026, 12, 24, 21, 0))
    assert api.us_session_phase() == "closed"


@pytest.mark.parametrize("hm,text", [("1400", "애프터마켓"), ("1730", "장 마감(반일장) · 정규장 종가")])
def test_반일장_라벨(monkeypatch, hm, text):
    _at(monkeypatch, datetime(2026, 11, 27, int(hm[:2]), int(hm[2:])))
    label, _ = api.market_session_label(is_overseas=True)
    assert label.startswith(text)


def test_주말_라벨은_종전_그대로(monkeypatch):
    _at(monkeypatch, datetime(2026, 11, 28, 15, 0))      # 토요일
    assert api.market_session_label(is_overseas=True)[0].startswith("휴장(주말·공휴일)")


def test_반일장_휴장_기준선은_17시(monkeypatch):
    """반일장 17:05 ET(=KST 다음 날 07:05)에서 본 기준선 = 그날 ET 17:00 = KST 07:00."""
    _at(monkeypatch, datetime(2026, 12, 24, 17, 5))

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 25, 7, 5)
    monkeypatch.setattr(api, "datetime", _Frozen)
    monkeypatch.setattr(api, "market_today", lambda is_overseas=False: "20261224")
    assert api._us_close_passed_at() == datetime(2026, 12, 25, 7, 0)


@pytest.mark.parametrize("et,expected", [
    (datetime(2026, 12, 24, 12, 59), True),
    (datetime(2026, 12, 24, 13, 0), False),
    (datetime(2026, 12, 23, 15, 59), True),
])
def test_미국_지수_개장_점은_반일장_13시에_꺼진다(monkeypatch, et, expected):
    _at(monkeypatch, et)
    assert market.is_market_open_for_index("나스닥") is expected


@pytest.mark.parametrize("name,et,expected", [
    ("나스닥 선물", datetime(2026, 12, 8, 17, 30), False),       # 화 17시대 — CME 매일 휴식
    ("나스닥 선물", datetime(2026, 12, 8, 18, 0), True),
    ("나스닥 선물", datetime(2026, 12, 8, 16, 59), True),
    ("WTI 원유", datetime(2026, 12, 10, 17, 0), False),          # 목
    ("금", datetime(2026, 12, 11, 17, 30), False),                # 금 17시 이후는 주말 판정
    ("금", datetime(2026, 12, 13, 17, 30), False),                # 일 18시 전 — 주말
    ("금", datetime(2026, 12, 13, 18, 30), True),
    ("미국채 10년물 금리", datetime(2026, 12, 8, 17, 25), True),  # 현물 휴식은 17:30 부터(2026-12-09 실측)
    ("미국채 10년물 금리", datetime(2026, 12, 8, 17, 30), False),
    ("달러환율", datetime(2026, 12, 8, 17, 30), True),           # 매일 휴식 없음
])
def test_CME_선물_개장_점은_매일_휴식에_꺼진다(monkeypatch, name, et, expected):
    _at(monkeypatch, et)
    monkeypatch.setattr(api, "is_exchange_holiday", lambda *a, **k: False)
    assert market.is_market_open_for_index(name) is expected
