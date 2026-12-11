#!/usr/bin/env python3
"""한투 6-9(투자자 순매수 순위) 실측 — 읽기 전용. 주문은 하지 않고 운영 DB 도 열지 않는다.

modules/manage/kis_rankings.py 가 추정으로 둔 값들을 평일에 재서 고칠 근거를 만든다([[kis-rankings-6-9]]).

  snapshot  종목별 투자자 조회(FHKST01010900)의 최근 두 행과 가집계(FHPTJ04400000) 상위 5를 한 번 받아
            logs/kis_rank_probe_YYYYMMDD.jsonl 에 한 줄 붙인다. 하루에 여러 번 돌려 비교한다.
             · 오늘 행이 언제 채워지고 언제부터 안 바뀌는가 → _SETTLED_HOUR(지금 18)
             · 09:30 첫 입력 전·15:30 이후 가집계가 무엇을 주는가(전일 값? 빈 목록? 오늘 마지막 값?)
  recall    18시 전 확정 표(직전 거래일 확정치로 매긴 순위)가 직전 거래일 실제 순위와 얼마나 맞는가.
            정답 = 직전 거래일 KRX 거래대금 상위 300×2 안의 확정치 상위 15.
            예측 = 화면과 같은 후보(오늘 가집계 8목록 + 오늘 거래대금 상위 30×2 + 직전 거래일 KRX 상위 n×2).
            n=0(2026-12-11 보강 전)·30·50(현행 _PREV_TOP_N)·100 을 함께 보여 준다. 조회 약 650건(1분 남짓).
            결과 원문은 logs/kis_rank_recall_YYYYMMDD_HHMM.json.
            KRX 일별매매정보가 저장소에 없으면 프로그램이 평소 채우는 로컬 저장소(data/krx_openapi.db)에 2건 받아 적재한다.

언제: snapshot 은 평일 09:00~09:30·장중·15:40~18:30 에 여러 번, recall 은 평일 장중(실제 장중 후보로 재야 한다).
사용법:
  python tools/kis_rank_probe.py snapshot
  python tools/kis_rank_probe.py recall                  # 직전 거래일 자동
  python tools/kis_rank_probe.py recall --prev 20261211
2026-12-11 첫 실측 결과는 메모리 kis-rankings-6-9 에 있다(16:13 오늘 행 채워짐, 장후 가집계=오늘 값, 보강 전 재현율 11~14/15).
"""
import argparse
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402

#  운영 DB 를 열지 않는다 — 시세만 묻는 도구가 스키마 이관 등으로 운영 파일을 건드리지 않게.
config.DB_FILE_PATH = os.path.join(tempfile.mkdtemp(prefix="kis_rank_probe_"), "probe.db")

import api  # noqa: E402

SNAPSHOT_CODES = ("005930", "000660", "373220", "005380", "247540", "196170", "035420", "042700")
FLDS = ("prsn", "frgn", "orgn")
COUNT, TRUTH_TOP = 15, 300
VARIANTS = (0, 30, 50, 100)


def _init(mode):
    config.session.initialize(mode=mode)
    if config.session.is_toss or getattr(config.session, "is_paper", False):
        print("한투 실전 모드(2)에서만 의미가 있습니다.")
        sys.exit(1)
    from modules.manage import kis_rankings
    return kis_rankings


def snapshot(kr):
    rec = {"kst": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "trend": {}, "estimate": {}}
    for c in SNAPSHOT_CODES:
        rows = api.get_investor_trend(c)
        rec["trend"][c] = None if rows is None else [
            {"date": r.get("stck_bsop_date"), **{f: r.get(f"{f}_ntby_tr_pbmn") for f in FLDS}} for r in rows[:2]]
    for key, (etc, field, _, _) in kr._ESTIMATE.items():
        for sort, label in (("0", "buy"), ("1", "sell")):
            got = kr._estimate(etc, field, sort)
            rec["estimate"][f"{key}_{label}"] = (None if got is None
                                                 else [(c, round(a / 1e8), n) for c, a, n in got[:5]])
    os.makedirs("logs", exist_ok=True)
    path = os.path.join("logs", f"kis_rank_probe_{datetime.now().strftime('%Y%m%d')}.jsonl")
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    print(f"{rec['kst']}  (단위: 투자자 행 백만원, 가집계 억원)")
    for c, rows in rec["trend"].items():
        print(f"  {c} {rows}")
    for k, v in rec["estimate"].items():
        print(f"  {k:10} {v}")
    print(f"원문 추가: {path}")


