"""[6-9] 투자자 순매수 · 섹터 순위 화면(토스 1.2.28) — 무엇을 보여 주고 무엇을 '모른다'고 말하는가.

[여기서 고정하는 것]
  ① 투자자마다 기준 시각(rankedAt)이 다르다 — 표마다 적는다. 개인은 장 마감 전 직전 영업일 값이다.
  ② 응답을 해석하지 못하면 '순위 없음'이 아니라 '받지 못했다'고 말한다([[unknown-vs-empty]]).
  ③ 표 폭은 2-1 종목 시세 표(135열)보다 좁다([[terminal-table-width]]) — 금액이 '…'로 잘리면 표가 쓸모없다.
  ④ 토스 모드가 아니면 메뉴는 회색(선택 불가)이다([[menu-disabled-greyed]]).
  ⑤ 섹터 순위: 한투판처럼 네 기간 등락률과 코스피·코스닥 지수 기준 줄을 한 표에 둔다.
"""
import io
import os
import re
import sys
from unittest.mock import patch

import pandas as pd
import pytest
from rich.console import Console

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import api  # noqa: E402
import config  # noqa: E402
from brokers import toss_api  # noqa: E402
from core.vivid_colors import VIVID_256  # noqa: E402
from modules.manage import toss_rankings as TR  # noqa: E402


def _ranking_payload():
    def blk(ts, buys, sells):
        return {"rankedAt": ts,
                "netBuyRankings": [{"rank": i + 1, "symbol": s, "currency": "KRW", "netBuyAmount": a}
                                   for i, (s, a) in enumerate(buys)],
                "netSellRankings": [{"rank": i + 1, "symbol": s, "currency": "KRW", "netSellAmount": a}
                                    for i, (s, a) in enumerate(sells)]}
    return {
        "foreigner": blk("2026-10-20T15:41:19+09:00",
                         [("005930", "386487682000"), ("402340", "43100000000")],
                         [("000660", "391201805000")]),
        "institution": {"rankedAt": None, "netBuyRankings": [], "netSellRankings": []},
        "individual": blk("2026-10-19T20:17:53+09:00", [("122630", "86500000000")],
                          [("005930", "120400000000")]),
    }


def _detail(sector_id, market="KR"):
    """섹터 상세 흉내 — 반도체는 네 기간 모두, 스마트폰 부품은 3개월 데이터가 없다."""
    vals = {"100": ("0.0181", "0.0412", "-0.0231", "0.1188"),
            "42": ("-0.0123", "0.0305", "0.0777", None)}[sector_id]
    return {"sectorId": sector_id, "performance": {"changeRates": [
        {"duration": d, "changeRate": v} for d, v in zip(("1d", "1w", "1mo", "3mo"), vals)]}}


def _index_chart(code):
    """지수 일봉 흉내(오래된 날 먼저) — 코스피는 하루 +0.5%, 코스닥은 하루 −0.2%."""
    g = {"0001": 0.005, "1001": -0.002}[code]
    return pd.DataFrame({"date": [f"D{i:03d}" for i in range(80)], "close": [100 * (1 + g) ** i for i in range(80)]})


def _market_trading(symbol, interval="1d", count=10, until=None):
    """시장 전체 매매대금 흉내(규격 1.2.32: 매수·매도 금액만 주고 순매수는 없다)."""
    def rec(date, *pairs):
        keys = ("individual", "foreigner", "institution")
        return {"date": date, "updatedAt": f"{date}T18:10:00+09:00",
                **{k: {"buyAmount": str(b), "sellAmount": str(s)} for k, (b, s) in zip(keys, pairs)}}
    scale = {"KOSPI": 10, "KOSDAQ": 1}[symbol]
    zero = rec("2026-06-12", (0, 0), (0, 0), (0, 0))              # 집계 전의 오늘
    return {"nextUntil": None, "records": [zero, rec(
        "2026-06-11", (520 * scale * 10**9, 535 * scale * 10**9), (380 * scale * 10**9, 360 * scale * 10**9),
        (210 * scale * 10**9, 218 * scale * 10**9))]}


