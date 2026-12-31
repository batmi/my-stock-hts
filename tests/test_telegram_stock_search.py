"""텔레그램 명령에서 관심 종목에 없는 종목을 이름으로 찾는다."""
from unittest.mock import patch

import pytest

import config
from modules import auto_trade, stock_search, telegram_bot
from modules.stock_search import Stock

KR = [
    Stock("005930", "삼성전자", "", "코스피", False, False, 900),
    Stock("005935", "삼성전자우", "", "코스피", False, False, 100),
    Stock("069500", "KODEX 200", "", "코스피", True, False, 200),
    Stock("030200", "KT", "", "코스피", False, False, 100),
    Stock("003550", "LG", "", "코스피", False, False, 100),
    Stock("066570", "LG전자", "", "코스피", False, False, 200),
]
US = [
    Stock("NVDA", "엔비디아", "NVIDIA CORP", "나스닥", False, True, 0),
    Stock("NVDL", "그래닛셰어즈 엔비디아(NVDA) 2X", "GRANITESHARES 2X LONG NVDA", "나스닥", True, True, 0),
    Stock("KT", "KT(ADR)", "KT CORPORATION", "뉴욕", False, True, 0),
    Stock("BRK/B", "버크셔 해서웨이 B", "BERKSHIRE HATHAWAY INC", "뉴욕", False, True, 0),
]


@pytest.fixture
def lists(monkeypatch):
    data = {"KR": KR, "US": US}
    monkeypatch.setattr(stock_search, "load", data.get)
    return data


@pytest.fixture
def bot(lists, monkeypatch, tmp_path):
    from modules.auto_trade import common
    monkeypatch.setattr(common, "RESTRICTED_FILE", str(tmp_path / "r.json"), raising=False)
    monkeypatch.setattr(telegram_bot.api, "get_stock_name_by_code", lambda code, ovs: code)      # 이름을 못 찾은 경우
    monkeypatch.setattr(config.session, "stock_data", {"stocks_kr": [], "etfs_kr": [], "stocks_us": [], "etfs_us": []})
    b = telegram_bot.TelegramCommander.__new__(telegram_bot.TelegramCommander)
    b.sent = []
    monkeypatch.setattr(b, "_send_reply", lambda text, *a, **k: b.sent.append(text), raising=False)
    return b


@pytest.mark.parametrize("keyword, expected", [
    ("삼성전자", ("005930", "삼성전자", False)),             # '삼성전자우'가 있어도 정확히 같은 것 하나
    ("kodex 200", ("069500", "KODEX 200", False)),
    ("엔비디아", ("NVDA", "NVIDIA CORP", True)),
    ("nvda", ("NVDA", "NVIDIA CORP", True)),
    ("0080g0", ("0080G0", "0080G0", False)),
    ("KT(ADR)", ("KT", "KT CORPORATION", True)),
    ("^gspc2", ("^GSPC2", "^GSPC2", True)),                # 파일에 없는 티커는 그대로 조회한다
    ("KT", (None, None, False)),                           # 국내 회사 이름이면서 미국 티커 — 고르게 한다
    ("삼성", (None, None, False)),                          # 이름의 일부 — 하나뿐이어도 임의로 정하지 않는다
    ("버크셔", (None, None, False)),
    ("없는종목", (None, None, False)),
])
def test_정확히_하나일_때만_그_종목으로_정한다(bot, keyword, expected):
    assert bot._resolve_stock(keyword) == expected


def test_관심_종목이_먼저다(bot, monkeypatch):
    monkeypatch.setitem(config.session.stock_data, "stocks_kr", [{"name": "KT", "code": "030200"}])
    assert bot._resolve_stock("KT") == ("030200", "KT", False)


def test_미국_목록을_못_받아도_티커는_조회한다(bot, lists):
    lists["US"] = None
    assert bot._resolve_stock("NVDA") == ("NVDA", "NVDA", True)
    assert bot._resolve_stock("엔비디아") == (None, None, False)
    assert "미국 종목 목록을 받지 못해 국내 종목만" in bot._cmd_signal(["엔비디아"])


def test_후보를_누를_수_있는_명령으로_답한다(bot):
    reply = bot._cmd_signal(["삼성"])
    assert "검색 결과 2개" in reply
    assert "/signal_005930" in reply and "/signal_005935" in reply
    assert bot.sent == []                                  # '진단 중' 접수 문구 없이 바로 후보만
    assert "/analyze_NVDA" in bot._cmd_analyze(["nvidia"])
    assert "NVIDIA CORP" in bot._cmd_analyze(["nvidia"])   # 해외는 영문 이름
    bot._cmd_chart(["h", "삼성"])
    assert "/chart_h_005930" in bot.sent[-1]
    bot._cmd_chart(["삼성"])
    assert "/chart_005930" in bot.sent[-1]


