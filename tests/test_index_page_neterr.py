"""지수 일봉 페이지 조회가 연결 한 번 끊긴 것으로 반쪽이 되지 않는가 (2026-12-21 로그).

[무엇이 있었나] 코스피(0001) 일봉 둘째 페이지에서 서버가 유휴 연결을 끊었다
(RemoteDisconnected). 페이지 호출은 retries=0 이라 call_api 가 곧바로 NETERR 를 돌려줬고,
페이지 루프는 EGW00201 만 다시 묻고 그 밖은 전부 끊어서 150봉 반쪽이 됐다. 반쪽 표시 덕에
캐시에 굳지는 않았지만, 다시 보내면 성공하는 끊김(http._CONNECTION_DROP_MARKS)에 원천을 버렸다.

진짜 장애(서버 무응답)면 타임아웃이 쌓여 화면이 멈추므로 NETERR 재시도는 2번까지만 한다.
"""
from datetime import datetime, timedelta

import pytest

import api
import config


def _page(offset):
    """2026-12-18 에서 offset 일 앞부터 거꾸로 100봉짜리 한 페이지(페이지마다 겹치지 않게)."""
    base = datetime(2026, 12, 18) - timedelta(days=offset)
    return {'rt_cd': '0', 'output2': [
        {'stck_bsop_date': (base - timedelta(days=i)).strftime("%Y%m%d"),
         'bstp_nmix_prpr': '2500', 'bstp_nmix_oprc': '2500',
         'bstp_nmix_hgpr': '2500', 'bstp_nmix_lwpr': '2500', 'acml_vol': '1000'}
        for i in range(100)]}


_NETERR = {'rt_cd': '9999', 'msg_cd': 'NETERR', 'msg1': '네트워크 연결 실패: RemoteDisconnected'}


@pytest.fixture
def fetch(monkeypatch):
    monkeypatch.setattr(config.session, 'is_toss', False, raising=False)
    monkeypatch.setattr(api, '_before_krx_regular_open', lambda: False)
    monkeypatch.setattr(api, 'chart_overlay_enabled', lambda is_overseas=False: False)
    monkeypatch.setattr(api, 'is_holiday_today', lambda *a, **k: False)
    monkeypatch.setattr('time.sleep', lambda s: None)
    api.clear_chart_cache()

    def _run(seq):
        calls = []

        def fake_call_api(*a, **k):
            if k.get('tr_id') != 'FHKUP03500100':     # 휴장일 조회 등은 페이지 순서에 끼지 않게
                return {'rt_cd': '1', 'msg_cd': 'X', 'msg1': '테스트 밖 호출'}
            calls.append(k.get('params'))
            return seq[min(len(calls) - 1, len(seq) - 1)]

        monkeypatch.setattr(api, 'call_api', fake_call_api)
        df = api.get_domestic_index_chart('0001')
        api.clear_chart_cache()
        return df, calls

    yield _run
    api.clear_chart_cache()


@pytest.mark.real_index_chart
def test_연결이_한_번_끊겨도_같은_페이지를_다시_받아_300봉을_채운다(fetch):
    df, calls = fetch([_page(0), _NETERR, _page(100), _page(200)])

    assert len(df) == 300, "끊긴 페이지를 다시 받지 않아 반쪽이 됐다"
    assert not df.attrs.get('partial')
    # 끊긴 뒤 다시 묻는 페이지는 끊기기 전과 같은 구간이어야 한다(건너뛰면 봉이 빈다)
    assert calls[2]['FID_INPUT_DATE_2'] == calls[1]['FID_INPUT_DATE_2']


@pytest.mark.real_index_chart
def test_끊김이_이어지면_두_번만_다시_묻고_반쪽으로_돌려준다(fetch):
    df, calls = fetch([_page(0), _NETERR, _NETERR, _NETERR, _page(100)])

    assert len(calls) == 4, "NETERR 재시도는 2번까지 — 진짜 장애에서 타임아웃을 쌓지 않는다"
    assert len(df) == 100
    assert df.attrs.get('partial') is True, "반쪽 표시가 없으면 캐시에 굳는다"
