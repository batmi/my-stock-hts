"""종목 이름으로 코드 찾기(modules/stock_search)와 7-2 관심 종목 검색 추가 화면."""
import io
import zipfile
from unittest.mock import patch

import pytest

import config
from core import context
from modules import analysis, stock_search
from modules.manage import watchlist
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
    monkeypatch.setattr(watchlist.api, "get_stock_name_by_code", lambda code, is_overseas: code)   # 이름을 못 찾은 경우


def _codes(found):
    return [s.code for s in found]


def _ask(answers, kr=KR, us=US):
    """7-2 입력부를 돌려 (결과, 화면 글자)를 준다."""
    lists = {"KR": kr, "US": us}
    with patch.object(stock_search, "load", side_effect=lists.get), \
         patch.object(watchlist.Prompt, "ask", side_effect=answers), \
         config.console.capture() as cap:
        result = watchlist._ask_stock()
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
    with patch.object(analysis, "_get_master_stock_list", side_effect=lambda m, announce_cached=True: rows[m]):
        assert stock_search.load("KR") is None


# --- 7-2 입력 ----------------------------------------------------------------
def test_이름을_넣으면_번호로_고르고_그룹_기본값이_맞춰진다():
    result, out = _ask(["엔비디아", "1"])
    assert result == ("NVDA", "NVIDIA CORP", True, "3")
    assert "검색 결과 3개" in out and "나스닥" in out
    assert _ask(["엔비디아", "2"])[0] == ("0000X0", "ACE 엔비디아밸류체인", False, "2")
    assert _ask(["엔비디아", "3"])[0][3] == "4"
    assert _ask(["에코프로", "1"])[0] == ("086520", "에코프로", False, "1")


def test_해외_종목은_영문_이름으로_보여_주고_저장한다():
    with patch.object(watchlist.api, "get_stock_name_by_code", return_value="NVIDIA Corporation"):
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


def test_국내_목록의_진행_막대와_겹치지_않는다():
    """rich 는 진행 표시를 겹치면 예외를 낸다 — 겹치면 국내 목록이 통째로 실패가 된다."""
    from rich.progress import Progress

    def load(region):
        if region == "KR":
            with Progress(console=config.console, transient=True):
                return KR
        return US

    with patch.object(stock_search, "load", side_effect=load):
        assert _codes(watchlist._find_by_name("에코프로")) == ["086520", "247540"]
