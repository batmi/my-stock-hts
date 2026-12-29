"""[6-9] 한투 모드판 — 투자자 순매수 · 업종 등락 순위(kis_rankings).

[여기서 고정하는 것]
  ① 장중 외국인·기관은 가집계(추정치)이고 제목에 그렇게 적는다. 첫 입력 전이나 18시 이후·휴장일은 확정치다.
     거래일 18:00~20:20 의 오늘 값은 아직 바뀌므로 제목에 '확정' 대신 '잠정'이라고 적는다.
  ② 가집계는 코스피·코스닥을 따로 받아 금액순으로 합치고, 0·반대 부호 행은 버린다. 순매도는 양수로 찍는다.
  ③ 확정 순위는 후보 종목 안의 순위라고 밝히고, 18시 전에는 오늘 행을 건너뛰어 직전 거래일로 맞춘다.
  ④ 못 받은 것은 '없음'이 아니라 '받지 못했다'고 말한다([[unknown-vs-empty]]).
  ⑤ 업종 순위: 네 기간 등락률을 한 표에 두고 고른 기간순으로 세운다. 코스피·코스닥 지수는 순위 없는 기준 줄이다.
     대·중 분류 표기, 일봉은 두 번에 나눠 받는다, 개장 전 가짜 당일 봉은 버린다.
  ⑥ 표 폭은 135열 이하([[terminal-table-width]]).
"""
import io
import os
import sys
import threading
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from rich.cells import cell_len
from rich.console import Console

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import api  # noqa: E402
import config  # noqa: E402
from core.vivid_colors import VIVID_256  # noqa: E402
from modules import analysis  # noqa: E402
from modules.manage import kis_rankings as KR  # noqa: E402

MON_1030 = datetime(2026, 12, 7, 10, 30)
MON_0920 = datetime(2026, 12, 7, 9, 20)
MON_1900 = datetime(2026, 12, 7, 19, 0)
MON_2020 = datetime(2026, 12, 7, 20, 20)


def _fi_row(code, name, frgn=0, orgn=0):
    return {"mksc_shrn_iscd": code, "hts_kor_isnm": name,
            "frgn_ntby_tr_pbmn": str(frgn), "orgn_ntby_tr_pbmn": str(orgn)}


#  (시장, 투자자, 정렬) → 가집계 행. 금액 단위는 한투 그대로 백만원.
EST = {
    ("0001", "1", "0"): [_fi_row("005930", "삼성전자", frgn=59913)],
    ("1001", "1", "0"): [_fi_row("247540", "에코프로비엠", frgn=80000), _fi_row("196170", "알테오젠", frgn=0)],
    ("0001", "1", "1"): [_fi_row("000660", "SK하이닉스", frgn=-299248)],
    ("1001", "1", "1"): [],
    ("0001", "2", "0"): [_fi_row("005930", "삼성전자", orgn=147184)],
    ("1001", "2", "0"): [],
    ("0001", "2", "1"): [_fi_row("005935", "삼성전자우", orgn=-31066)],
    ("1001", "2", "1"): [],
}
VR = {"0001": [{"mksc_shrn_iscd": "009150", "hts_kor_isnm": "삼성전기"}],
      "1001": [{"mksc_shrn_iscd": "356680", "hts_kor_isnm": "엑스게이트"}]}


def _inv(date, prsn=0, frgn=0, orgn=0):
    return {"stck_bsop_date": date, "prsn_ntby_tr_pbmn": str(prsn),
            "frgn_ntby_tr_pbmn": str(frgn), "orgn_ntby_tr_pbmn": str(orgn)}


#  종목별 투자자(최신 먼저) — 12-07 오늘 행과 12-04 직전 거래일 행.
INV = {
    "009150": [_inv("20261207", prsn=164100), _inv("20261204", prsn=5000)],
    "000660": [_inv("20261207", prsn=-215300, frgn=-787500), _inv("20261204", prsn=-1000)],
    "005930": [_inv("20261207", prsn=-97000, orgn=374800), _inv("20261204", prsn=2000)],
    "247540": [_inv("20261207", frgn=1000), _inv("20261204")],
    "196170": [_inv("20261207"), _inv("20261204")],
    "005935": [_inv("20261207"), _inv("20261204")],
    "356680": [_inv("20261207", prsn=-23800), _inv("20261204", prsn=-300)],
}


