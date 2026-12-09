"""지수 표 개장 점(∙)은 화면 값이 실제로 움직이는 시간에만 켜진다(2026-12-09).

[배경] 종전에는 해외 선물·금리·FX 를 전부 CME 23시간 시간표 하나로 판정해, 곡물 시간표인 밀은
 하루 6시간 넘게 거래가 없는데도 점이 켜졌고 미국채·달러인덱스는 매일 휴식에도 켜졌다. VIX 는
 Cboe 가 정규장 밖(03:15 ET~)에도 계산하는데 정규장에만 켜졌고, 아시아는 점심 휴장을 무시했으며
 닛케이는 도쿄 연장(15:30 마감) 전 시간표였다. 코스피200 야간선물은 06:00 마감인데 05:00 에 꺼졌다.
계약(시간표 근거는 2026-12-09 화면 원천 5분·1분봉 실측, modules/market.py ET_WEEKLY_SESSIONS 주석):
 ① 밀: ET 08:45~09:30·14:20~20:00 닫힘, 일요일 20:00 개장
 ② 미국채 현물: ET 17:30~19:00 닫힘, 금 17:30 마감, 일 19:00 개장
 ③ 달러인덱스: ET 18:05~19:45 닫힘(17시대는 열림), CME 휴장일 닫힘
 ④ 원달러: 매일 휴식 없음, 금 17:30 마감·일 19:00 개장, 미국 휴일에도 열림
 ⑤ VIX: ET 03:15~16:15, 반일장 13:15 마감 / 나스닥 등은 정규장만
 ⑥ 아시아 점심 휴장 닫힘, 닛케이 15:30 까지, 홍콩 12-24·12-31 오전장만
 ⑦ 런던 12-24·12-31 12:30, 파리 14:05 마감(Xetra 달력의 휴장을 따르지 않는다)
 ⑧ 코스피200 야간선물 06:00 마감, KRX 지수는 수능일 10:00~16:30
"""
from datetime import datetime

import pytest

import api
from modules import market

pytestmark = pytest.mark.real_us_session


def _et(monkeypatch, et, holiday=False):
    monkeypatch.setattr(api, "now_us_eastern", lambda: et)
    monkeypatch.setattr(api, "is_exchange_holiday", lambda *a, **k: holiday)


def _kst(monkeypatch, kst_str):
    from datetime import datetime as real_dt
    fixed = real_dt.strptime(kst_str, "%Y-%m-%d %H:%M")

    class _DT(real_dt):
        @classmethod
        def now(cls, tz=None):
            return fixed if tz is None else real_dt.now(tz)

    monkeypatch.setattr(market, "datetime", _DT)


@pytest.mark.parametrize("name,et,expected", [
    # ① 밀(화 12-08, 일 12-13)
    ("밀", datetime(2026, 12, 8, 8, 44), True),
    ("밀", datetime(2026, 12, 8, 8, 45), False),
    ("밀", datetime(2026, 12, 8, 9, 30), True),
    ("밀", datetime(2026, 12, 8, 14, 19), True),
    ("밀", datetime(2026, 12, 8, 14, 20), False),
    ("밀", datetime(2026, 12, 8, 19, 59), False),
    ("밀", datetime(2026, 12, 8, 20, 0), True),
    ("밀", datetime(2026, 12, 13, 18, 30), False),     # 일요일 — 금은 열렸어도 밀은 20시
    ("밀", datetime(2026, 12, 13, 20, 0), True),
    # ② 미국채
    ("미국채 2년물 금리", datetime(2026, 12, 8, 18, 59), False),
    ("미국채 2년물 금리", datetime(2026, 12, 8, 19, 0), True),
    ("미국채 30년물 금리", datetime(2026, 12, 11, 17, 25), True),   # 금요일은 17:30 까지
    ("미국채 30년물 금리", datetime(2026, 12, 11, 17, 30), False),
    ("미국채 5년물 금리", datetime(2026, 12, 13, 18, 30), False),   # 일 19시 전
    # ③ 달러인덱스
    ("달러인덱스", datetime(2026, 12, 8, 17, 30), True),
    ("달러인덱스", datetime(2026, 12, 8, 18, 5), False),
    ("달러인덱스", datetime(2026, 12, 8, 19, 45), True),
    ("달러인덱스", datetime(2026, 12, 13, 17, 59), False),
    ("달러인덱스", datetime(2026, 12, 13, 18, 0), True),
    # ④ 원달러
    ("달러환율", datetime(2026, 12, 8, 18, 30), True),
    ("달러환율", datetime(2026, 12, 11, 17, 29), True),
    ("달러환율", datetime(2026, 12, 11, 17, 30), False),
    ("달러환율", datetime(2026, 12, 13, 18, 59), False),
    ("달러환율", datetime(2026, 12, 13, 19, 0), True),
    # CME 23시간(종전 그대로)
    ("금", datetime(2026, 12, 8, 17, 0), False),
    ("금", datetime(2026, 12, 8, 18, 0), True),
    ("브랜트유", datetime(2026, 12, 8, 3, 0), True),
])
def test_해외_선물_금리_FX_시간표(monkeypatch, name, et, expected):
    _et(monkeypatch, et)
    assert market.is_market_open_for_index(name) is expected