@pytest.fixture(autouse=True)
def _sector_sources(monkeypatch):
    monkeypatch.setattr(toss_api, "get_sector", _detail, raising=False)
    monkeypatch.setattr(api, "get_domestic_index_chart", _index_chart)
    monkeypatch.setattr(toss_api, "get_market_indicator_investor_trading", _market_trading)


def _render(fn, *a, **k):
    con = Console(record=True, width=135, force_terminal=False, color_system=None)
    with patch.object(config, "console", con), \
         patch.object(TR, "_names", lambda syms: {"005930": "삼성전자", "000660": "SK하이닉스"}), \
         patch.object(TR, "_my_codes", lambda: ({"000660"}, {"005930"})):
        ok = fn(*a, **k)
    return ok, con.export_text()


def test_투자자마다_기준_시각을_적는다():
    with patch.object(toss_api, "get_investor_trading_rankings", return_value=_ranking_payload()):
        ok, text = _render(TR.show_investor_rankings)
    assert ok is True
    assert "외국인 · 기준 10-20 15:41" in text
    assert "개인 · 기준 10-19 20:17" in text, "개인은 장 마감 전이면 직전 영업일 값이다 — 날짜가 보여야 한다"
    assert "3,864.9억" in text and "삼성전자(005930)" in text
    assert "402340(402340)" not in text and "402340" in text, "이름을 모르면 코드만 찍는다"


def test_시장_전체_순매수는_매수에서_매도를_뺀_값이다(monkeypatch):
    with patch.object(toss_api, "get_investor_trading_rankings", return_value=_ranking_payload()):
        _, text = _render(TR.show_investor_rankings)
        rows = {n: next(ln for ln in text.splitlines() if n in ln and "█" in ln) for n in ("외국인", "기관", "개인")}
        assert text.count("전체 · 기준 06-11 18:10") == 2, "모두 0 인 오늘 기록은 건너뛴다"
        assert "2,000.0억" in rows["외국인"].split("외국인")[1] and "200.0억" in rows["외국인"].split("외국인")[2]
        assert "1,500.0억" in rows["개인"].split("개인")[0] and "800.0억" in rows["기관"].split("기관")[0]

        def fail(symbol, **k):
            raise toss_api.TossApiError("rate-limit-exceeded", "한도", 429)
        for broken in (fail, lambda symbol, **k: None, lambda symbol, **k: {"records": [{"individual": None}]}):
            monkeypatch.setattr(toss_api, "get_market_indicator_investor_trading", broken)
            ok, text = _render(TR.show_investor_rankings)
            assert ok is True and "코스피 전체: 투자자 합계를 받지 못했습니다" in text and "삼성전자(005930)" in text


def test_데이터를_못_주는_투자자는_없다고_말한다():
    with patch.object(toss_api, "get_investor_trading_rankings", return_value=_ranking_payload()):
        _, text = _render(TR.show_investor_rankings)
    assert "기관: 지금은 토스가 이 투자자 순위를 제공하지 않습니다" in text


def test_보유와_관심을_표시한다():
    with patch.object(toss_api, "get_investor_trading_rankings", return_value=_ranking_payload()):
        _, text = _render(TR.show_investor_rankings)
    line = next(ln for ln in text.splitlines() if "삼성전자(005930)" in ln and "3,864.9억" in ln)
    assert "보유" in line
    assert any("SK하이닉스(000660)" in ln and "관심" in ln for ln in text.splitlines())


def test_해석_못_한_응답은_순위_없음이_아니다():
    with patch.object(toss_api, "get_investor_trading_rankings", return_value=None):
        ok, text = _render(TR.show_investor_rankings)
    assert ok is False and "해석하지 못했습니다" in text
    with patch.object(toss_api, "get_investor_trading_rankings",
                      side_effect=toss_api.TossApiError("rate-limit-exceeded", "한도", 429)):
        ok, text = _render(TR.show_investor_rankings)
    assert ok is False and "받지 못했습니다" in text


