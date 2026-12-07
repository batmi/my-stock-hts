"""한국투자증권이 지금 미국 주식 주문을 받는가 — api.us_order_accepted.

[배경 · 2026-12-07] 거래소 세션(us_session_phase)과 한투 접수 시간이 다르다. 한투 API 포털 FAQ
'미국주식 API 지원 거래시간'(2026-04-15):
  프리 18:00~23:30(서머타임 17:00~22:30) · 정규 23:30~06:00(22:30~05:00)
  애프터 06:00~07:00(05:00~07:00), 연장 신청 계좌만 07:00~09:00
  주간거래 10:00~18:00(10:00~17:00)
  반일장 애프터 03:00~05:00(02:00~04:00) = ET 13:00~15:00
거래소 애프터는 ET 20:00 까지라 세션 판정은 KST 07~10시를 'after'(여름 09~10시는 'day')로 본다.
그 시간에 해외 예약이 발동하면 거부되어 FAILED 로 소진됐다.
"""
from datetime import datetime
from unittest.mock import patch

import pytest

import api
import config

_REGULAR_DAY_ET = datetime(2026, 12, 8, 17, 30)    # 화요일 — 반일장 아님
_EARLY_DAY_ET = datetime(2026, 12, 24, 14, 59)     # 크리스마스 이브 반일장


def _accepted(phase, kst_hm, toss=False, et=_REGULAR_DAY_ET, after_end=None):
    now = datetime(2026, 12, 8, int(kst_hm[:2]), int(kst_hm[2:]))
    with patch.object(config.session, 'is_toss', toss), \
         patch('api.now_us_eastern', return_value=et), \
         patch.object(config, 'KIS_US_AFTER_END_KST', after_end or "0700"):
        return api.us_order_accepted(phase, now)


@pytest.mark.parametrize("phase,kst,expected", [
    ("pre", "1800", True), ("pre", "2329", True),
    ("regular", "2330", True), ("regular", "0559", True),
    ("after", "0600", True), ("after", "0659", True),
    ("after", "0700", False), ("after", "0959", False),   # 애프터 종료 ~ 주간거래 전 공백
    ("day", "0900", False), ("day", "0959", False),       # 여름 ET 20:00~21:00 = KST 09~10시
    ("day", "1000", True), ("day", "1759", True),
    ("closed", "1200", False),
])
def test_kis_acceptance_by_phase_and_korean_time(phase, kst, expected):
    assert _accepted(phase, kst) is expected


def test_after_market_extension_account_accepts_until_0900():
    """연장 신청 계좌(config.KIS_US_AFTER_END_KST="0900")는 07:00~09:00 도 받는다."""
    assert _accepted("after", "0830", after_end="0900") is True
    assert _accepted("after", "0900", after_end="0900") is False


@pytest.mark.parametrize("et_hm,expected", [("1459", True), ("1500", False), ("1600", False)])
def test_early_close_day_after_market_ends_at_et_1500(et_hm, expected):
    """반일장 애프터는 ET 15:00 종료 — KST 05:00(겨울)이라 '07:00 전'이어도 받지 않는다."""
    et = _EARLY_DAY_ET.replace(hour=int(et_hm[:2]), minute=int(et_hm[2:]))
    assert _accepted("after", "0500", et=et) is expected


@pytest.mark.parametrize("phase,kst", [("after", "0800"), ("day", "0930")])
def test_toss_is_not_bound_by_kis_hours(phase, kst):
    assert _accepted(phase, kst, toss=True) is True


def test_closed_is_closed_for_toss_too():
    assert _accepted("closed", "1200", toss=True) is False


def test_phase_is_looked_up_when_not_given():
    with patch('api.sessions.us_session_phase', return_value='closed') as ph:
        assert api.us_order_accepted(now=datetime(2026, 12, 8, 12, 0)) is False
    ph.assert_called_once()