def test_누를_수_없는_코드는_띄어_쓴_명령으로_적고_그대로_보내면_찾는다(bot):
    assert "/signal BRK/B" in bot._cmd_signal(["버크셔"])
    assert bot._resolve_stock("BRK/B")[0] == "BRK/B"
    reply = bot._cmd_signal(["KT"])
    assert "/signal_030200" in reply and "/signal KT(ADR)" in reply      # /signal_KT 를 주면 다시 겹친다
    bot._cmd_chart(["h", "버크셔"])
    assert "/chart h BRK/B" in bot.sent[-1]


def test_후보는_10개까지만_적는다(bot, lists):
    lists["KR"] = [Stock(f"1000{i:02d}", f"가나{i:02d}", "", "코스피", False, False, 0) for i in range(25)]
    reply = bot._cmd_signal(["가나"])
    assert reply.count("/signal_") == 10 and "외 15개" in reply


def test_없는_종목과_목록을_못_받은_것을_구분한다(bot, lists):
    assert bot._cmd_signal(["없는종목"]) == "⚠️ '없는종목' 종목을 찾을 수 없습니다."
    lists["KR"] = lists["US"] = None
    assert "목록을 받지 못해" in bot._cmd_signal(["없는종목"])


# --- 종목 뒤에 내용이 붙는 명령 -----------------------------------------------------
def test_제한_추가는_띄어_쓴_이름을_앞_낱말로_줄여_읽지_않는다(bot):
    """'LG 전자' 를 'LG' 로 읽으면 엉뚱한 종목이 제한되고 의도한 종목은 그대로 매매된다."""
    assert "LG전자(066570)" in bot._cmd_addrestrict(["LG", "전자", "실적", "악재"])
    saved = auto_trade.load_restricted_stocks()
    assert "066570" in saved and "003550" not in saved
    assert "실적 악재" in str(saved["066570"])
    assert "삼성전자(005930)" in bot._cmd_addrestrict(["삼성전자"])


def test_제한_추가는_애매하면_등록하지_않고_사유를_살려_되묻는다(bot):
    reply = bot._cmd_addrestrict(["삼성", "악재"])
    assert "/addrestrict 005930 악재" in reply
    assert not auto_trade.load_restricted_stocks()


def test_메모_추가는_이름과_내용을_나눈다(bot):
    with patch.object(telegram_bot.utils, "add_stock_memo", return_value=True) as add:
        bot._cmd_memo(["a", "KODEX", "200", "분할", "매수"])
        assert add.call_args.args == ("069500", "KODEX 200", "분할 매수")
        bot._cmd_memo(["a", "LG", "전자"])                   # 내용이 될 낱말은 남긴다
        assert add.call_args.args == ("003550", "LG", "전자")
        add.reset_mock()
        assert "/memo a 005930 분할 매수" in bot._cmd_memo(["a", "삼성", "분할", "매수"])
        add.assert_not_called()


def test_메모_삭제는_애매하면_지우지_않는다(bot):
    with patch.object(telegram_bot.utils, "delete_all_stock_memos") as delete:
        assert "/memo d 005930" in bot._cmd_memo(["d", "삼성"])
        delete.assert_not_called()


# --- 화면 없이 목록 읽기 ------------------------------------------------------------
def test_국내_목록을_화면에_아무것도_그리지_않고_읽는다(tmp_path, monkeypatch):
    """봇 스레드가 읽는 동안 메뉴를 쓰는 사람의 화면에 진행 막대나 안내 줄이 끼어들면 안 된다."""
    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(stock_search, "_CACHE", {})
    for market, offset in (("kospi", 227), ("kosdaq", 221)):
        line = ("005930".ljust(9) + "X" * 12 + "삼성전자").encode("cp949").ljust(65) + ("ST" + "0" * (offset - 2)).encode()
        (tmp_path / f"{market}_code.mst").write_bytes(line + b"\n")
        (tmp_path / f"{market}_code.mst.zip").write_bytes(b"")
    with config.console.capture() as cap:
        assert [s.name for s in stock_search.load("KR")] == ["삼성전자", "삼성전자"]
    assert cap.get() == ""