#  시장 전체 투자자 합계(최신 먼저, 백만원) — 코스피는 2026-12-29 실측 값.
FLOW = {"0001": [_inv("20261207", prsn=523749, frgn=-417993, orgn=-87947),
                 _inv("20261204", prsn=-2284946, frgn=529956, orgn=1803778)],
        "1001": [_inv("20261207", prsn=-177945, frgn=169734, orgn=52998),
                 _inv("20261204", prsn=-426739, frgn=186037, orgn=213247)]}


def _call_api(fail=(), est=None):
    est = EST if est is None else est
    calls = []

    def fake(url, market, category, action, params=None, tr_id=None, **k):
        params = params or {}
        calls.append((tr_id, dict(params)))
        if tr_id in fail:
            return {"rt_cd": "1", "msg_cd": "X", "msg1": "실패"}
        if tr_id == "FHPTJ04400000":
            key = (params["FID_INPUT_ISCD"], params["FID_ETC_CLS_CODE"], params["FID_RANK_SORT_CLS_CODE"])
            if key not in est:
                return {"rt_cd": "1", "msg_cd": "X", "msg1": "실패"}
            return {"rt_cd": "0", "output": est[key]}
        if tr_id == "FHPST01710000":
            return {"rt_cd": "0", "output": VR[params["FID_INPUT_ISCD"]]}
        if tr_id == "FHPTJ04040000":
            return {"rt_cd": "0", "output": FLOW[params["FID_INPUT_ISCD"]]}
        raise AssertionError(f"예상 밖 호출 {tr_id}")
    return fake, calls


def _render(fn, *a, **k):
    con = Console(record=True, width=135, force_terminal=False, color_system=None)
    with patch.object(config, "console", con), \
         patch.object(KR, "_my_codes", lambda: ({"000660"}, {"005930"})):
        ok = fn(*a, **k)
    return ok, con.export_text()


def _investors(now, fake, inv=None, holiday=False, prev_top=(), prev_calls=None):
    """prev_top: 직전 거래일 KRX 거래대금 상위 [(코드, 이름)] — None 이면 '받지 못함'. 기본은 빈 목록(보강 없음)."""
    inv = INV if inv is None else inv

    def fake_top(dd, n):
        if prev_calls is not None:
            prev_calls.append((dd, n))
        return None if prev_top is None else list(prev_top)

    with patch.object(api, "call_api", fake), \
         patch.object(api, "get_investor_trend", lambda c: inv.get(c)), \
         patch.object(api, "is_holiday_on", lambda d: holiday), \
         patch.object(KR.krx_openapi, "top_by_value", fake_top):
        return _render(KR.show_investor_rankings, now=now)


def _line(text, *needles):
    return next(ln for ln in text.splitlines() if all(n in ln for n in needles))


def test_장중_외국인_기관은_가집계이고_개인은_직전_거래일_확정치다():
    fake, _ = _call_api()
    ok, text = _investors(MON_1030, fake)
    assert ok is True
    assert "외국인 · 12-07 가집계 (장중 추정 · 입력 09:30·11:20·13:20·14:30)" in text
    assert "기관 · 12-07 가집계 (장중 추정 · 입력 10:00·11:20·13:20·14:30)" in text
    assert "개인 · 12-04 확정 (후보 6종목 안의 순위)" in text, "18시 전에는 오늘 행을 건너뛴다"
    assert "직전 거래일(12-04)" in text
    #  코스닥 행이 금액이 더 크면 코스피보다 앞선다 — 두 시장을 금액순으로 합쳤다.
    lines = text.splitlines()
    first = next(i for i, ln in enumerate(lines) if "에코프로비엠(247540)" in ln)
    second = next(i for i, ln in enumerate(lines) if "삼성전자(005930)" in ln and "599.1억" in ln)
    assert first < second and "800.0억" in lines[first]
    assert "알테오젠" not in text, "순매수 목록의 0원 행은 순매수가 아니다"
    assert "2,992.5억" in text and "-2,992.5억" not in text, "순매도 금액은 양수로 찍는다"
    #  개인 확정(12-04): 삼성전기 50억 순매수, 엑스게이트 3억 순매도.
    assert "50.0억" in _line(text, "삼성전기(009150)")


