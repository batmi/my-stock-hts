"""텔레그램 /chart [기간] batch [그룹] — 메뉴 3-7 일괄 차트 그룹을 그려 웹차트만 갱신하고 글로 알린다.

계약:
 ① `/chart batch`(대소문자 무관)는 종목 검색으로 가지 않고 그룹(A~Z, 생략 시 A)을 그린다. 기간 접두어(d/h/m)와
    단축 명령 `/chart_batch` 도 그대로 먹는다.
 ⓪ 사진은 보내지 않는다(2026-12-06) — 단건 /chart 만 사진을 보낸다. 웹차트 서버가 떠 있을 때만 '갱신'이라고 말한다.
 ② 화질은 메뉴 3-7 과 같은 CHART_DPI 다 — dpi 를 넘기지 않는다(사진을 보내는 단건 /chart 만 dpi=100).
 ③ 건너뜀 규칙·제외 지수는 메뉴 3-7 과 같다(chart_batch.skip_reason · group_targets).
 ④ 한 종목의 실패가 나머지를 막지 않고, 끝에 '그린 수/전체'와 실패 사유를 요약한다.
 ⑤ 그룹이 없거나 파일을 못 읽으면 그렇다고 말하고 아무것도 그리지 않는다.
"""
from unittest.mock import patch

import pytest

import api
import config
from modules import chart_batch
from modules.telegram_bot import TelegramCommander

A = [{"code": "005930", "name": "삼성전자", "ovs": False},
     {"code": "AAPL", "name": "애플", "ovs": True}]


@pytest.fixture
def cmd():
    return TelegramCommander()


WEB_OK = "🌐 웹차트 갱신 — 웹차트에서 확인하세요"
WEB_OFF = "⚠️ 웹차트 서버 꺼짐 — 차트 파일만 저장\n(--webchart 로 실행하세요)"


def _run(cmd, args, groups, gen=None, blocked=(), web=True):
    """명령을 실행하고 (보낸 문구들, 차트 함수 mock, 사진 전송 mock). web=웹차트 서버가 떠 있는가."""
    replies = []
    with patch.object(cmd, "_send_reply", side_effect=lambda m, **k: replies.append(m)), \
         patch.object(config, "WEBCHART_ACTIVE", web), \
         patch("modules.web_dashboard.is_web_server_running", return_value=web), \
         patch.object(chart_batch, "load_groups", return_value=groups), \
         patch("modules.market.blocked_kis_only_indices", return_value=blocked), \
         patch("modules.chart.generate_visual_chart", side_effect=gen) as g, \
         patch.object(api, "send_telegram_photo", return_value=True) as p, \
         patch.object(cmd, "_send_chart") as single:
        cmd._cmd_chart(args)
    assert not single.called, "batch 는 종목 검색(_send_chart)으로 가지 않는다"
    assert not p.called, "batch 는 사진을 보내지 않는다 — 웹차트에서 본다"
    return replies, g, p


def _png(tmp_path):
    def gen(code, name, ovs, **k):
        f = tmp_path / f"{code}.png"
        f.write_bytes(b"x")
        return str(f)
    return gen


def test_batch_는_그룹_A_를_설정_화질로_그려_웹차트만_갱신하고_알린다(cmd, tmp_path):
    replies, g, _ = _run(cmd, ["batch"], {"A": A, "B": A[:1]}, gen=_png(tmp_path))
    assert g.call_count == 2
    for c in g.call_args_list:
        assert "dpi" not in c.kwargs, "화질 다이얼을 건드리지 않는다 → CHART_DPI"
        assert c.kwargs["period_type"] == "daily"
        assert c.kwargs["open_file"] is False
    assert "일괄 차트 그룹 A · 2개 일봉 차트 생성 중" in replies[0]
    assert replies[-1] == f"✅ 일괄 차트 그룹 A 완료 — 2/2개 생성 (일봉)\n{WEB_OK}"
    assert len(replies) == 2, "시작·끝 두 번만 말한다"


