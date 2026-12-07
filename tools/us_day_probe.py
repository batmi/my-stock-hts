#!/usr/bin/env python3
"""미국 23시간 거래(2026-12-07~) 뒤 한투 미국 시세 실측 — 주간 코드(BAQ/BAY/BAA)와 정규 코드(NAS/NYS/AMS) 비교.

읽기 전용이다. 현재가 조회만 하고 주문은 하지 않는다. 운영 DB 도 열지 않는다.

[왜] 거래소 5곳이 ET 21:00~04:00 야간 세션을 열었다(겨울 KST 11:00~18:00, ET 20:00~21:00 = KST 10~11시는
 거래소 휴식). 프로그램은 이 시간대(ET 20:00~04:00 전체)를 '데이마켓'으로 보고 한투 주간 코드(BAQ 등)를
 먼저 묻고, 값이 없으면 정규 코드로 폴백한다(api.us_excd_candidates). 개시 뒤에도 그 순서가 맞는지 모른다.
  ① 주간 코드가 아직 살아 있는 시세를 주는가(값이 움직이는가, 거래량이 쌓이는가)
  ② 정규 코드가 이제 야간 세션 시세를 주는가(종전에는 직전 정규장 종가로 굳어 있었다)
  ③ KST 10~11시(거래소 휴식)에 한투에서 체결이 있는가
 같은 종목을 --interval 초 간격으로 --repeat 번 묻고, 값·거래량이 바뀌었는지로 '살아 있음'을 본다.
 끝에 같은 시각 토스 앱 화면의 현재가를 적어 두면 어느 코드가 실제 시장과 맞는지 가를 수 있다.

언제: 평일 KST 10:00~18:00(서머타임 09:00~17:00). 10~11시에 한 번, 11~18시에 한 번 돌리면 ①~③이 다 나온다.
사용법:
  python tools/us_day_probe.py                       # 기본 7종목, 30초 간격 2회
  python tools/us_day_probe.py --repeat 3 --interval 60
  python tools/us_day_probe.py --symbols MU:NAS,KO:NYS
결과 원문은 logs/us_day_probe_YYYYMMDD_HHMM.json 에도 남는다(분석 요청 시 이 파일을 넘기면 된다).
"""
import argparse
import json
import os
import sys
import tempfile
import time
from datetime import datetime

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402

#  운영 DB 를 열지 않는다 — 시세만 묻는 도구가 스키마 이관 등으로 운영 파일을 건드리지 않게.
config.DB_FILE_PATH = os.path.join(tempfile.mkdtemp(prefix="us_day_probe_"), "probe.db")

import api  # noqa: E402
from core import constants  # noqa: E402
from rich.console import Console  # noqa: E402
from rich.table import Table  # noqa: E402

console = Console()

# 나스닥·뉴욕·아멕스(아카 ETF 포함)를 고루 — 야간 세션 거래가 많은 종목 위주
DEFAULT_SYMBOLS = "NVDA:NAS,AAPL:NAS,TSLA:NAS,QQQ:NAS,KO:NYS,SPY:AMS,SOXL:AMS"
FIELDS = ("last", "base", "rate", "tvol", "ordy")


def _quote(sym, excd):
    r = api.call_api(constants.API_URLS["OVERSEAS"]["QUOTATIONS"]["PRICE"], "overseas", "quotations", "price",
                     params={"AUTH": "", "EXCD": excd, "SYMB": sym}, timeout=5, retries=1)
    out = r.get("output") or {}
    return {"rt_cd": r.get("rt_cd"), "msg": (r.get("msg1") or "").strip(),
            **{f: str(out.get(f, "")).strip() for f in FIELDS}}


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _clock():
    et = api.now_us_eastern()
    try:
        phase = api.us_session_phase()
        day = api.us_day_market_session()
    except Exception as e:      # noqa: BLE001
        phase, day = f"판정 실패: {e}", None
    return {"kst": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "et": et.strftime("%Y-%m-%d %H:%M:%S"),
            "phase": phase, "day_session_date": day}


