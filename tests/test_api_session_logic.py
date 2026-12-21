import pytest
from unittest.mock import patch, MagicMock
import api
import config
import requests

def test_throttled_session_logging():
    """ThrottledSession 로깅 및 에러 처리 테스트"""
    session = api.ThrottledSession()
    config.SCREEN_DEBUG_LEVEL = "DEBUG"
    
    with patch('requests.Session.request') as mock_request:
        # 1. Normal response
        mock_request.return_value = MagicMock(status_code=200, json=lambda: {'rt_cd': '0'})
        session.request('GET', 'http://test.com')
        
        # 2. Error response (500)
        mock_request.return_value = MagicMock(status_code=500, text="Server Error")
        try:
            session.request('GET', 'http://test.com', retries=0)
        except: pass
        
        # 3. API Error (rt_cd != 0)
        mock_request.return_value = MagicMock(status_code=200, json=lambda: {'rt_cd': '1', 'msg1': 'Error'})
        try:
            session.request('GET', 'http://test.com', retries=0)
        except: pass

    config.SCREEN_DEBUG_LEVEL = "OFF"

def test_최종_실패_로그에_TR_을_붙인다(caplog):
    """[2026-12-21] 초당 한도 거부는 사유에 URL 이 없어 어느 조회가 실패했는지 가릴 수 없었다.
    'API 요청 최종 실패' 문구는 tools/pi_weekly_check 가 세므로 그대로 남아야 한다."""
    session = api.ThrottledSession()
    with patch('requests.Session.request', side_effect=requests.exceptions.ConnectionError("boom")), \
         caplog.at_level("ERROR"):
        with pytest.raises(requests.exceptions.ConnectionError):
            session.request('GET', 'http://test.com', headers={'tr_id': 'FHKST03010230'}, retries=0)
    lines = [r.getMessage() for r in caplog.records if "최종 실패" in r.getMessage()]
    assert lines and "API 요청 최종 실패 [TR FHKST03010230]. 사유:" in lines[-1]