def test_웹차트_서버가_꺼져_있으면_갱신이라고_하지_않는다(cmd, tmp_path):
    replies, g, _ = _run(cmd, ["batch"], {"A": A[:1]}, gen=_png(tmp_path), web=False)
    assert g.call_count == 1
    assert replies[-1] == f"✅ 일괄 차트 그룹 A 완료 — 1/1개 생성 (일봉)\n{WEB_OFF}"


@pytest.mark.parametrize("args,period", [(["h", "BATCH"], "hourly"), (["m", "Batch"], "intraday")])
def test_기간_접두어와_대소문자를_받는다(cmd, tmp_path, args, period, monkeypatch):
    monkeypatch.setattr(config.session, "is_toss", False, raising=False)
    with patch.object(chart_batch, "skip_reason", return_value=None):
        _, g, _ = _run(cmd, args, {"A": A[:1]}, gen=_png(tmp_path))
    assert g.call_args.kwargs["period_type"] == period


@pytest.mark.parametrize("text,period", [("/chart_batch", ("daily", "일봉", "A")),
                                         ("/chart_h_batch", ("hourly", "시봉", "A")),
                                         ("/chart batch", ("daily", "일봉", "A")),
                                         ("/chart batch b", ("daily", "일봉", "B")),
                                         ("/chart h batch Z", ("hourly", "시봉", "Z")),
                                         ("/chart_batch c", ("daily", "일봉", "C")),
                                         ("/chart_m_batch d", ("intraday", "분봉", "D"))])
def test_단축_명령_chart_batch_도_같은_길로_간다(cmd, monkeypatch, text, period):
    monkeypatch.setattr(config, "TELEGRAM_CHAT_ID", "12345")
    with patch.object(cmd, "_send_batch_charts") as b, patch.object(cmd, "_send_chart") as single, \
         patch.object(cmd, "_send_reply"), \
         patch("modules.telegram_bot.bot_executor.submit", side_effect=lambda f, *a: f(*a)):
        cmd._handle_message({"chat": {"id": 12345}, "text": text})
    b.assert_called_once_with(*period)
    assert not single.called


@pytest.mark.parametrize("slot_arg", ["b", "B"])
def test_입력한_그룹을_그린다_대소문자_무관(cmd, tmp_path, slot_arg):
    groups = {"A": A, "B": [{"code": "000660", "name": "SK하이닉스", "ovs": False}]}
    replies, g, _ = _run(cmd, ["batch", slot_arg], groups, gen=_png(tmp_path))
    assert [c.args[0] for c in g.call_args_list] == ["000660"], "그룹 A 가 아니라 B 를 그린다"
    assert "일괄 차트 그룹 B · 1개 일봉" in replies[0]
    assert replies[-1] == f"✅ 일괄 차트 그룹 B 완료 — 1/1개 생성 (일봉)\n{WEB_OK}"


@pytest.mark.parametrize("args", [["batch", "AB"], ["batch", "1"], ["batch", "가"], ["batch", "a", "b"],
                                  ["d", "batch", "-"]])
def test_그룹이_A_Z_한_글자가_아니면_그리지_않고_형식을_알린다(cmd, args):
    replies, g, p = _run(cmd, args, {"A": A})
    assert not g.called and not p.called
    assert replies == ["⚠️ 그룹은 A~Z 중 한 글자입니다.\n예: /chart batch B · /chart h batch c"]


def test_비어_있는_그룹은_그_그룹_이름으로_알린다(cmd):
    replies, g, _ = _run(cmd, ["batch", "q"], {"A": A})
    assert not g.called
    assert "일괄 차트 그룹 Q — 저장된 종목이 없습니다" in replies[0] and "슬롯 Q" in replies[0]