def recall(kr, prev_dd):
    from modules import krx_openapi
    prev_dd = prev_dd or api.last_trading_day(datetime.now() - timedelta(days=1))
    universe = krx_openapi.top_by_value(prev_dd, TRUTH_TOP)
    if not universe:
        print(f"KRX {prev_dd} 일별매매정보를 읽지 못했습니다 — 인증키(KRX_OPENAPI_KEY)·게시 시각(08시 이후)을 확인하세요.")
        return 1
    universe = [c for c, _ in universe]

    #  화면(show_investor_rankings)과 같은 후보. 직전 거래일 KRX 상위는 변형별로 따로 더한다.
    cands = []
    for fld, (etc, field, _, _) in kr._ESTIMATE.items():
        for sort in ("0", "1"):
            cands += [c for c, _, _ in (kr._estimate(etc, field, sort) or [])]
    vr, vr_failed = kr._trading_value_top()
    cands = list(dict.fromkeys(cands + [c for c, _ in vr]))
    prev_tops = {n: [c for c, _ in (krx_openapi.top_by_value(prev_dd, n) or [])] if n else [] for n in VARIANTS}

    vals, failed = {}, []
    for c in dict.fromkeys(universe + cands + prev_tops[max(VARIANTS)]):
        rows = api.get_investor_trend(c)
        if rows is None:
            failed.append(c)
            continue
        row = next((r for r in rows if isinstance(r, dict) and str(r.get("stck_bsop_date")) == prev_dd), None)
        if row is not None:
            vals[c] = row

    def rank(codes, fld):
        return kr._settled_rank({c: vals[c] for c in codes if c in vals}, fld, COUNT)

    truth = {}
    for fld, _ in kr._INVESTORS:
        tb, ts = rank(universe, fld)
        truth[f"{fld}_buy"], truth[f"{fld}_sell"] = [c for c, _ in tb], [c for c, _ in ts]

    result = {"kst": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "prev_dd": prev_dd,
              "current_prev_top_n": kr._PREV_TOP_N, "universe": len(universe), "candidates_today": len(cands),
              "failed": failed, "vr_failed": vr_failed, "truth": truth, "variants": {}}
    print(f"{result['kst']} · 직전 거래일 {prev_dd} · 정답 우주 {len(universe)} · 오늘 후보 {len(cands)} · "
          f"조회 실패 {len(failed)} · 거래대금 실패 {vr_failed}")
    print("  표기: 상위15 겹침/상위5 겹침(= 는 1~5위 순서까지 같음)")
    for n in VARIANTS:
        cs = list(dict.fromkeys(cands + prev_tops[n]))
        row = {"n_cands": len(cs), "lists": {}}
        for fld, _ in kr._INVESTORS:
            pb, ps = rank(cs, fld)
            for kind, p in (("buy", pb), ("sell", ps)):
                key, pc = f"{fld}_{kind}", [c for c, _ in p]
                tc = truth[key]
                row["lists"][key] = {"overlap15": len(set(tc) & set(pc)), "top5_overlap": len(set(tc[:5]) & set(pc[:5])),
                                     "top5_same_order": tc[:5] == pc[:5], "missed": [c for c in tc if c not in pc]}
        result["variants"][n] = row
        tag = " (현행)" if n == kr._PREV_TOP_N else (" (보강 전)" if n == 0 else "")
        print(f"  +{n:>3}×2{tag:8} 후보 {len(cs):3}: " + " ".join(
            f"{k}={v['overlap15']}/{v['top5_overlap']}{'=' if v['top5_same_order'] else ''}"
            for k, v in row["lists"].items()))

    os.makedirs("logs", exist_ok=True)
    path = os.path.join("logs", f"kis_rank_recall_{datetime.now().strftime('%Y%m%d_%H%M')}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print(f"원문 저장: {path}")
    return 0


def main():
    ap = argparse.ArgumentParser(description="한투 6-9 투자자 순위 실측(읽기 전용)")
    ap.add_argument("--mode", default="2", help="세션 모드 (2=한투 실전, 기본)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("snapshot", help="오늘 행·가집계 한 번 기록")
    r = sub.add_parser("recall", help="18시 전 확정 표의 직전 거래일 재현율")
    r.add_argument("--prev", help="직전 거래일 YYYYMMDD (기본: 자동)")
    args = ap.parse_args()

    kr = _init(args.mode)
    if args.cmd == "snapshot":
        snapshot(kr)
        return 0
    return recall(kr, args.prev)


if __name__ == "__main__":
    sys.exit(main())