def test_첫_가집계_입력_전에는_외국인도_확정치다():
    fake, _ = _call_api()
    _, text = _investors(MON_0920, fake)
    assert "12-07 가집계" not in text, "09:30 입력 전 가집계는 오늘 것인지 알 수 없다"
    assert "외국인 · 12-04 확정" in text and "기관 · 12-04 확정" in text
    assert "직전 거래일(12-04) 값입니다" in text, "가집계가 없어도 18시 전이면 직전 거래일이라고 알린다"


def test_직전_거래일_규칙은_시각과_상관없이_머리말에_적는다():
    fake, _ = _call_api()
    for now in (MON_0920, MON_1030, MON_1900):
        _, text = _investors(now, fake)
        assert "거래일 18시 전에는 직전 거래일 값입니다" in text, now


def test_저녁_8시_20분부터는_세_투자자_모두_오늘_확정치다():
    fake, _ = _call_api()
    ok, text = _investors(MON_2020, fake)
    assert ok is True
    for label in ("외국인", "기관", "개인"):
        assert f"{label} · 12-07 확정 (후보 6종목 안의 순위)" in text
    assert "12-07 가집계" not in text and "잠정 (" not in text
    assert "오늘 값이 아니라" not in text, "18시 이후는 오늘 값이다"
    assert "7,875.0억" in _line(text, "SK하이닉스(000660)"), "확정치는 가집계(2,992.5억)와 다르다"
    assert "1,641.0억" in _line(text, "삼성전기(009150)")


@pytest.mark.parametrize("now", [datetime(2026, 12, 7, 18, 0), datetime(2026, 12, 7, 20, 19)])
def test_18시부터_20시_20분_전까지_오늘_값은_잠정이다(now):
    """[2026-12-28 실측] 18:01 값이 20:02 까지 그대로다가 20:12 에 189종목 중 185종목이 바뀌었다.
    12-29 에는 20:10 과 20:15 두 번 바뀌고 20:40 까지 그대로였다."""
    fake, _ = _call_api()
    _, text = _investors(now, fake)
    for label in ("외국인", "기관", "개인"):
        assert f"{label} · 12-07 잠정 (후보 6종목 안의 순위)" in text
    assert "12-07 확정" not in text


def test_18시가_지나도_오늘_행이_비어_직전_거래일로_매기면_확정이다():
    fake, _ = _call_api()
    inv = {c: rows[1:] for c, rows in INV.items()}
    _, text = _investors(MON_1900, fake, inv=inv)
    assert "외국인 · 12-04 확정" in text and "잠정 (" not in text


def test_휴장일은_가장_최근_거래일_확정치다():
    fake, _ = _call_api()
    inv = {c: rows[1:] for c, rows in INV.items()}           # 토요일 — 마지막 행이 12-04
    _, text = _investors(datetime(2026, 12, 5, 11, 0), fake, inv=inv, holiday=True)
    assert "외국인 · 12-04 확정" in text and "가집계 (" not in text
    assert "오늘 값이 아니라" not in text, "휴장일의 12-04 는 가장 최근 거래일이지 '늦은 값'이 아니다"


def test_가집계를_못_받으면_받지_못했다고_말하고_나머지는_그린다():
    est = {k: v for k, v in EST.items() if k[0] != "1001" or k[1] != "1"}   # 코스닥 외국인만 실패
    fake, _ = _call_api(est=est)
    ok, text = _investors(MON_1030, fake)
    assert ok is True
    assert "외국인: 가집계를 받지 못했습니다" in text
    assert "기관 · 12-07 가집계" in text and "개인 · 12-04 확정" in text


