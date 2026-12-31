"""종목 이름으로 코드 찾기(modules/stock_search)와 그 입력 화면(7-2 관심 종목 검색 추가 · 2-7-5 직접 입력)."""
import io
import zipfile
from unittest.mock import Mock, patch

import pytest

import config
from core import context
from modules import analysis, backtest, chart_batch, stock_search
from modules.stock_search import Stock

KR = [
    Stock("229200", "KODEX 200", "", "코스피", True, False, 900),
    Stock("0000X0", "ACE 엔비디아밸류체인", "", "코스피", True, False, 50),
    Stock("247540", "에코프로비엠", "", "코스닥", False, False, 300),
    Stock("086520", "에코프로", "", "코스닥", False, False, 200),
    Stock("030200", "KT", "", "코스피", False, False, 100),
    Stock("033780", "KT&G", "", "코스피", False, False, 150),
]
US = [
    Stock("NVDL", "그래닛셰어즈 엔비디아(NVDA) 2X", "GRANITESHARES 2X LONG NVDA", "나스닥", True, True, 0),
    Stock("NVDA", "엔비디아", "NVIDIA CORP", "나스닥", False, True, 0),
    Stock("KT", "KT(ADR)", "KT CORPORATION", "뉴욕", False, True, 0),
]


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(stock_search, "_CACHE", {})
    monkeypatch.setattr(context, "USER_ACTION_BREADCRUMB", ["관심 종목 관리"])
    monkeypatch.setattr(stock_search.api, "get_stock_name_by_code", lambda code, is_overseas: code)   # 이름을 못 찾은 경우


def _codes(found):
    return [s.code for s in found]


def _ask(answers, kr=KR, us=US, **kwargs):
    """입력부(7-2·2-7-5 공용)를 돌려 (결과, 화면 글자)를 준다."""
    lists = {"KR": kr, "US": us}
    with patch.object(stock_search, "load", side_effect=lists.get), \
         patch.object(stock_search.Prompt, "ask", side_effect=answers), \
         config.console.capture() as cap:
        result = stock_search.ask_stock(**kwargs)
    return result, cap.get()


# --- 검색 -------------------------------------------------------------------
def test_정확히_같은_이름_주식_ETF_순으로_준다():
    assert _codes(stock_search.search("에코프로", KR + US)) == ["086520", "247540"]
    assert _codes(stock_search.search("엔비디아", KR + US)) == ["NVDA", "0000X0", "NVDL"]


def test_띄어쓰기와_대소문자를_가리지_않고_영문_이름도_찾는다():
    assert _codes(stock_search.search("kodex200", KR + US)) == ["229200"]
    assert _codes(stock_search.search("nvidia", KR + US)) == ["NVDA"]
    assert stock_search.search("  ", KR + US) == []


# --- 목록 받기 ---------------------------------------------------------------
def _zip(rows):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("X.COD", "\r\n".join("\t".join(r) for r in rows).encode("cp949"))
    return buf.getvalue()


class _Res:
    def __init__(self, content, status=200):
        self.content, self.status_code = content, status


def _us_row(ticker, name, name_en, kind):
    return ["US", "22", "NAS", "나스닥", ticker, "NAS" + ticker, name, name_en, kind, "USD"]


def test_미국_파일에서_주식과_ETF만_읽고_하루_한_번만_받는다():
    body = _zip([_us_row("NVDA", "엔비디아", "NVIDIA CORP", "2"), _us_row("QQQ", "", "INVESCO QQQ", "3"),
                 _us_row("NVDAW", "워런트", "WARRANT", "4")])
    with patch.object(stock_search.requests, "get", return_value=_Res(body)) as get:
        first = stock_search.load("US")
        assert stock_search.load("US") is first
    assert get.call_count == 3          # 나스닥·뉴욕·아멕스 한 번씩
    assert {(s.code, s.name, s.is_etf) for s in first} == {("NVDA", "엔비디아", False), ("QQQ", "", True)}


def test_미국은_한_시장이라도_못_받으면_실패이고_다음에_다시_받는다():
    ok = _Res(_zip([_us_row("NVDA", "엔비디아", "NVIDIA CORP", "2")]))
    with patch.object(stock_search.requests, "get", side_effect=[ok, _Res(b"", 503), ok, ok, ok]):
        assert stock_search.load("US") is None
        assert stock_search.load("US")


def test_국내는_한_시장이라도_비면_실패다():
    rows = {"KOSPI": [{"code": "005930", "name": "삼성전자", "grp": "ST", "marcap_eok": None}], "KOSDAQ": []}
    with patch.object(analysis, "_get_master_stock_list", side_effect=lambda m, quiet=False: rows[m]):
        assert stock_search.load("KR") is None