def test_투자자_블록_형태가_어긋나면_그_투자자만_해석_불가로_말한다():
    """안쪽 형태가 어긋나도 예외로 올리지 않는다 — 올리면 메인 루프가 '시스템 오류' 텔레그램 경보를 낸다."""
    payload: dict = _ranking_payload()     # 어긋난 형태를 일부러 넣는다
    payload["foreigner"] = ["unexpected"]                                          # 블록이 dict 가 아님
    payload["institution"] = {"rankedAt": None, "netBuyRankings": "oops", "netSellRankings": []}  # 목록이 list 가 아님
    with patch.object(toss_api, "get_investor_trading_rankings", return_value=payload):
        ok, text = _render(TR.show_investor_rankings)
    assert ok is True
    assert "외국인: 응답을 해석하지 못했습니다" in text
    assert "기관: 응답을 해석하지 못했습니다" in text, "해석 불가를 '제공하지 않습니다'(빈 값)로 접지 않는다"
    assert "개인 · 기준 10-19 20:17" in text, "다른 투자자 표는 그대로 그린다"

    payload = _ranking_payload()
    payload["individual"]["netSellRankings"] = ["005930"]                           # 항목이 dict 가 아님
    with patch.object(toss_api, "get_investor_trading_rankings", return_value=payload):
        ok, text = _render(TR.show_investor_rankings)
    assert "개인: 응답을 해석하지 못했습니다" in text
    assert "외국인 · 기준 10-20 15:41" in text


def test_표는_135열을_넘지_않고_금액이_잘리지_않는다():
    with patch.object(toss_api, "get_investor_trading_rankings", return_value=_ranking_payload()):
        _, text = _render(TR.show_investor_rankings)
    assert max(len(ln) for ln in text.splitlines()) <= 135
    assert "…" not in text


def _sector_payload():
    return {"rankings": [
        {"rank": 1, "sectorId": "100", "name": "반도체", "changeRate": "0.0179",
         "tradingAmount": "2411000000000", "marketCapitalization": "612000000000000", "currency": "KRW"},
        {"rank": 2, "sectorId": "42", "name": "스마트폰 부품", "changeRate": "-0.0123",
         "tradingAmount": None, "marketCapitalization": "9800000000000", "currency": "KRW"},
    ]}


def _sectors():
    return {"sectors": [{"sectorId": "10", "name": "IT 하드웨어", "depth": 0, "parentSectorId": None},
                        {"sectorId": "100", "name": "반도체", "depth": 1, "parentSectorId": "10"},
                        {"sectorId": "42", "name": "스마트폰 부품", "depth": 1, "parentSectorId": "10"}]}


def test_섹터_순위는_분류와_모르는_거래대금을_구분해_보인다():
    with patch.object(toss_api, "get_sector_rankings", return_value=_sector_payload()) as m, \
         patch.object(toss_api, "get_sectors", return_value=_sectors()), \
         patch("modules.manage.toss_rankings.Prompt.ask", side_effect=["2", ""]):
        ok, text = _render(TR.show_sector_rankings)
    assert ok is True
    assert m.call_args[0] == ("TOP_GAINERS", "KR", "1w")
    assert "중 · IT 하드웨어" in text
    assert "+1.79%" in text and "-1.23%" in text
    row2 = next(ln for ln in text.splitlines() if "스마트폰 부품" in ln and "%" in ln)
    assert re.search(r"\s-\s+9\.80조", row2), f"모르는 거래대금을 0 으로 찍었다: {row2}"
    assert "2.41조" in text, "1조가 넘는 금액은 조 단위로 보인다"
    assert max(len(ln) for ln in text.splitlines()) <= 135


def test_섹터를_고르면_구성_종목을_시총순으로_보인다():
    stocks = {"stocks": [{"symbol": "005930", "name": "삼성전자", "volume": "18432100",
                          "tradingAmount": "1041436650000", "marketCapitalization": "388035900000000",
                          "currency": "KRW"}]}
    with patch.object(toss_api, "get_sector_rankings", return_value=_sector_payload()), \
         patch.object(toss_api, "get_sectors", return_value=_sectors()), \
         patch.object(toss_api, "get_sector_stocks", return_value=stocks) as m, \
         patch("modules.manage.toss_rankings.Prompt.ask", side_effect=["1", "9", "1"]):
        #  구성 종목 뒤에 번호를 또 물으면 side_effect 가 바닥나 StopIteration 으로 실패한다.
        ok, text = _render(TR.show_sector_rankings)
    assert ok is True, "구성 종목을 한 번 보여 주면 하위 메뉴로 돌아간다"
    assert m.call_count == 1
    assert m.call_args[0] == ("100", "KR")
    assert "표의 번호를 입력하세요" in text
    assert "반도체 구성 종목" in text and "388.04조" in text and "1.04조" in text
    assert "거래대금(당일)" in text, "열 제목이 '…'로 잘리지 않는다"