def test_아무_후보도_못_받으면_실패다():
    fake, _ = _call_api(fail=("FHPTJ04400000", "FHPST01710000"))
    ok, text = _investors(MON_1030, fake)
    assert ok is False and "받지 못했습니다" in text


def test_확정치를_못_받은_종목은_빠졌다고_말한다():
    fake, _ = _call_api()
    inv = dict(INV, **{"356680": None})
    _, text = _investors(MON_1900, fake, inv=inv)
    assert "1종목은 투자자 확정치를 받지 못해 순위에서 빠졌습니다" in text
    assert "후보 5종목 안의 순위" in text


def test_18시_전에는_직전_거래일_거래대금_상위를_후보에_더한다():
    """[2026-12-11 실측] 오늘 후보만으로 직전 거래일 확정치를 매기면 그날 개인 순매수 1위를 놓쳤다."""
    fake, _ = _call_api()
    inv = dict(INV, **{"079550": [_inv("20261207", prsn=1), _inv("20261204", prsn=900000)]})
    calls = []
    _, text = _investors(MON_1030, fake, inv=inv, prev_top=[("079550", "LIG디펜스앤에어로스페이스")],
                         prev_calls=calls)
    assert calls == [("20261204", KR._PREV_TOP_N)], "직전 거래일(월요일이면 금요일)로 묻는다"
    assert "개인 · 12-04 확정 (후보 7종목 안의 순위)" in text
    assert "LIG디펜스앤에어로스페이스" in _line(text, "9,000.0억"), "직전 거래일 개인 순매수 1위가 1위로 잡힌다"


def test_직전_거래일_상위를_못_받으면_후보가_줄었다고_말한다():
    fake, _ = _call_api()
    _, text = _investors(MON_1030, fake, prev_top=None)
    assert "직전 거래일 거래대금 상위(KRX)를 받지 못해 후보가 줄었습니다" in text
    assert "개인 · 12-04 확정 (후보 6종목 안의 순위)" in text


def test_18시_이후와_휴장일에는_직전_거래일_상위를_묻지_않는다():
    fake, _ = _call_api()
    calls = []
    _, text = _investors(MON_1900, fake, prev_top=None, prev_calls=calls)
    assert calls == [] and "KRX)를 받지 못해" not in text, "오늘 확정치를 쓸 때는 오늘 후보가 맞는 후보다"
    inv = {c: rows[1:] for c, rows in INV.items()}
    _investors(datetime(2026, 12, 5, 11, 0), fake, inv=inv, holiday=True, prev_calls=calls)
    assert calls == [], "휴장일 후보(마지막 거래일 목록)와 확정치는 같은 날이다"


def test_http_계층이_돌려준_초당_한도는_쉬었다가_다시_묻는다():
    """업종 일봉은 http 계층이 EGW00201 을 재시도 없이 돌려준다 — 안 받아 주면 3개월 조회에서 업종이 빠졌다(12-05)."""
    fake, calls = _index_api()
    seen = set()

    def flaky(url, market, category, action, params=None, tr_id=None, **k):
        params = params or {}
        key = (params.get("FID_INPUT_ISCD"), params.get("FID_INPUT_DATE_2"))
        if key not in seen:
            seen.add(key)
            return {"rt_cd": "1", "msg_cd": "EGW00201", "msg1": "초당 거래건수를 초과하였습니다."}
        return fake(url, market, category, action, params=params, tr_id=tr_id)

    with patch.object(KR.time, "sleep", lambda s: None):
        _, text = _sectors(["4", ""], flaky)
    assert "1개 업종은 일봉을 받지 못해" in text, "실패는 원래 실패하는 1006 하나뿐이어야 한다"