def main():
    ap = argparse.ArgumentParser(description="미국 23시간 거래 뒤 한투 주간·정규 코드 시세 실측(읽기 전용)")
    ap.add_argument("--symbols", default=DEFAULT_SYMBOLS, help="종목:정규코드 쉼표 목록 (정규코드 NAS/NYS/AMS)")
    ap.add_argument("--repeat", type=int, default=2, help="같은 종목을 몇 번 물을지 (2 이상이어야 '움직임'을 본다)")
    ap.add_argument("--interval", type=int, default=30, help="반복 간격(초)")
    ap.add_argument("--mode", default="2", help="세션 모드 (2=한투 실전, 기본)")
    args = ap.parse_args()

    pairs = []
    for item in args.symbols.split(","):
        sym, _, reg = item.strip().partition(":")
        reg = (reg or "NAS").upper()
        if reg not in api.US_DAY_MARKET_EXCD:
            ap.error(f"정규코드는 NAS/NYS/AMS 중 하나입니다: {item}")
        pairs.append((sym.upper(), reg, api.US_DAY_MARKET_EXCD[reg]))

    config.session.initialize(mode=args.mode)
    if config.session.is_toss or getattr(config.session, "is_paper", False):
        console.print("[red]한투 실전 모드(2)에서만 의미가 있습니다 — 토스·가상 모드는 한투 시세를 묻지 않습니다.[/red]")
        return 1

    record = {"start": _clock(), "symbols": pairs, "samples": []}
    c = record["start"]
    console.print(f"\n[bold]미국 주간 시세 실측[/bold]  KST {c['kst']} · ET {c['et']} · "
                  f"프로그램 판정 [cyan]{c['phase']}[/cyan] (귀속 거래일 {c['day_session_date'] or '-'})\n")

    for n in range(max(1, args.repeat)):
        if n:
            time.sleep(max(1, args.interval))
        clock = _clock()
        rows = {}
        for sym, reg, day in pairs:
            rows[sym] = {"day": _quote(sym, day), "regular": _quote(sym, reg)}
        record["samples"].append({"clock": clock, "rows": rows})

        t = Table(title=f"{n + 1}회차 · KST {clock['kst'][11:]} · ET {clock['et'][11:]} · 판정 {clock['phase']}",
                  title_justify="left")
        for col in ("종목", "코드", "현재가", "기준가", "등락%", "거래량", "주문가능", "응답"):
            t.add_column(col, justify="right" if col in ("현재가", "기준가", "등락%", "거래량") else "left")
        for sym, reg, day in pairs:
            for kind, code in (("day", day), ("regular", reg)):
                q = rows[sym][kind]
                t.add_row(sym if kind == "day" else "", code, q["last"], q["base"], q["rate"], q["tvol"], q["ordy"],
                          "" if q["rt_cd"] == "0" else f"{q['rt_cd']} {q['msg']}"[:30])
        console.print(t)

    # 요약 — 처음과 마지막 회차 사이에 값·거래량이 움직였는가
    first, last = record["samples"][0]["rows"], record["samples"][-1]["rows"]
    summary = {}
    s = Table(title="요약 (처음 ↔ 마지막 회차)", title_justify="left")
    for col in ("종목", "주간 코드", "정규 코드", "두 코드 현재가 차이"):
        s.add_column(col)

    def moved(a, b):
        if not (_num(a["last"]) > 0 and _num(b["last"]) > 0):
            return "값 없음"
        if a["last"] != b["last"] or a["tvol"] != b["tvol"]:
            return "움직임"
        return "멈춤" if len(record["samples"]) > 1 else "1회만 조회"

    for sym, reg, day in pairs:
        d = moved(first[sym]["day"], last[sym]["day"])
        r = moved(first[sym]["regular"], last[sym]["regular"])
        ld, lr = _num(last[sym]["day"]["last"]), _num(last[sym]["regular"]["last"])
        gap = f"{(ld - lr) / lr * 100:+.2f}%" if ld > 0 and lr > 0 else "-"
        summary[sym] = {"day": d, "regular": r, "gap_pct": gap}
        s.add_row(sym, f"{day} {d}", f"{reg} {r}", gap)
    record["summary"] = summary
    console.print(s)

    os.makedirs("logs", exist_ok=True)
    path = os.path.join("logs", f"us_day_probe_{datetime.now().strftime('%Y%m%d_%H%M')}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(record, f, ensure_ascii=False, indent=2)
    console.print(f"\n[dim]원문 저장: {path}[/dim]")
    console.print("[yellow]같은 시각 토스 앱의 현재가를 몇 종목 적어 두면 어느 코드가 실제 시장과 맞는지 가를 수 있습니다.[/yellow]")
    return 0


if __name__ == "__main__":
    sys.exit(main())