def test_건너뜀과_실패는_나머지를_막지_않고_요약에_적는다(cmd, tmp_path):
    good = _png(tmp_path)
    targets = A + [{"code": "000660", "name": "SK하이닉스", "ovs": False}]

    def gen(code, name, ovs, **k):
        if code == "005930":
            raise RuntimeError("boom")
        if code == "AAPL":
            return None                     # 데이터 없음
        return good(code, name, ovs)
    replies, g, _ = _run(cmd, ["batch"], {"A": targets}, gen=gen)
    assert g.call_count == 3
    assert replies[-1] == ("✅ 일괄 차트 그룹 A 완료 — 1/3개 생성 (일봉)\n" + WEB_OK + "\n"
                           "• 삼성전자(005930): 오류: boom\n• 애플(AAPL): 데이터 없음")


def test_하나도_못_그리면_웹차트_안내를_하지_않는다(cmd):
    replies, _, _ = _run(cmd, ["batch"], {"A": A[:1]}, gen=lambda *a, **k: None)
    assert replies[-1] == "✅ 일괄 차트 그룹 A 완료 — 0/1개 생성 (일봉)\n• 삼성전자(005930): 데이터 없음"


def test_토스_시봉은_그리지_않고_건너뛴_사유를_말한다(cmd, monkeypatch):
    monkeypatch.setattr(config.session, "is_toss", True, raising=False)
    replies, g, p = _run(cmd, ["h", "batch"], {"A": A[:1]})
    assert not g.called and not p.called
    assert "0/1개 생성 (시봉)" in replies[-1] and "토스는 시봉 미제공" in replies[-1]
    assert "웹차트" not in replies[-1]


def test_이_모드에서_못_그리는_지수는_빼고_알린다(cmd, tmp_path):
    targets = A[:1] + [{"code": "KS200F", "name": "코스피200선물", "ovs": False}]
    replies, g, _ = _run(cmd, ["batch"], {"A": targets}, gen=_png(tmp_path), blocked=("코스피200선물",))
    assert g.call_count == 1
    assert "이 모드에서 그릴 수 없는 지수 제외: 코스피200선물" in replies[0]
    assert "1/1개 생성" in replies[-1]


def test_상한을_넘는_뒤쪽은_빼고_알린다(cmd, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "BATCH_CHART_MAX", 1)
    replies, g, _ = _run(cmd, ["batch"], {"A": A}, gen=_png(tmp_path))
    assert g.call_count == 1
    assert "최대 1개라 뒤의 1개 제외" in replies[0]


@pytest.mark.parametrize("groups,text", [
    ({}, "일괄 차트 그룹 A — 저장된 종목이 없습니다"),
    ({"B": A}, "일괄 차트 그룹 A — 저장된 종목이 없습니다"),
    (None, "일괄 차트 그룹 파일을 읽지 못했습니다"),
])
def test_그룹이_없거나_파일을_못_읽으면_그리지_않는다(cmd, groups, text):
    replies, g, p = _run(cmd, ["batch"], groups)
    assert not g.called and not p.called
    assert len(replies) == 1 and text in replies[0]


def test_그룹_뒤에서부터_그려_맨_앞_종목이_맨_마지막에_그려진다(cmd, tmp_path):
    """[2026-12-13] 메뉴 3-7-9 와 같은 순서 — 가장 나중에 담은 종목부터 그린다. 실패 요약은 그룹 순서."""
    group = A + [{"code": "NVDA", "name": "엔비디아", "ovs": True}]
    ok = _png(tmp_path)

    def gen(code, name, ovs, **k):
        if code != "005930":
            raise RuntimeError(f"boom-{code}")
        return ok(code, name, ovs, **k)

    replies, g, _ = _run(cmd, ["batch"], {"A": group}, gen=gen)
    assert [c.args[0] for c in g.call_args_list] == ["NVDA", "AAPL", "005930"]
    assert replies[-1].splitlines()[-2:] == ["• 애플(AAPL): 오류: boom-AAPL", "• 엔비디아(NVDA): 오류: boom-NVDA"]