def test_재시도는_http_계층에도_맡긴다():
    """retries=0 이면 첫 EGW00201 에 http 계층이 '최종 실패' 경고를 화면에 찍는다(12-05 실측)."""
    fake, calls = _call_api()
    seen = []
    with patch.object(api, "call_api", lambda *a, **k: (seen.append(k.get("retries")), fake(*a, **k))[1]), \
         patch.object(api, "get_investor_trend", lambda c: INV.get(c)), \
         patch.object(api, "is_holiday_on", lambda d: False):
        _render(KR.show_investor_rankings, now=MON_1030)
    assert seen and all(r and r > 0 for r in seen)


def test_확정치는_여러_종목을_동시에_묻고_후보_순서를_지킨다():
    """하나씩 물으면 263종목에 40초가 걸렸다(12-28 장중 실측)."""
    both = threading.Barrier(2, timeout=5)       # 두 종목이 함께 들어와야 풀린다
    done = []

    def trend(code):
        both.wait()
        return INV.get(code)
    with patch.object(api, "get_investor_trend", trend), \
         patch.object(config, "analysis_max_workers", lambda: 2):
        rows, base, failed = KR._settled_rows(["009150", "없는종목", "000660", "005930"], False, "20261207",
                                              lambda: done.append(threading.current_thread()))
    assert list(rows) == ["009150", "000660", "005930"] and base == "20261207" and failed == 1
    assert done == [threading.main_thread()] * 4, "진행바는 화면 스레드에서만 움직인다"


@pytest.mark.parametrize("now, holiday, basis, retail", [
    (datetime(2026, 12, 7, 8, 50), False, "12-04 확정", "2.28조"),       # 개장 전의 오늘 행은 쓰지 않는다
    (datetime(2026, 12, 7, 10, 30), False, "12-07 장중", "5,237.5억"),
    (datetime(2026, 12, 7, 15, 30), False, "12-07 잠정", "5,237.5억"),
    (datetime(2026, 12, 7, 20, 20), False, "12-07 확정", "5,237.5억"),
])
def test_시장_전체_순매수를_순위_표_위에_기준과_함께_보인다(now, holiday, basis, retail):
    fake, calls = _call_api()
    _, text = _investors(now, fake, holiday=holiday)
    head = _line(text, "코스피 전체")
    assert f"코스피 전체 · {basis}" in head and f"코스닥 전체 · {basis}" in head
    assert text.index("코스피 전체") < text.index("외국인 · ")
    assert retail in _line(text, "개인", "█")
    assert [p["FID_INPUT_ISCD_1"] for t, p in calls if t == "FHPTJ04040000"] == ["KSP", "KSQ"], "빠지면 한투가 거부한다"


def test_매도_막대는_이름_왼쪽_매수_막대는_오른쪽이고_길이는_두_시장이_같은_자다():
    fake, _ = _call_api()
    _, text = _investors(MON_2020, fake)
    frgn, prsn = (_line(text, n, "█") for n in ("외국인", "개인"))
    kospi, kosdaq = frgn.split("외국인")[0], frgn.split("외국인")[2]
    assert "4,179.9억" in kospi and "1,697.3억" in kosdaq
    assert prsn.index("개인") < prsn.index("5,237.5억") and prsn.index("1,779.5억") < prsn.rindex("개인")
    assert prsn.split("5,237.5억")[0].count("█") == 12, "가장 큰 금액이 막대 끝까지 찬다"
    assert kosdaq.count("█") == 4, "1,697억 / 5,237억 × 12칸 ≈ 4칸"
    assert "…" not in frgn + prsn and max(cell_len(x.rstrip()) for x in (frgn, prsn)) <= 135


def test_집계가_아직_없는_오늘_행은_0원으로_찍지_않고_직전_거래일을_보인다(monkeypatch):
    for blank in ({"stck_bsop_date": "20261207", "prsn_ntby_tr_pbmn": "", "frgn_ntby_tr_pbmn": "",
                   "orgn_ntby_tr_pbmn": ""}, _inv("20261207")):
        monkeypatch.setitem(FLOW, "0001", [blank, _inv("20261204", prsn=-2284946, frgn=529956, orgn=1803778)])
        fake, _ = _call_api()
        _, text = _investors(MON_1030, fake)
        assert "코스피 전체 · 12-04 확정" in text and "코스닥 전체 · 12-07 장중" in text