def test_구성_종목_이름이_null_이면_코드만_찍는다():
    stocks = {"stocks": [{"symbol": "402340", "name": None, "tradingAmount": None,
                          "marketCapitalization": "1000000000000", "currency": "KRW"}]}
    with patch.object(toss_api, "get_sector_rankings", return_value=_sector_payload()), \
         patch.object(toss_api, "get_sectors", return_value=_sectors()), \
         patch.object(toss_api, "get_sector_stocks", return_value=stocks), \
         patch("modules.manage.toss_rankings.Prompt.ask", side_effect=["1", "1"]):
        ok, text = _render(TR.show_sector_rankings)
    assert ok is True
    assert "None" not in text, "이름이 null 이면 'None(코드)'가 아니라 코드만 찍는다"
    assert "402340(402340)" not in text and "402340" in text


def test_섹터_목록_응답이_어긋나도_분류만_빼고_표를_그린다():
    """섹터 목록은 분류 열을 채우는 보조 정보다 — 형태가 어긋나면 분류만 비우고 순위 표는 그린다."""
    for bad in (["unexpected"], {"sectors": {"10": "x"}}, None):
        with patch.object(toss_api, "get_sector_rankings", return_value=_sector_payload()), \
             patch.object(toss_api, "get_sectors", return_value=bad), \
             patch("modules.manage.toss_rankings.Prompt.ask", side_effect=["1", ""]):
            ok, text = _render(TR.show_sector_rankings)
        assert ok is True, f"섹터 목록 {bad!r} 에서 화면이 멈췄다"
        assert "반도체" in text and "+1.79%" in text
        assert "IT 하드웨어" not in text


def test_섹터_순위와_구성_종목_형태가_어긋나면_해석_불가로_말한다():
    for bad in ({"1": {"rank": 1}}, ["반도체"], "oops"):
        with patch.object(toss_api, "get_sector_rankings", return_value={"rankings": bad}), \
             patch.object(toss_api, "get_sectors", return_value=_sectors()), \
             patch("modules.manage.toss_rankings.Prompt.ask", side_effect=["1"]):
            ok, text = _render(TR.show_sector_rankings)
        assert ok is False, f"섹터 순위 {bad!r}"
        assert "섹터 순위 응답을 해석하지 못했습니다" in text

    for bad in ({"005930": {}}, ["005930"]):
        with patch.object(toss_api, "get_sector_rankings", return_value=_sector_payload()), \
             patch.object(toss_api, "get_sectors", return_value=_sectors()), \
             patch.object(toss_api, "get_sector_stocks", return_value={"stocks": bad}), \
             patch("modules.manage.toss_rankings.Prompt.ask", side_effect=["1", "1"]):
            ok, text = _render(TR.show_sector_rankings)
        assert ok is True, f"구성 종목 {bad!r}"
        assert "구성 종목 응답을 해석하지 못했습니다" in text


def test_토스도_한투_키도_없으면_메뉴_9번은_회색이다(monkeypatch):
    from modules import theme_analysis
    seen = {}

    def fake_menu(title, items, default_choice="1", disabled=None, **k):
        seen['disabled'] = set(disabled or ())
        seen['keys'] = [i[0] for i in items]
        return "b"

    assert config.session.is_toss is False
    monkeypatch.setattr(config.session, "real_app_key", "", raising=False)
    with patch.object(theme_analysis.utils, "show_menu", fake_menu), \
         patch.object(theme_analysis.utils, "clear_screen", lambda: None):
        theme_analysis.run_theme_analysis()
    assert "9" in seen['keys'] and seen['disabled'] == {"9"}