def test_달러인덱스는_CME_휴장일에_닫히고_원달러는_열린다(monkeypatch):
    _et(monkeypatch, datetime(2026, 11, 26, 10, 0), holiday=True)   # 추수감사절
    assert market.is_market_open_for_index("달러인덱스") is False
    assert market.is_market_open_for_index("달러환율") is True


@pytest.mark.parametrize("name,et,expected", [
    ("VIX (변동성)", datetime(2026, 12, 9, 3, 14), False),
    ("VIX (변동성)", datetime(2026, 12, 9, 3, 15), True),
    ("VIX (변동성)", datetime(2026, 12, 9, 9, 20), True),
    ("VIX (변동성)", datetime(2026, 12, 9, 16, 14), True),
    ("VIX (변동성)", datetime(2026, 12, 9, 16, 15), False),
    ("VIX (변동성)", datetime(2026, 12, 24, 13, 14), True),     # 반일장
    ("VIX (변동성)", datetime(2026, 12, 24, 13, 15), False),
    ("VIX (변동성)", datetime(2026, 12, 12, 10, 0), False),     # 토요일
    ("나스닥", datetime(2026, 12, 9, 6, 12), False),            # 23시간 거래 시간대여도 지수는 정규장만
    ("SOX (반도체)", datetime(2026, 12, 9, 9, 30), True),
])
def test_VIX_는_정규장_밖에도_켜진다(monkeypatch, name, et, expected):
    _et(monkeypatch, et)
    monkeypatch.setattr(api, "is_us_holiday_on",
                        lambda d: datetime.strptime(d, "%Y%m%d").weekday() > 4)
    assert market.is_market_open_for_index(name) is expected


@pytest.mark.parametrize("name,kst,expected", [
    ("Japan - 닛케이", "2026-12-09 11:30", True),
    ("Japan - 닛케이", "2026-12-09 12:00", False),     # 점심 휴장
    ("Japan - 닛케이", "2026-12-09 12:30", True),
    ("Japan - 닛케이", "2026-12-09 15:20", True),      # 2024-11 연장분
    ("Japan - 닛케이", "2026-12-09 15:31", False),
    ("Hong Kong - 항셍", "2026-12-09 13:30", False),
    ("Hong Kong - 항셍", "2026-12-09 17:05", True),    # 종가 단일가(16:10 HKT)까지
    ("Hong Kong - 항셍", "2026-12-24 12:00", True),    # 반일장 오전
    ("Hong Kong - 항셍", "2026-12-24 15:00", False),   # 반일장 오후 없음
    ("China - 상해종합", "2026-12-09 13:00", False),
    ("China - 상해종합", "2026-12-09 14:00", True),
    ("Taiwan - 대만가권", "2026-12-09 12:00", True),   # 점심 휴장 없음
])
def test_아시아_점심_휴장과_반일장(monkeypatch, name, kst, expected):
    _kst(monkeypatch, kst)
    monkeypatch.setattr(api, "is_exchange_holiday", lambda *a, **k: False)
    assert market.is_market_open_for_index(name) is expected


@pytest.mark.parametrize("name,local,expected", [
    ("UK - FTSE 100", datetime(2026, 12, 24, 12, 29), True),
    ("UK - FTSE 100", datetime(2026, 12, 24, 12, 30), False),
    ("France - CAC 40", datetime(2026, 12, 31, 14, 4), True),   # Xetra 달력은 휴장이어도 파리는 연다
    ("France - CAC 40", datetime(2026, 12, 31, 14, 5), False),
    ("Germany - DAX 40", datetime(2026, 12, 31, 10, 0), False),  # Xetra 휴장
])
def test_유럽_연말_단축장(monkeypatch, name, local, expected):
    monkeypatch.setattr(api, "now_europe_london", lambda: local)
    monkeypatch.setattr(api, "now_europe_central", lambda: local)
    assert market.is_market_open_for_index(name) is expected


@pytest.mark.parametrize("kst,expected", [
    ("2026-12-09 05:30", True),     # 화요일 야간장(06:00 마감)
    ("2026-12-09 06:00", False),
    ("2026-12-09 08:45", True),
])
def test_코스피200_야간선물_06시_마감(monkeypatch, kst, expected):
    _kst(monkeypatch, kst)
    monkeypatch.setattr(api, "is_holiday_on", lambda d: False)
    assert market.is_market_open_for_index("코스피200선물") is expected


@pytest.mark.parametrize("kst,expected", [
    ("2026-11-19 09:30", False),    # 수능일 — 10:00 개장
    ("2026-11-19 10:00", True),
    ("2026-11-19 16:30", True),     # 16:30 마감
    ("2026-11-19 16:31", False),
    ("2026-12-09 09:00", True),     # 보통날
    ("2026-12-09 15:31", False),
])
def test_KRX_지수는_수능일_시간표를_따른다(monkeypatch, kst, expected):
    _kst(monkeypatch, kst)
    monkeypatch.setattr(api, "is_holiday_today", lambda: False)
    monkeypatch.setattr(api, "is_holiday_on", lambda d: False)
    import api.sessions as sessions
    monkeypatch.setattr(sessions, "_SHIFT_CACHE", {})
    monkeypatch.setattr(sessions, "_known_shift_table", lambda: {"20261119": (60, 60)})
    assert market.is_market_open_for_index("코스피") is expected