# --- 입력 화면 ----------------------------------------------------------------
def test_이름을_넣으면_번호로_고르고_그룹_기본값이_맞춰진다():
    result, out = _ask(["엔비디아", "1"])
    assert result == ("NVDA", "NVIDIA CORP", True, "3")
    assert "검색 결과 3개" in out and "나스닥" in out
    assert _ask(["엔비디아", "2"])[0] == ("0000X0", "ACE 엔비디아밸류체인", False, "2")
    assert _ask(["엔비디아", "3"])[0][3] == "4"
    assert _ask(["에코프로", "1"])[0] == ("086520", "에코프로", False, "1")


def test_해외_종목은_영문_이름으로_보여_주고_저장한다():
    with patch.object(stock_search.api, "get_stock_name_by_code", return_value="NVIDIA Corporation"):
        result, out = _ask(["엔비디아", "1"])
    assert result[1] == "NVIDIA Corporation"            # 티커를 직접 넣었을 때와 같은 이름
    assert "NVIDIA CORP" in out and "그래닛셰어즈" not in out
    assert "ACE 엔비디아밸류체인" in out                    # 국내 종목은 한글 그대로


def test_코드를_넣으면_목록_없이_바로_간다():
    assert _ask(["005930"])[0] == ("005930", "", False, "1")
    assert _ask(["0080g0"])[0] == ("0080G0", "", False, "1")
    assert _ask(["nvda"])[0] == ("NVDA", "", True, "1")
    assert _ask(["내 종목 005930"])[0] == ("005930", "내 종목", False, "1")
    assert _ask(["내 종목 NVDA"])[0] == ("NVDA", "내 종목", True, "1")


def test_국내_이름이면서_미국_티커면_목록에서_고른다():
    result, _ = _ask(["KT", "1"])
    assert result == ("030200", "KT", False, "1")
    assert _ask(["KT", "2"])[0] == ("KT", "KT CORPORATION", True, "3")


def test_영문_이름의_끝_낱말을_티커로_읽지_않는다():
    """LG CNS 의 CNS 는 전혀 다른 미국 회사의 티커다."""
    cns = Stock("CNS", "코헨 앤 스티어스", "COHEN & STEERS INC", "뉴욕", False, True, 0)
    result, out = _ask(["LG CNS", "b"], us=US + [cns])
    assert result is None and "검색 결과가 없습니다" in out
    items, out, _ = _batch(["LG CNS"], us=US + [cns])
    assert items == [] and "담지 않은 입력: LG CNS" in out


def test_숫자로_끝나는_이름은_코드로_읽지_않는다():
    assert _ask(["KODEX 200", "1"])[0] == ("229200", "KODEX 200", False, "2")


def test_없으면_알리고_다시_묻는다():
    result, out = _ask(["없는종목", "", "b"])
    assert result is None
    assert "'없는종목' 검색 결과가 없습니다" in out


def test_목록에서_Enter_는_다시_검색_범위_밖은_다시_묻는다():
    result, out = _ask(["에코프로", "", "엔비디아", "9", "1"])
    assert result[0] == "NVDA"
    assert "올바른 번호" in out
    assert _ask(["에코프로", "b"])[0] is None


def test_20개까지만_보이고_나머지_개수를_적는다():
    many = [Stock(f"1000{i:02d}", f"가나{i:02d}", "", "코스피", False, False, 0) for i in range(25)]
    result, out = _ask(["가나", "21", "20"], kr=many)
    assert result[0] == "100019"
    assert "외 5개" in out and "올바른 번호" in out


def test_못_받은_목록은_없음과_구분해_알린다():
    _, out = _ask(["에코프로", "b"], us=None)
    assert "미국 종목 목록을 받지 못해 국내 종목만 검색했습니다" in out
    _, out = _ask(["엔비디아", "b"], kr=None)
    assert "국내 종목 목록을 받지 못해 미국 종목만 검색했습니다" in out
    _, out = _ask(["에코프로", "b"], kr=None, us=None)
    assert "이름으로 찾을 수 없습니다" in out and "검색 결과가 없습니다" not in out


def test_미국_목록을_못_받아도_티커_조회는_된다():
    result, out = _ask(["NVDA"], us=None)
    assert result == ("NVDA", "", True, "1")
    assert "티커로 보고 조회합니다" in out