def test_한투_키가_있으면_메뉴_9번이_열리고_한투판으로_간다(monkeypatch):
    from modules import theme_analysis
    from modules.manage import kis_rankings
    seen = {}

    def fake_menu(title, items, default_choice="1", disabled=None, **k):
        seen['disabled'] = set(disabled or ())
        return "b"

    monkeypatch.setattr(config.session, "is_toss", False, raising=False)
    monkeypatch.setattr(config.session, "real_app_key", "KEY", raising=False)
    with patch.object(theme_analysis.utils, "show_menu", fake_menu), \
         patch.object(theme_analysis.utils, "clear_screen", lambda: None):
        theme_analysis.run_theme_analysis()
    assert seen['disabled'] == set()

    called = []
    menus = iter(["1", "2", "b"])
    with patch.object(TR.utils, "show_menu", lambda title, items, **k: (seen.setdefault('title', title), next(menus))[1]), \
         patch.object(TR.utils, "pause", lambda *a, **k: None), \
         patch.object(kis_rankings, "show_investor_rankings", lambda: called.append("inv")), \
         patch.object(kis_rankings, "show_sector_rankings", lambda: called.append("sec")), \
         patch.object(TR, "show_investor_rankings", lambda: called.append("toss")):
        TR.show_toss_rankings()
    assert called == ["inv", "sec"], "한투 모드는 토스 화면이 아니라 한투판을 연다"
    assert "한투" in seen['title']


def test_토스_모드에서는_메뉴_9번이_열린다(monkeypatch):
    from modules import theme_analysis
    seen = {}

    def fake_menu(title, items, default_choice="1", disabled=None, **k):
        seen['disabled'] = set(disabled or ())
        return "b"

    monkeypatch.setattr(config.session, "is_toss", True, raising=False)
    with patch.object(theme_analysis.utils, "show_menu", fake_menu), \
         patch.object(theme_analysis.utils, "clear_screen", lambda: None):
        theme_analysis.run_theme_analysis()
    assert seen['disabled'] == set()


def _spy_progress(seen):
    """TR._progress 를 감싸 task 별 (설명, 완료, 총량)을 끝난 시점에 모은다."""
    real = TR._progress

    class _Spy:
        def __enter__(self):
            self.p = real().__enter__()
            return self.p

        def __exit__(self, *exc):
            seen.extend((t.description, t.completed, t.total) for t in self.p.tasks)
            return self.p.__exit__(*exc)

    return _Spy


def test_조회_동안_진행바가_돌고_끝까지_찬다():
    """오래 걸리는 조회(순위·종목명·잔고 / 순위·분류·잔고 / 구성 종목)를 진행바로 보이고, 표에는 흔적을 남기지 않는다."""
    seen = []
    stocks = {"stocks": [{"symbol": "005930", "name": "삼성전자", "tradingAmount": "1",
                          "marketCapitalization": "1", "currency": "KRW"}]}
    with patch.object(TR, "_progress", _spy_progress(seen)), \
         patch.object(toss_api, "get_investor_trading_rankings", return_value=_ranking_payload()), \
         patch.object(toss_api, "get_sector_rankings", return_value=_sector_payload()), \
         patch.object(toss_api, "get_sectors", return_value=_sectors()), \
         patch.object(toss_api, "get_sector_stocks", return_value=stocks), \
         patch("modules.manage.toss_rankings.Prompt.ask", side_effect=["1", "1"]):
        _, t1 = _render(TR.show_investor_rankings)
        _, t2 = _render(TR.show_sector_rankings)
    descs = [d for d, _, _ in seen]
    assert any("투자자별 순위 조회" in d for d in descs)
    assert any("섹터별 기간 등락률 조회" in d for d in descs)
    assert any("반도체 구성 종목 조회" in d for d in descs)
    assert all(done == total for _, done, total in seen), f"진행바가 끝까지 차지 않았다: {seen}"
    assert "조회 중" not in t1 + t2, "진행바는 끝나면 지운다(transient)"


@pytest.mark.parametrize("name", ["외국인", "기관", "개인"])
def test_표_제목의_투자자_이름만_노란_글씨로_강조한다(name):
    con = Console(record=True, width=135, force_terminal=True, color_system="256", file=io.StringIO())
    with patch.object(config, "console", con):
        TR.print_investor_table(f"{name} · 12-24 확정 (후보 187종목 안의 순위)", [("005930", 1e10)], [],
                                {"005930": "삼성전자"}, set(), set())
    title = next(line for line in con.export_text(styles=True).splitlines() if name in line)
    head, _, rest = title.partition(name)
    yellow = f"38;5;{VIVID_256[3]}m"
    assert head.endswith(yellow), "이름 바로 앞에서 노란색이 켜진다"
    assert yellow not in rest, "날짜·기준 설명은 본문색 그대로다"


