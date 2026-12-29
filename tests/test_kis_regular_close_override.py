"""KIS 일봉의 '오늘' 봉 종가는 16:00~새벽 배치 사이에 애프터 최종가(임시값)다 — 정규장 종가로 되돌린다.

[실측 2026-09-14~15 삼성전자] 15:30 단일가 249,000 / 저녁 KIS 일봉 248,500 / 다음날 07:13 KIS 일봉·기준가
249,000. 저녁에 받은 봉을 캐시에 굳히면 지표·화면이 밤새 틀린다(어제 화면 249,500 = 16:1x 애프터 체결가).
"""
from datetime import datetime
from unittest.mock import patch

import api
import config
from api import chart_cache, charts


def _minute_rows():
    return {'rt_cd': '0', 'output2': [
        {'stck_bsop_date': '20260914', 'stck_cntg_hour': '153000', 'stck_prpr': '249000'},
        {'stck_bsop_date': '20260914', 'stck_cntg_hour': '151900', 'stck_prpr': '249500'},
    ]}


def test_regular_close_is_the_1530_bar_and_cached():
    charts._KIS_REGULAR_CLOSE_CACHE.clear()
    with patch.object(api, 'call_api', return_value=_minute_rows()) as m:
        assert charts.kis_regular_close('005930', '20260914') == 249000.0
        assert charts.kis_regular_close('005930', '20260914') == 249000.0
    assert m.call_count == 1, "종목·일자당 한 번이면 충분하다"
    assert m.call_args.kwargs.get('tr_id') == 'FHKST03010230'


def test_regular_close_skips_after_market_rows_and_failure_is_none():
    charts._KIS_REGULAR_CLOSE_CACHE.clear()
    rows = {'rt_cd': '0', 'output2': [
        {'stck_bsop_date': '20260914', 'stck_cntg_hour': '160500', 'stck_prpr': '249500'},   # 애프터 봉이 섞여 와도
        {'stck_bsop_date': '20260914', 'stck_cntg_hour': '153000', 'stck_prpr': '249000'},
    ]}
    with patch.object(api, 'call_api', return_value=rows):
        assert charts.kis_regular_close('005930', '20260914') == 249000.0
    charts._KIS_REGULAR_CLOSE_CACHE.clear()
    today = datetime.now().strftime('%Y%m%d')
    for day in ('20260914', today):
        with patch.object(api, 'call_api', return_value={'rt_cd': '1', 'msg1': 'x'}):
            assert charts.kis_regular_close('005930', day) is None, "조회 실패는 '15:30 체결 없음'(0.0)이 아니다"
        with patch.object(api, 'call_api', side_effect=RuntimeError('net')):
            assert charts.kis_regular_close('005930', day) is None


def test_missing_1530_bar_is_not_replaced_by_last_regular_bar():
    """[실측 2026-09-16 15:38] 15:30 봉은 늦게 실린다 — 15:19 봉(253,250)을 종가로 쓰면 틀린다(단일가 253,500).
    과거 날짜는 0(모름), 오늘이면 시간대별체결의 15:30:xx 체결로 메운다."""
    from datetime import datetime as _dt
    charts._KIS_REGULAR_CLOSE_CACHE.clear()
    minute_rows = {'rt_cd': '0', 'output2': [
        {'stck_bsop_date': '20260916', 'stck_cntg_hour': '151900', 'stck_prpr': '253250'},
    ]}
    with patch.object(api, 'call_api', return_value=minute_rows):
        assert charts.kis_regular_close('005930', '20260912') == 0.0, "과거 날짜에 15:30 봉이 없으면 모른다"
    charts._KIS_REGULAR_CLOSE_CACHE.clear()
    today = _dt.now().strftime('%Y%m%d')
    def fake_call(url, *a, **k):
        if 'itemconclusion' in url:
            return {'rt_cd': '0', 'output2': [
                {'stck_cntg_hour': '153028', 'stck_prpr': '253500'},
                {'stck_cntg_hour': '151959', 'stck_prpr': '253250'},
            ]}
        return {'rt_cd': '0', 'output2': [{'stck_bsop_date': today, 'stck_cntg_hour': '151900', 'stck_prpr': '253250'}]}
    with patch.object(api, 'call_api', side_effect=fake_call):
        assert charts.kis_regular_close('005930', today) == 253500.0
    charts._KIS_REGULAR_CLOSE_CACHE.clear()
    def no_auction(url, *a, **k):
        if 'itemconclusion' in url:
            return {'rt_cd': '0', 'output2': [{'stck_cntg_hour': '151959', 'stck_prpr': '253250'}]}
        return {'rt_cd': '0', 'output2': [{'stck_bsop_date': today, 'stck_cntg_hour': '151900', 'stck_prpr': '253250'}]}
    with patch.object(api, 'call_api', side_effect=no_auction):
        assert charts.kis_regular_close('005930', today) == 0.0, "종가 단일가 체결이 아직 없으면 모른다"


def test_provisional_window_is_after_1600_same_day():
    with patch.object(api, '_nxt_quote_phase', lambda: 'krx_after'), \
            patch.object(charts, 'datetime') as dt:
        dt.now.return_value.strftime.return_value = "1630"
        assert charts._kis_daily_close_is_provisional() is True
    with patch.object(api, '_nxt_quote_phase', lambda: 'break'), \
            patch.object(charts, 'datetime') as dt:
        dt.now.return_value.strftime.return_value = "1545"
        assert charts._kis_daily_close_is_provisional() is False, "휴게엔 애프터 체결이 없어 그대로 정규장 종가"
    with patch.object(api, '_nxt_quote_phase', lambda: 'skip'), \
            patch.object(charts, 'datetime') as dt:
        dt.now.return_value.strftime.return_value = "1400"
        assert charts._kis_daily_close_is_provisional() is False