# --- 2-7-5 직접 입력 ------------------------------------------------------------
@pytest.fixture
def _registered(monkeypatch):
    monkeypatch.setattr(config.session, "stock_data", {
        "stocks_kr": [{"name": "에코프로", "code": "086520"}, {"name": "KT", "code": "030200"}],
        "etfs_kr": [{"name": "KODEX 200", "code": "229200"}],
        "stocks_us": [{"name": "내 엔비디아", "code": "NVDA"}], "etfs_us": []})


def test_등록된_이름을_그대로_넣으면_목록_없이_간다(_registered):
    assert _ask(["에코프로"], prefer_watchlist=True)[0] == ("086520", "에코프로", False, "1")
    assert _ask(["kodex 200"], prefer_watchlist=True)[0] == ("229200", "KODEX 200", False, "2")
    assert _ask(["내 엔비디아"], prefer_watchlist=True)[0] == ("NVDA", "내 엔비디아", True, "3")
    assert _ask(["KT", "2"], prefer_watchlist=True)[0][0] == "KT"      # 티커이기도 하면 목록에서 고른다
    assert _ask(["에코프로", "2"])[0][0] == "247540"                    # 7-2 는 늘 목록을 보여 준다


@pytest.mark.parametrize("answers, expected", [
    (["에코프로비엠", "1"], ("247540", "에코프로비엠", False)),
    (["엔비디아", "1"], ("NVDA", "NVIDIA CORP", True)),
    (["005930"], ("005930", "005930", False)),
])
def test_개별_종목_분석_직접_입력에서_이름으로_찾는다(_registered, answers, expected):
    lists = {"KR": KR, "US": US}
    with patch.object(stock_search, "load", side_effect=lists.get), \
         patch.object(analysis.utils, "show_menu", return_value="5"), \
         patch.object(stock_search.Prompt, "ask", side_effect=answers), \
         patch.object(analysis.utils, "validate_and_confirm_stock", return_value=False) as confirm:
        assert analysis.diagnose_stock() is False
    assert confirm.call_args.args[:3] == expected


def test_개별_종목_분석_직접_입력을_취소하면_False_다():
    with patch.object(analysis.utils, "show_menu", return_value="5"), \
         patch.object(stock_search.Prompt, "ask", return_value="b"):
        assert analysis.diagnose_stock() is False


# --- 목록에 없는 티커 ------------------------------------------------------------
def test_목록에_없는_영문_한_단어는_티커로_조회한다():
    result, out = _ask(["^gspc"])
    assert result == ("^GSPC", "", True, "1")
    assert "티커로 보고 조회합니다" in out


# --- 3-6 · 3-7 차트 직접 입력 ------------------------------------------------------
def _batch(answers, us=US):
    lists = {"KR": KR, "US": us}
    with patch.object(stock_search, "load", side_effect=lists.get), \
         patch.object(stock_search.Prompt, "ask", side_effect=answers), \
         patch.object(chart_batch.utils, "pause") as pause, config.console.capture() as cap:
        items = chart_batch._pick_direct()
    return [(i["code"], i["name"], i["ovs"]) for i in items], cap.get(), pause.called


def test_일괄_차트는_이름과_코드를_쉼표로_섞어_받는다(_registered):
    items, _, paused = _batch(["에코프로비엠, 005930, 에코프로, 엔비디아", "1", "1"])
    assert items == [("247540", "에코프로비엠", False), ("005930", "005930", False),
                     ("086520", "에코프로", False), ("NVDA", "NVIDIA CORP", True)]
    assert not paused


def test_일괄_차트는_띄어쓰기로_늘어놓은_코드도_받는다(_registered):
    assert [c for c, _, _ in _batch(["005930 0080g0 nvda"])[0]] == ["005930", "0080G0", "NVDA"]
    assert [c for c, _, _ in _batch(["^gspc btc-usd"])[0]] == ["^GSPC", "BTC-USD"]
    assert [c for c, _, _ in _batch(["005930 nvda"], us=None)[0]] == ["005930", "NVDA"]
    assert _batch(["KODEX 200"])[0] == [("229200", "KODEX 200", False)]


def test_일괄_차트는_못_찾거나_건너뛴_입력을_알리고_취소하면_담지_않는다(_registered):
    items, out, paused = _batch(["없는종목, 엔비디아, 005930", ""])
    assert [c for c, _, _ in items] == ["005930"]
    assert "담지 않은 입력: 없는종목, 엔비디아" in out and paused
    assert _batch(["005930, 엔비디아", "b"])[0] == []