def _sector_screen(pick="1", payload=None):
    with patch.object(toss_api, "get_sector_rankings", return_value=payload or _sector_payload()), \
         patch.object(toss_api, "get_sectors", return_value=_sectors()), \
         patch("modules.manage.toss_rankings.Prompt.ask", side_effect=[pick, ""]):
        return _render(TR.show_sector_rankings)


def _row(text, name):
    return next(ln for ln in text.splitlines() if name in ln and "%" in ln)


def test_섹터의_네_기간_등락률을_한_줄에_보인다():
    ok, text = _sector_screen()
    assert ok is True
    #  1일은 순위를 매긴 값(+1.79%)이다 — 상세(+1.81%)를 쓰면 줄 순서와 어긋날 수 있다.
    assert re.search(r"\+1\.79%\s+\+4\.12%\s+-2\.31%\s+\+11\.88%", _row(text, "반도체"))
    header = next(ln for ln in text.splitlines() if "▼" in ln)
    assert re.search(r"1일 ▼\s+1주\s+1개월\s+3개월\s+거래대금\(1일\)", header)
    assert max(len(ln) for ln in text.splitlines()) <= 135 and "…" not in text


def test_고른_기간의_열에_순위_값을_두고_거래대금도_그_기간이라고_적는다():
    _, text = _sector_screen(pick="3")
    assert re.search(r"\+1\.81%\s+\+4\.12%\s+\+1\.79%\s+\+11\.88%", _row(text, "반도체"))
    assert "1개월 ▼" in text and "거래대금(1개월)" in text


def test_지수를_순위_없는_기준_줄로_맨_위에_둔다():
    _, text = _sector_screen()
    rows = [ln for ln in text.splitlines() if "%" in ln]
    assert rows[0].split()[:2] == ["코스피", "지수"]
    want = [f"{((1.005 ** n) - 1) * 100:+.2f}%" for n in (1, 5, 21, 63)]
    assert rows[0].split()[2:] == want, "한투판과 같은 1·5·21·63 거래일 전 종가 대비"
    assert rows[1].split()[:2] == ["코스닥", "지수"] and "-0.20%" in rows[1]
    assert rows[2].split()[0] == "1"


def test_지수를_못_받으면_말하고_섹터는_그린다(monkeypatch):
    monkeypatch.setattr(api, "get_domestic_index_chart",
                        lambda code: _index_chart(code) if code == "0001" else pd.DataFrame())
    ok, text = _sector_screen()
    assert ok is True and "코스닥 지수를 받지 못해" in text and "반도체" in text


@pytest.mark.parametrize("broken", [toss_api.TossApiError("rate-limit-exceeded", "한도", 429), None,
                                    {"performance": None}, {"performance": {"changeRates": ["x"]}}])
def test_섹터_상세를_못_받으면_고른_기간만_채우고_나머지는_비운다(monkeypatch, broken):
    def detail(sector_id, market="KR"):
        if sector_id != "100":
            return _detail(sector_id)
        if isinstance(broken, Exception):
            raise broken
        return broken
    monkeypatch.setattr(toss_api, "get_sector", detail, raising=False)
    ok, text = _sector_screen()
    assert ok is True
    assert re.search(r"\+1\.79%\s+-\s+-\s+-\s+2\.41조", _row(text, "반도체"))
    assert "변동 없음이 아닙니다" in text


def test_순위가_0_으로_준_데이터_없음을_변동_없음으로_찍지_않는다():
    """순위 API 는 데이터가 없는 섹터도 changeRate 0 으로 준다. 상세의 null 이 '없음'을 알려 준다."""
    payload = _sector_payload()
    payload["rankings"][1]["changeRate"] = "0"
    _, text = _sector_screen(pick="4", payload=payload)
    row = _row(text, "스마트폰 부품")
    assert "+0.00%" not in row and re.search(r"\+7\.77%\s+-\s", row)