def test_weekly_this_week_bar_close_is_restored_in_provisional_window():
    """[2026-09-16] 주봉의 이번 주 봉 종가 = 오늘 종가라 같은 저녁 임시값 문제가 있다."""
    from datetime import datetime as _dt
    charts._KIS_REGULAR_CLOSE_CACHE.clear()
    now = _dt(2026, 9, 16, 18, 0)               # 수요일 저녁(애프터)
    weekly = {'rt_cd': '0', 'output2': [
        {'stck_bsop_date': '20260914', 'stck_clpr': '251000', 'stck_oprc': '249000', 'stck_hgpr': '255000', 'stck_lwpr': '247000', 'acml_vol': '30000000'},
        {'stck_bsop_date': '20260907', 'stck_clpr': '259500', 'stck_oprc': '260000', 'stck_hgpr': '270000', 'stck_lwpr': '255000', 'acml_vol': '60000000'},
    ]}
    def fake_call(url, *a, **k):
        if 'time-dailychartprice' in url:
            return {'rt_cd': '0', 'output2': [{'stck_bsop_date': '20260916', 'stck_cntg_hour': '153000', 'stck_prpr': '252000'}]}
        return weekly
    class _Now(_dt):
        @classmethod
        def now(cls, tz=None): return now
    with patch.object(api, 'call_api', side_effect=fake_call), \
            patch.object(charts, 'datetime', _Now), \
            patch.object(api, '_nxt_quote_phase', lambda: 'krx_after'):
        df = charts._fetch_kis_weekly_domestic('005930')
    assert float(df.iloc[-1]['close']) == 252000.0, "이번 주 봉은 오늘 15:30 종가로"
    assert float(df.iloc[-2]['close']) == 259500.0, "지난주 봉은 그대로"


_REFUSED = {'rt_cd': '1', 'msg_cd': 'EGW00201', 'msg1': '초당 거래건수를 초과하였습니다.'}


def _daily_chart(minute, auction, monkeypatch):
    """저녁(애프터 임시 종가 315,500)에 받은 오늘 일봉. minute·auction 은 종가를 되돌리는 두 조회의 응답."""
    today = datetime.now().strftime('%Y%m%d')
    daily = {'rt_cd': '0', 'output2': [
        {'stck_bsop_date': d, 'stck_clpr': '315500', 'stck_oprc': '320000', 'stck_hgpr': '322000',
         'stck_lwpr': '314000', 'acml_vol': '1000'} for d in (today, '20260904')]}
    calls = []

    def fake_call(url, *a, **k):
        if 'time-dailychartprice' in url or 'itemconclusion' in url:
            calls.append(k)
            return auction if 'itemconclusion' in url else minute
        return daily

    monkeypatch.setattr(config.session, 'is_toss', False, raising=False)
    monkeypatch.setattr(chart_cache, '_CHART_CACHE', {})
    charts._KIS_REGULAR_CLOSE_CACHE.clear()
    with patch.object(api, 'call_api', side_effect=fake_call), \
            patch.object(charts, '_kis_daily_close_is_provisional', lambda: True), \
            patch.object(chart_cache, '_chart_disk_get', return_value=None), \
            patch.object(chart_cache, '_chart_disk_set') as disk_set, \
            patch.object(api, 'is_holiday_today', return_value=False):
        df = charts.get_chart_data('005380', is_overseas=False, realtime=False)
    return float(df.iloc[-1]['close']), bool(chart_cache._CHART_CACHE), disk_set.call_count, calls


def test_정규장_종가를_못_받은_일봉은_캐시에_굳지_않는다(monkeypatch):
    """[2026-12-29] 두 조회가 모두 초당 한도로 거부되면 애프터 가격이 오늘 종가로 6시간 캐시와 디스크에 굳었다."""
    close, in_memory, on_disk, calls = _daily_chart(_REFUSED, _REFUSED, monkeypatch)
    assert close == 315500.0, "이번 호출에는 받은 봉을 그대로 준다"
    assert not in_memory and on_disk == 0, "애프터 임시 종가가 캐시에 들어갔다"
    assert len(calls) == 2 and all(k.get('retries') == 2 for k in calls), "한 번 거부됐다고 포기하지 않는다"


def test_분봉이_거부돼도_체결에서_종가를_찾으면_캐시한다(monkeypatch):
    auction = {'rt_cd': '0', 'output2': [{'stck_cntg_hour': '153018', 'stck_prpr': '318000'}]}
    close, in_memory, on_disk, _ = _daily_chart(_REFUSED, auction, monkeypatch)
    assert close == 318000.0 and in_memory and on_disk == 1


def test_15시30분_체결이_원래_없는_종목은_캐시한다(monkeypatch):
    """실패가 아니라 '없음'이다 — 캐시하지 않으면 저녁 내내 부를 때마다 일봉을 통째로 다시 받는다."""
    none = {'rt_cd': '0', 'output2': []}
    close, in_memory, on_disk, _ = _daily_chart(none, none, monkeypatch)
    assert close == 315500.0 and in_memory and on_disk == 1