# --- 4-6 백테스트 직접 입력 --------------------------------------------------------
def test_백테스트_직접_입력에서_이름으로_찾는다(_registered):
    with patch.object(stock_search, "load", side_effect={"KR": KR, "US": US}.get), \
         patch.object(backtest.utils, "show_menu", side_effect=["6", "6", "b"]), \
         patch.object(stock_search.Prompt, "ask", side_effect=["엔비디아", "1", "b"]), \
         patch.object(backtest.utils, "validate_and_confirm_stock", return_value=False) as confirm:
        assert backtest.run_backtest() is False         # 둘째 입력은 취소 → 메뉴로 돌아간다
    assert [c.args[:3] for c in confirm.call_args_list] == [("NVDA", "NVIDIA CORP", True)]


# --- 나머지 메뉴의 직접 입력 --------------------------------------------------------
def _run(func, menus, answers, **patches):
    """메뉴 선택(menus)과 입력(answers)을 넣어 func 를 돌린다. (결과, 이름별 목)을 준다. patches 는 core.utils 의 이름이다."""
    menus = iter(menus)
    with patch.object(stock_search, "load", side_effect={"KR": KR, "US": US}.get), \
         patch("rich.prompt.Prompt.ask", side_effect=answers), \
         patch.multiple("core.utils", show_menu=lambda *a, **k: next(menus), **patches):
        return func()


def test_매매_룰_종목_선택은_이름으로_찾는다(_registered):
    from modules.auto_trade import menu
    ok = Mock(return_value=True)
    assert _run(menu._select_stock_for_rules, ["5"], ["엔비디아", "1"],
                validate_and_confirm_stock=ok) == ("NVDA", "NVIDIA CORP", True)
    assert _run(menu._select_stock_for_rules, ["5"], ["b"]) == (None, None, False)


@pytest.mark.parametrize("typed", ["krxgold", "KRX 금현물"])
def test_포지션_분석은_금현물도_그대로_받는다(_registered, typed):
    from modules import market
    from modules.auto_trade import menu
    with patch.object(menu, "_confirm_index_product", return_value=True):
        got = _run(lambda: menu._select_stock_for_rules(allow_index_products=True), ["5"], [typed])
    assert got == market.resolve_index_product("KRXGOLD")


def test_메모_추가는_이름으로_찾는다(_registered):
    from modules.manage import watchlist
    add = Mock(return_value=True)
    with patch.object(config.console, "input", side_effect=["메모", ":q"]), patch.object(watchlist.time, "sleep"):
        _run(watchlist.add_new_stock_memo, ["5"], ["에코프로비엠", "1"], add_stock_memo=add)
    assert add.call_args.args == ("247540", "에코프로비엠", "메모")


def test_매수_직접_입력은_이름으로_찾고_확인을_거친다(_registered):
    from modules import trading
    asked = Mock(return_value=False)
    with patch.object(trading, "select_account", return_value=("12345678", "01", "수동")):
        assert _run(lambda: trading.send_order("buy"), ["5"], ["엔비디아", "1"],
                    validate_and_confirm_stock=asked) is False
    assert asked.call_args.args[:3] == ("NVDA", "NVIDIA CORP", True)


def test_예약_매수는_고른_종목의_국가를_따른다(_registered):
    from core import utils
    names = dict(validate_and_confirm_stock=Mock(return_value=True),
                 search_stock_in_list=lambda items, **k: (len(items) - 1, items[-1]))     # 맨 끝 = 직접 입력
    assert _run(utils.select_target_stock, ["1"], ["에코프로비엠", "1"], **names) == ("247540", "에코프로비엠", False)
    assert _run(utils.select_target_stock, ["1"], ["nvda"], **names) == ("NVDA", "NVDA", True)


def test_AI_진단은_이름으로_찾는다(_registered):
    from modules import theme_analysis
    asked = Mock(return_value=False)
    _run(theme_analysis._analyze_stock_ui, ["5"], ["엔비디아", "1"], validate_and_confirm_stock=asked)
    assert asked.call_args.args[:3] == ("NVDA", "NVIDIA CORP", True)


@pytest.mark.parametrize("answers, expected", [
    (["nvda"], ("NVDA", "NVIDIA Corporation")),
    (["에코프로"], ("086520", "에코프로")),            # 정확히 같은 이름이 먼저다
    (["비엠"], ("247540", "에코프로비엠")),
    (["코프로", "2"], ("247540", "에코프로비엠")),      # 여럿이면 번호로 고른다
    (["없는종목"], (None, None)),
    ([""], (None, None)),
])
def test_발굴_결과_안에서_이름이나_코드로_고른다(answers, expected):
    from modules import theme_analysis
    found = {"086520": "에코프로", "247540": "에코프로비엠", "NVDA": "NVIDIA Corporation"}
    assert _run(lambda: theme_analysis._ask_result_stock(found), [], answers) == expected