def test_시장_합계를_못_받으면_말하고_순위는_그린다():
    fake, _ = _call_api(fail=("FHPTJ04040000",))
    ok, text = _investors(MON_2020, fake)
    assert ok is True and "외국인 · 12-07 확정" in text
    assert "코스피 전체: 투자자 합계를 받지 못했습니다" in text and "코스닥 전체: 투자자 합계를 받지 못했습니다" in text


def test_긴_종목명도_종목_코드까지_보인다():
    names = {"445680": "큐리옥스바이오시스템즈", "079550": "LIG디펜스앤에어로스페이스"}
    _, text = _render(KR.print_investor_table, "기관 · 12-28 가집계", [("445680", 6.1e8)], [("079550", 5e8)],
                      names, set(), set())
    assert "큐리옥스바이오시스템즈(445680)" in text and "LIG디펜스앤에어로스페이스(079550)" in text
    assert max(cell_len(ln) for ln in text.splitlines()) <= 135


def test_투자자_표는_135열을_넘지_않는다():
    fake, _ = _call_api()
    _, text = _investors(MON_1030, fake)
    assert max(len(ln) for ln in text.splitlines()) <= 135
    assert "…" not in text


# ---------------------------------------------------------------------------
# 업종 순위
# ---------------------------------------------------------------------------
def _master(market):
    rows = {
        "KOSPI": [("005930", "삼성전자", "ST", "0027", "0013", 11751020),
                  ("000660", "SK하이닉스", "ST", "0027", "0013", 9449903),
                  ("105560", "KB금융", "ST", "0021", "0000", 600000),
                  ("069500", "KODEX 200", "EF", "0000", "0000", 1)],
        "KOSDAQ": [("247540", "에코프로비엠", "ST", "1009", "1028", 102775),
                   ("196170", "알테오젠", "ST", "1006", "0000", 134881),
                   ("900001", "업종없음", "ST", "0000", "0000", 100)],
    }[market]
    return [{"code": c, "name": n, "grp": g, "lcls": l, "mcls": m, "marcap_eok": e} for c, n, g, l, m, e in rows]


SECTOR_NAMES = {"0027": "제조", "0013": "전기·전자", "0021": "금융", "1009": "제조", "1028": "전기·전자",
                "1006": "일반서비스", "0001": "종합", "1001": "KOSDAQ"}
GROWTH = {"0013": 0.02, "0027": 0.01, "0021": -0.01, "1009": 0.0, "1028": 0.03,   # 1006 은 조회 실패
          "0001": 0.005, "1001": -0.002}


def _weekdays_back(start, n):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.strftime("%Y%m%d"))
        d -= timedelta(days=1)
    return out


def _index_api(today="20261207", fake_today_row=False):
    """업종 일봉 흉내 — FID_INPUT_DATE_2 이하 최신 50행. 종가 = 100·(1+g)^(경과일)."""
    dates = _weekdays_back(datetime.strptime(today, "%Y%m%d") - (timedelta(days=1) if fake_today_row else timedelta()), 130)
    calls = []

    def fake(url, market, category, action, params=None, tr_id=None, **k):
        assert tr_id == "FHKUP03500100"
        params = params or {}
        code, end = params["FID_INPUT_ISCD"], params["FID_INPUT_DATE_2"]
        calls.append(code)
        if code not in GROWTH:
            return {"rt_cd": "1", "msg_cd": "X", "msg1": "실패"}
        g = GROWTH[code]
        rows = [{"stck_bsop_date": d, "bstp_nmix_prpr": f"{100 * (1 + g) ** (130 - i):.4f}", "acml_tr_pbmn": "2108598"}
                for i, d in enumerate(dates)]
        if fake_today_row:                       # 개장 전: 오늘 행 = 전일 종가 그대로
            rows = [dict(rows[0], stck_bsop_date=today)] + rows
        rows = [r for r in rows if r["stck_bsop_date"] <= end][:50]
        return {"rt_cd": "0", "output1": {"hts_kor_isnm": SECTOR_NAMES[code]}, "output2": rows}
    return fake, calls


