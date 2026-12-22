"""트레이딩뷰가 스캐너 요청을 403 으로 거부하면 한 번만 묻고, 화면에는 한 줄로 알린다.

[배경 · 2026-12-22] 메뉴 6-2 '전체 프리셋 순차 스캔'이 거부된 뒤에도 9번을 더 물었고, 그때마다
CloudFront 오류 페이지(HTML) 전문을 화면에 찍었다.
"""
import re
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
import requests

from core import tv_scanner
from modules import telegram_bot as tb
from modules import theme_analysis as ta

ROOT = Path(__file__).resolve().parent.parent


def _http_error(status):
    res = requests.Response()
    res.status_code = status
    return requests.HTTPError(f"{status} Client Error\n Body: <!DOCTYPE HTML><H1>ERROR</H1>", response=res)


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.setattr(tv_scanner, '_blocked_until', 0.0)


def test_거부된_뒤에는_묻지_않고_시간이_지나면_다시_묻는다(monkeypatch):
    call = MagicMock(side_effect=_http_error(403))
    for _ in range(3):
        with pytest.raises(tv_scanner.ScannerBlocked):
            tv_scanner.fetch(call)
    assert call.call_count == 1

    later = tv_scanner._blocked_until + 1
    monkeypatch.setattr(tv_scanner.time, 'time', lambda: later)
    assert tv_scanner.fetch(lambda: "정상") == "정상"


@pytest.mark.parametrize("error", [_http_error(502), requests.ReadTimeout("timed out")])
def test_403이_아닌_실패는_그대로_올리고_막지_않는다(error):
    with pytest.raises(type(error)):
        tv_scanner.fetch(MagicMock(side_effect=error))
    assert tv_scanner.fetch(lambda: 1) == 1


def _query(side_effect):
    q = MagicMock()
    q.get_scanner_data.side_effect = side_effect
    return q


def _run_menu(q, answers):
    printed = []
    with patch.object(ta, 'build_screener_query', return_value=(q, None)), \
         patch('modules.theme_analysis.utils.show_menu', side_effect=["1", "0"]), \
         patch('config.console.print', side_effect=lambda *a, **k: printed.append(str(a[0]) if a else "")), \
         patch('rich.prompt.Prompt.ask', side_effect=answers):
        ta._run_tradingview_screener()
    return "\n".join(printed)


def test_메뉴_전체_스캔은_첫_거부에서_멈추고_한_줄로_알린다():
    q = _query(_http_error(403))
    out = _run_menu(q, [])                  # 결과가 없으니 상세 분석도 묻지 않는다
    assert q.get_scanner_data.call_count == 1
    assert out.count("거부했습니다") == 1
    assert "DOCTYPE" not in out
    assert "조건에 맞는 종목이 없습니다" not in out


def test_메뉴는_다른_오류의_HTML_본문도_찍지_않는다():
    q = _query(_http_error(502))
    out = _run_menu(q, ["n"])
    assert q.get_scanner_data.call_count == 10, "프리셋 하나의 실패로 나머지를 취소하면 안 된다"
    assert "502 Client Error" in out and "DOCTYPE" not in out


def _run_telegram(q):
    bot = MagicMock()
    with patch.object(tb.theme_analysis, 'build_screener_query', return_value=(q, None)):
        tb.TelegramCommander._execute_scan(bot, ["k"])
    return q, bot._send_reply.call_args[0][0]


def test_텔레그램_스캔도_첫_거부에서_멈춘다():
    q, reply = _run_telegram(_query(_http_error(403)))
    assert q.get_scanner_data.call_count == 1
    assert "거부했습니다" in reply and "종목 없음" not in reply


def test_거부된_적이_있어도_운용자가_고르면_다시_묻는다(monkeypatch):
    """2026-12-22 21:24 에 거부된 기억이, 서버가 풀린 21:31 에도 메뉴를 막고 있었다."""
    ok = lambda: (0, pd.DataFrame())
    monkeypatch.setattr(tv_scanner, '_blocked_until', tv_scanner.time.time() + 600)
    q = _query(ok)
    out = _run_menu(q, ["n"])
    assert q.get_scanner_data.call_count == 10 and "거부했습니다" not in out
    # 한 번 성공하면 시세 조회처럼 스스로 도는 자리도 바로 풀린다
    assert tv_scanner.fetch(lambda: "정상") == "정상"

    monkeypatch.setattr(tv_scanner, '_blocked_until', tv_scanner.time.time() + 600)
    q, reply = _run_telegram(_query(ok))
    assert q.get_scanner_data.call_count > 0 and "거부했습니다" not in reply


def test_텔레그램은_조회_실패를_종목_없음으로_적지_않는다():
    _, reply = _run_telegram(_query(_http_error(502)))
    assert "종목 없음" not in reply and "조회하지 못했습니다" in reply
    _, reply = _run_telegram(_query(lambda: (0, pd.DataFrame())))
    assert "종목 없음" in reply


def test_스캐너는_모두_한_곳을_거쳐_부른다():
    """직접 부르는 자리가 생기면 거부된 뒤에도 그 자리는 계속 묻는다."""
    bad = []
    for d in ("api", "core", "modules"):
        for p in (ROOT / d).rglob("*.py"):
            for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
                code = line.split("#")[0]
                if re.search(r"get_scanner_data\(\)|\.get_tickers\(", code) and "tv_scanner.fetch" not in code:
                    bad.append(f"{p.relative_to(ROOT)}:{i}")
    assert not bad, bad


def test_사라진_패키지를_설치_목록에_두지_않는다():
    """pip 는 하나만 못 찾아도 전부 설치하지 않고, run.sh 는 그때 기동을 멈춘다."""
    lines = [l.split("#")[0].lower() for l in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()]
    assert not [l for l in lines if "tradingview" in l or "tvdatafeed" in l]