def _sectors(answers, fake, before_open=False, quotes=None):
    with patch.object(api, "call_api", fake), \
         patch.object(analysis, "_get_master_stock_list", _master), \
         patch.object(api, "_before_krx_regular_open", lambda: before_open), \
         patch.object(api, "get_multi_current_prices", lambda codes: quotes), \
         patch("modules.manage.kis_rankings.Prompt.ask", side_effect=answers):
        return _render(KR.show_sector_rankings, now=datetime(2026, 12, 7, 10, 30))


def test_업종_순위는_등락률순이고_분류를_적는다():
    fake, _ = _index_api()
    ok, text = _sectors(["1", ""], fake)
    assert ok is True
    order = [ln for ln in text.splitlines() if "%" in ln and ("코스피 " in ln or "코스닥 " in ln) and "지수" not in ln]
    assert [("+3.00%" in order[0]), ("+2.00%" in order[1]), ("-1.00%" in order[-1])] == [True, True, True]
    assert "코스닥 중 · 제조" in order[0] and "전기·전자" in order[0]
    assert "코스피 대" in _line(text, "금융", "%")
    assert "1개 업종은 일봉을 받지 못해 빠졌습니다: 1006" in text
    assert "업종 코드가 없는 주권 1종목" in text, "ETF 는 세지 않는다"
    assert "12-07 기준 · 전 거래일 종가 대비" in text
    assert max(len(ln) for ln in text.splitlines()) <= 135


def test_네_기간_등락률을_한_줄에_보인다():
    """기간 하나만 보이면 꾸준히 오른 업종과 급락 뒤 반등한 업종이 구분되지 않는다."""
    fake, calls = _index_api()
    _, text = _sectors(["1", ""], fake)
    line = _line(text, "전기·전자", "코스피 중")
    pos = [line.index(f"{(1.02 ** n - 1) * 100:+.2f}%") for n in (1, 5, 21, 63)]
    assert pos == sorted(pos), "1일·1주·1개월·3개월 순서"
    assert calls.count("0013") == 2, "한 번에 50행이라 64행이 필요한 3개월은 두 번 부른다"


def test_고른_기간의_등락률순으로_세운다():
    """1일은 반등(+), 3개월은 급락(−)인 업종이 기간에 따라 자리를 바꾼다."""
    base, _ = _index_api()

    def fake(*a, params=None, **k):
        res = base(*a, params=params, **k)
        if params["FID_INPUT_ISCD"] == "0021" and res["rt_cd"] == "0":
            for r in res["output2"]:             # 금융: 오늘만 +10%, 그 전에는 줄곧 두 배 값
                r["bstp_nmix_prpr"] = "110" if r["stck_bsop_date"] == "20261207" else (
                    "100" if r["stck_bsop_date"] >= "20261130" else "200")
        return res

    def rank(pick):
        _, text = _sectors([pick, ""], fake)
        return _line(text, "금융", "%").split()[0], text
    first, text = rank("1")
    assert first == "1" and "1일 등락률순" in text
    last, text = rank("4")
    assert last == "5" and "3개월 등락률순" in text and "63거래일 전 종가 대비" in text


@pytest.mark.parametrize("pick, label", [("1", "1일"), ("3", "1개월")])
def test_기준_기간의_열_제목만_노란색이다(pick, label):
    fake, _ = _index_api()
    buf = io.StringIO()
    console = Console(file=buf, force_terminal=True, color_system="256", width=135, theme=config.CONSOLE_THEME)
    with patch.object(api, "call_api", fake), \
         patch.object(analysis, "_get_master_stock_list", _master), \
         patch.object(api, "_before_krx_regular_open", lambda: False), \
         patch.object(KR, "_my_codes", lambda: (set(), set())), \
         patch.object(config, "console", console), \
         patch("modules.manage.kis_rankings.Prompt.ask", side_effect=[pick, ""]):
        KR.show_sector_rankings(now=MON_1030)
    header = next(ln for ln in buf.getvalue().splitlines() if "▼" in ln)
    yellow = f"38;5;{VIVID_256[3]}m"
    assert header.count(yellow) == 1 and header.split(yellow)[1].startswith(f"{label} ▼")


def test_코스피_코스닥_지수를_순위_없는_기준_줄로_맨_위에_둔다():
    fake, _ = _index_api()
    _, text = _sectors(["1", ""], fake)
    rows = [ln for ln in text.splitlines() if "%" in ln]
    assert rows[0].split()[:2] == ["코스피", "지수"] and "+0.50%" in rows[0]
    assert rows[1].split()[:2] == ["코스닥", "지수"] and "-0.20%" in rows[1]
    assert rows[2].split()[0] == "1", "업종 번호는 지수와 상관없이 1부터"


def test_지수를_못_받으면_말하고_업종은_그린다():
    base, _ = _index_api()

    def fake(*a, params=None, **k):
        if params["FID_INPUT_ISCD"] == "1001":
            return {"rt_cd": "1", "msg_cd": "X", "msg1": "실패"}
        return base(*a, params=params, **k)
    ok, text = _sectors(["1", ""], fake)
    assert ok is True and "코스닥 지수를 받지 못해" in text
    assert "1개 업종은 일봉을 받지 못해" in text, "지수 실패를 업종 실패로 세지 않는다"


def test_둘째_조회만_실패하면_3개월_칸만_비운다():
    """1일 순위를 보려는데 3개월용 추가 조회가 실패했다고 업종이 통째로 빠지면 안 된다."""
    base, _ = _index_api()

    def fake(*a, params=None, **k):
        if params["FID_INPUT_ISCD"] == "0013" and params["FID_INPUT_DATE_2"] != "20261207":
            return {"rt_cd": "1", "msg_cd": "X", "msg1": "실패"}
        return base(*a, params=params, **k)
    _, text = _sectors(["1", ""], fake)
    line = _line(text, "전기·전자", "코스피 중")
    assert "+2.00%" in line and line.count("%") == 3 and " - " in line
    assert "'-'" in text, "빈칸의 뜻을 밝힌다"
    _, text = _sectors(["4", ""], fake)
    assert "2개 업종은 일봉을 받지 못해" in text, "고른 기간을 못 재면 순위에 넣을 수 없다"


def test_개장_전_가짜_당일_봉은_버린다():
    fake, _ = _index_api(fake_today_row=True)
    _, text = _sectors(["1", ""], fake, before_open=True)
    assert "+3.00%" in text, "전일 종가를 복사한 오늘 행을 쓰면 등락률이 0%로 굳는다"
    assert "12-04 기준" in text


def test_업종을_고르면_구성_종목을_시총순으로_보인다():
    fake, _ = _index_api()
    ok, text = _sectors(["1", "2"], fake, quotes={"005930": {"prdy_ctrt": "-3.88"}})
    assert ok is True
    lines = text.splitlines()
    i = next(k for k, ln in enumerate(lines) if "삼성전자(005930)" in ln)
    j = next(k for k, ln in enumerate(lines) if "SK하이닉스(000660)" in ln)
    assert i < j, "시가총액순"
    assert "1,175.10조" in lines[i] and "-3.88%" in lines[i] and "보유" in lines[i]
    assert "관심" in lines[j] and "-" in lines[j]
    assert "전기·전자 구성 종목 (시가총액순 상위 2/2)" in text


def test_마스터를_못_읽으면_업종_목록을_만들_수_없다고_말한다():
    fake, _ = _index_api()
    with patch.object(api, "call_api", fake), \
         patch.object(analysis, "_get_master_stock_list", lambda m: []), \
         patch("modules.manage.kis_rankings.Prompt.ask", side_effect=["1"]):
        ok, text = _render(KR.show_sector_rankings)
    assert ok is False and "업종 목록을 만들 수 없습니다" in text
