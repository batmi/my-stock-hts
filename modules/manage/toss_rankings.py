# modules/manage/toss_rankings.py
"""[6-9] 투자자 순매수 · 섹터 순위 (토스 Open API 1.2.28). 한투 모드는 kis_rankings 가 같은 자리를 채운다.

- 투자자별 순매수·순매도 상위: 외국인·기관·개인 각각, KRX·NXT 통합 거래액. 맨 위에 코스피·코스닥 시장 전체의
  순매수를 막대로 둔다(시장 지표 투자자별 매매대금 — 이쪽은 KRX 만이다)
- 섹터 등락 순위: 토스 자체 섹터 분류의 기간 등락률 상위 30 → 구성 종목(시가총액순). 한투판처럼 네 기간
  등락률과 코스피·코스닥 지수를 한 표에 둔다. 순위 API 는 고른 기간 하나만 주므로 나머지는 섹터 상세로 채운다.

[화면 전용이다 — 판단에 넣지 않는다]
 · 투자자 랭킹은 **최신 영업일만** 준다(과거 날짜 조회 없음). 과거를 못 받으니 백테스트로 검증할 수
   없고, 진입 필터는 같은 차단율의 무작위 대조로만 채택한다([[entry-filter-random-control]]).
 · 섹터는 토스 자체 분류이고 **현재 분류만** 준다(과거 소속 없음). 방어주 배제·탐색 업종은 DART
   업종코드(KSIC 11차)로 감사했으므로 이 분류로 바꾸면 그 근거가 무효가 된다.
 · 투자자마다 기준 시각(rankedAt)이 다르다 — 외국인·기관은 장중 잠정치, 개인은 정규장 종료 후에 나오고
   그 전에는 직전 영업일 값이다. 20시경까지 NXT 반영으로 바뀐다. 그래서 표마다 기준 시각을 적는다.
"""
import logging

from rich import box
from rich.progress import BarColumn, Progress, SpinnerColumn, TextColumn
from rich.prompt import Prompt
from rich.table import Table

import api
import config
from core import utils

logger = logging.getLogger(__name__)

_INVESTORS = (("foreigner", "외국인"), ("institution", "기관"), ("individual", "개인"))
_DURATIONS = (("1", "1d", "1일"), ("2", "1w", "1주"), ("3", "1mo", "1개월"), ("4", "3mo", "3개월"))
_FLOW_BAR = 12                         # 시장 전체 순매수 막대의 최대 길이(칸)
_LABEL_WIDTH = 34                      # '종목명(코드)' 칸 — 주권 2,729개 중 2개만 넘친다(2026-12-28)
_DEPTH_LABEL = {0: "대", 1: "중", 2: "소"}


def available():
    """이 화면을 쓸 수 있는 모드인가(메뉴 회색 판단용).

    토스 모드는 토스 순위 API, 한투 시세 키가 있는 모드(2 실전 · 1 가상투자는 VIRT 키를 real 슬롯에
    넣는다)는 한투판(kis_rankings)을 쓴다. 키가 없으면 어느 쪽도 부를 수 없다.
    """
    s = config.session
    return bool(getattr(s, 'is_toss', False) or getattr(s, 'real_app_key', ''))


def _num(v):
    """토스 수치(문자열 decimal) → float. 못 읽으면 None — 0 은 '값이 0'이라는 사실이다."""
    if v is None:
        return None
    try:
        return float(str(v).replace(',', ''))
    except (TypeError, ValueError):
        return None


def _won(v):
    """원 → 1조 이상은 '2.41조', 아래는 '3,864.9억'. 모르면 '-' (0 으로 찍으면 '거래가 없었다'가 된다)."""
    n = _num(v)
    if n is None:
        return "-"
    return f"{n / 1e12:,.2f}조" if abs(n) >= 1e12 else f"{n / 1e8:,.1f}억"


def _label(code, names):
    """'삼성전자(005930)'. 이름을 모르면 코드만 — '402340(402340)'처럼 두 번 찍지 않는다."""
    name = names.get(code)
    return f"{name}({code})" if name and name != code else code


def _rate(v):
    """소수 비율 → '+1.79%'(오름 빨강·내림 파랑, 한국식). 모르면 '-'."""
    n = _num(v)
    if n is None:
        return "[dim]-[/dim]"
    color = "red" if n > 0 else ("blue" if n < 0 else "white")
    return f"[{color}]{n * 100:+.2f}%[/{color}]"


def _when(ts):
    """'2026-10-20T15:41:19+09:00' → '10-20 15:41'. 없으면 '제공 안 됨'."""
    s = str(ts or "")
    return f"{s[5:10]} {s[11:16]}" if len(s) >= 16 else "제공 안 됨"


def _my_codes():
    """(관심종목 코드 집합, 보유종목 코드 집합). 보유 조회가 실패하면 보유 표시만 뺀다."""
    watch = {str(s.get("code")) for s in config.session.stock_data.get("stocks_kr", []) if s.get("code")}
    held = set()
    try:
        rows, _ = api.get_domestic_balance()
        held = {str(r.get('pdno') or '').strip() for r in (rows or []) if r.get('pdno')}
    except Exception as e:      # 표시 보조 정보 — 실패해도 표는 그린다
        logger.debug(f"[토스 순위] 보유 종목 조회 실패(표식만 생략): {e}")
    return watch, held


def _progress():
    """조회 단계 진행바 — 다른 6-x 화면(재무 스냅샷·공시)과 같은 모양. 끝나면 지운다."""
    return Progress(SpinnerColumn(), TextColumn("[progress.description]{task.description}"),
                    BarColumn(), TextColumn("[progress.percentage]{task.percentage:>3.0f}%"),
                    console=config.console, transient=True)


def _mark(code, watch, held):
    if code in held:
        return "[bold magenta]보유[/bold magenta]"
    if code in watch:
        return "[cyan]관심[/cyan]"
    return ""


def _dict_rows(v):
    """항목이 모두 dict 인 list 면 그대로, 아니면 None(해석 불가). 형태가 어긋난 응답을 예외로 올리면
    메인 루프가 '시스템 오류' 경보를 낸다 — 화면 전용 메뉴라 '해석하지 못했다'고 말하고 끝낸다."""
    if isinstance(v, list) and all(isinstance(r, dict) for r in v):
        return v
    return None


def _investor_block(blk):
    """투자자 블록 → (rankedAt, 순매수, 순매도). 형태가 어긋나면 None — 빈 목록('제공 안 함')과 다르다."""
    if not isinstance(blk, dict):
        return None
    buys = _dict_rows(blk.get('netBuyRankings') or [])
    sells = _dict_rows(blk.get('netSellRankings') or [])
    if buys is None or sells is None:
        return None
    return blk.get('rankedAt'), buys, sells


def _names(symbols):
    try:
        return api._toss_name_map(list(symbols))
    except Exception as e:
        logger.debug(f"[토스 순위] 종목명 조회 실패: {e}")
        return {}


def _market_flows():
    """코스피·코스닥 시장 전체 순매수 [(시장, 기준, {투자자: 원})]. 못 받은 시장은 기준이 None."""
    from brokers import toss_api
    out = []
    for symbol, label in (("KOSPI", "코스피"), ("KOSDAQ", "코스닥")):
        basis, flow = None, {}
        try:
            res = toss_api.get_market_indicator_investor_trading(symbol, count=2)
        except toss_api.TossApiError as e:
            logger.debug(f"[토스 순위] {symbol} 시장 투자자 조회 실패: {e}")
            res = None
        for r in _dict_rows(res.get('records') if isinstance(res, dict) else None) or []:
            sides = {name: r.get(key) if isinstance(r.get(key), dict) else {} for key, name in _INVESTORS}
            nums = {name: (_num(v.get('buyAmount')), _num(v.get('sellAmount'))) for name, v in sides.items()}
            #  아직 집계가 없는 날(모두 0)은 건너뛴다 — 0원으로 찍으면 '거래가 없었다'가 된다.
            if all(None not in v for v in nums.values()) and any(b or s for b, s in nums.values()):
                basis, flow = f"기준 {_when(r.get('updatedAt'))}", {n: b - s for n, (b, s) in nums.items()}
                break
        out.append((label, basis, flow))
    return out


def print_market_flows(flows):
    """시장 전체 순매수 — 가운데 투자자 이름, 왼쪽 매도(파랑)·오른쪽 매수(빨강) 막대. 한투판도 쓴다.

    막대 길이는 두 시장이 같은 자를 쓴다(가장 큰 금액이 _FLOW_BAR 칸)."""
    top = max((abs(v) for _, _, flow in flows for v in flow.values()), default=0)
    panels = Table.grid(padding=(0, 6, 0, 0))
    cells = []
    for label, basis, flow in flows:
        if basis is None:
            cells.append(f"[red]{label} 전체: 투자자 합계를 받지 못했습니다.[/red]")
            continue
        t = Table(title=f"[bold yellow]{label} 전체[/] · {basis}", box=box.SIMPLE_HEAVY, show_edge=False)
        t.add_column("매도", justify="right", width=10 + _FLOW_BAR, no_wrap=True, header_style="bold blue")
        t.add_column("", justify="center", width=6, no_wrap=True)
        t.add_column("매수", justify="left", width=10 + _FLOW_BAR, no_wrap=True, header_style="bold red")
        for _, name in _INVESTORS:
            v = flow[name]
            half = max(1, round(abs(v) / top * _FLOW_BAR * 2)) if v else 0
            full, odd = "█" * (half // 2), half % 2
            t.add_row(f"[blue]{_won(-v)} {'▐' * odd}{full}[/blue]" if v < 0 else "", name,
                      f"[red]{full}{'▌' * odd} {_won(v)}[/red]" if v > 0 else "")
        cells.append(t)
    panels.add_row(*cells)
    config.console.print(panels, "")


def show_investor_rankings(count=15):
    """외국인·기관·개인 순매수/순매도 상위 표(투자자마다 하나). 폭 ≈ 120열."""
    from brokers import toss_api
    config.console.print("\n[bold cyan][투자자별 순매수·순매도 상위] (토스 · KRX+NXT 통합 거래액)[/bold cyan]")
    config.console.print("[dim]최신 영업일만 제공됩니다. 외국인·기관은 장중 잠정치, 개인은 정규장 종료 후 "
                         "집계이며 20시경까지 바뀔 수 있습니다.[/dim]\n")
    #  순위 → 종목명 → 보유 잔고 → 시장 전체 합계를 차례로 부른다.
    with _progress() as progress:
        task = progress.add_task("[cyan]투자자별 순위 조회 중...[/cyan]", total=4)
        try:
            res = toss_api.get_investor_trading_rankings(count=count)
        except toss_api.TossApiError as e:
            config.console.print(f"[red]투자자별 순위를 받지 못했습니다: {e}[/red]")
            return False
        progress.advance(task)
        if not isinstance(res, dict):
            config.console.print("[red]투자자별 순위 응답을 해석하지 못했습니다 — '순위 없음'이 아닙니다.[/red]")
            return False

        blocks = {key: _investor_block(res.get(key) or {}) for key, _ in _INVESTORS}
        symbols = [r.get('symbol') for b in blocks.values() if b for r in b[1] + b[2]]
        names = _names(s for s in symbols if s)
        progress.advance(task)
        watch, held = _my_codes()
        progress.advance(task)
        flows = _market_flows()
        progress.advance(task)

    print_market_flows(flows)
    for key, label in _INVESTORS:
        blk = blocks[key]
        if blk is None:
            config.console.print(f"[red]{label}: 응답을 해석하지 못했습니다 — '순위 없음'이 아닙니다.[/red]\n")
            continue
        ranked_at, buys, sells = blk
        if not buys and not sells:
            config.console.print(f"[yellow]{label}: 지금은 토스가 이 투자자 순위를 제공하지 않습니다.[/yellow]\n")
            continue
        print_investor_table(f"{label} · 기준 {_when(ranked_at)}",
                             [(str(b.get('symbol') or ''), b.get('netBuyAmount')) for b in buys],
                             [(str(s.get('symbol') or ''), s.get('netSellAmount')) for s in sells],
                             names, watch, held)
    return True


def print_investor_table(title, buys, sells, names, watch, held):
    """순매수·순매도를 나란히 놓은 표 하나. buys/sells = [(종목코드, 원 금액)] — 한투판(kis_rankings)도 쓴다."""
    #  같은 모양의 표가 셋 이어져 제목의 투자자 이름('이름 · 기준')만 노란 글씨로 띄운다.
    name, _, basis = title.partition(" · ")
    title = f"[bold yellow]{name}[/] · {basis}"
    table = Table(title=title, title_justify="left", box=box.SIMPLE_HEAVY, header_style="bold")
    table.add_column("#", justify="right", width=3)
    table.add_column("순매수 종목", width=_LABEL_WIDTH, no_wrap=True)
    table.add_column("금액", justify="right", width=10)
    table.add_column("", width=4)
    table.add_column("순매도 종목", width=_LABEL_WIDTH, no_wrap=True)
    table.add_column("금액", justify="right", width=10)
    table.add_column("", width=4)
    for i in range(max(len(buys), len(sells))):
        bc, ba = buys[i] if i < len(buys) else ("", None)
        sc, sa = sells[i] if i < len(sells) else ("", None)
        table.add_row(
            str(i + 1),
            _label(bc, names) if bc else "",
            f"[red]{_won(ba)}[/red]" if bc else "",
            _mark(bc, watch, held),
            _label(sc, names) if sc else "",
            f"[blue]{_won(sa)}[/blue]" if sc else "",
            _mark(sc, watch, held))
    config.console.print(table)


def _sector_index():
    """{sectorId: (depth, parent_name)} — 섹터 랭킹 응답에는 계층이 없어 목록으로 채운다. 실패 시 빈 dict."""
    from brokers import toss_api
    try:
        res = toss_api.get_sectors()
    except toss_api.TossApiError as e:
        logger.debug(f"[토스 섹터] 목록 조회 실패(분류 표시 생략): {e}")
        return {}
    rows = res.get('sectors') if isinstance(res, dict) else None
    if not isinstance(rows, list):
        logger.debug(f"[토스 섹터] 목록 응답을 해석하지 못함(분류 표시 생략): {type(res).__name__}")
        return {}
    by_id = {str(r.get('sectorId')): r for r in rows if isinstance(r, dict)}
    out = {}
    for sid, r in by_id.items():
        parent = by_id.get(str(r.get('parentSectorId'))) if r.get('parentSectorId') else None
        out[sid] = (r.get('depth'), (parent or {}).get('name', ''))
    return out


def _show_sector_stocks(sector_id, sector_name, watch, held, limit=20):
    from brokers import toss_api
    with _progress() as progress:
        task = progress.add_task(f"[cyan]{sector_name} 구성 종목 조회 중...[/cyan]", total=1)
        try:
            res = toss_api.get_sector_stocks(sector_id, "KR")
        except toss_api.TossApiError as e:
            config.console.print(f"[red]구성 종목을 받지 못했습니다: {e}[/red]")
            return
        progress.advance(task)
    stocks = _dict_rows(res.get('stocks')) if isinstance(res, dict) else None
    if stocks is None:
        config.console.print("[red]구성 종목 응답을 해석하지 못했습니다 — '종목 없음'이 아닙니다.[/red]")
        return
    if not stocks:
        config.console.print(f"[yellow]{sector_name}: 국내 구성 종목이 없습니다.[/yellow]")
        return
    table = Table(title=f"{sector_name} 구성 종목 (시가총액순 상위 {min(limit, len(stocks))}/{len(stocks)})",
                  title_justify="left", box=box.SIMPLE_HEAVY, header_style="bold")
    table.add_column("#", justify="right", width=3)
    table.add_column("종목", width=_LABEL_WIDTH, no_wrap=True)
    table.add_column("시가총액", justify="right", width=10)
    table.add_column("거래대금(당일)", justify="right", width=14)
    table.add_column("", width=4)
    for i, s in enumerate(stocks[:limit]):
        code = str(s.get('symbol') or '')
        table.add_row(str(i + 1), _label(code, {code: s.get('name')}), _won(s.get('marketCapitalization')),
                      _won(s.get('tradingAmount')), _mark(code, watch, held))
    config.console.print(table)


def _sector_rates(sector_id):
    """섹터 상세 → {duration: 등락률(데이터가 없는 기간은 None)}. 받지 못했거나 해석 못 하면 None."""
    from brokers import toss_api
    try:
        res = toss_api.get_sector(sector_id, "KR")
    except toss_api.TossApiError as e:
        logger.debug(f"[토스 섹터] {sector_id} 상세 조회 실패: {e}")
        return None
    perf = res.get('performance') if isinstance(res, dict) else None
    rows = _dict_rows(perf.get('changeRates')) if isinstance(perf, dict) else None
    if rows is None:
        return None
    return {r.get('duration'): _num(r.get('changeRate')) for r in rows}


def _index_rates(code):
    """지수 일봉 → {거래일 수: 등락률}(한투판과 같은 계산). 일봉을 못 받으면 None."""
    from modules.manage.kis_rankings import _period_rates
    df = api.get_domestic_index_chart(code)
    if df is None or df.empty:
        return None
    series = [(d, c, None) for d, c in zip(df['date'], df['close']) if c > 0]
    return _period_rates(series[::-1]) if series else None


def show_sector_rankings():
    """토스 섹터(대·중분류)의 네 기간 등락률을 고른 기간 상위순으로 → 번호를 고르면 구성 종목. 폭 ≈ 120열."""
    from brokers import toss_api
    from modules.manage.kis_rankings import _DURATIONS as _INDEX_DAYS, _INDICES
    config.console.print("\n[bold cyan][섹터 등락 순위] (토스 자체 섹터 분류 · 국내)[/bold cyan]")
    config.console.print("[dim]토스 분류이며 한 종목이 여러 섹터에 속합니다. 현재 분류만 제공되어 매매 판단"
                         "(방어주 배제 등)에는 쓰지 않습니다.[/dim]\n")
    keys = [k for k, _, _ in _DURATIONS]
    menu = "  ".join(f"[{k}] {lab}" for k, _, lab in _DURATIONS)
    config.console.print(menu)
    pick = Prompt.ask("순위 기준 기간", choices=keys, default="1")
    duration, dlabel = next((d, lab) for k, d, lab in _DURATIONS if k == pick)
    #  순위 → 섹터 분류 → 보유 잔고(표식용) → 지수 → 섹터마다 상세. 기간 질문은 진행바 앞에 둔다.
    with _progress() as progress:
        task = progress.add_task("[cyan]섹터 순위 조회 중...[/cyan]", total=3)
        try:
            res = toss_api.get_sector_rankings("TOP_GAINERS", "KR", duration)
        except toss_api.TossApiError as e:
            config.console.print(f"[red]섹터 순위를 받지 못했습니다: {e}[/red]")
            return False
        progress.advance(task)
        rows = _dict_rows(res.get('rankings')) if isinstance(res, dict) else None
        if rows is None:
            config.console.print("[red]섹터 순위 응답을 해석하지 못했습니다 — '순위 없음'이 아닙니다.[/red]")
            return False
        if not rows:
            config.console.print("[yellow]이 기간에는 집계된 섹터 순위가 없습니다.[/yellow]")
            return True

        rows = rows[:30]
        progress.update(task, total=3 + len(_INDICES) + len(rows),
                        description=f"[cyan]섹터별 기간 등락률 조회 중 ({len(rows)}개)...[/cyan]")
        index = _sector_index()
        progress.advance(task)
        watch, held = _my_codes()
        progress.advance(task)
        indices = []
        for code, label in _INDICES:
            indices.append((label, _index_rates(code)))
            progress.advance(task)
        rates = []
        for r in rows:
            got = _sector_rates(str(r.get('sectorId')))
            #  순위를 매긴 값을 그대로 보인다(상세와 조회 시각이 달라 줄 순서와 어긋날 수 있다). 다만 순위는
            #  데이터가 없는 섹터도 0 으로 주므로, 상세가 '없음'이라고 한 칸은 비운다.
            if got is None or got.get(duration) is not None:
                got = {**(got or {}), duration: _num(r.get('changeRate'))}
            rates.append(got)
            progress.advance(task)

    table = Table(title=f"{dlabel} 등락률 상위 {len(rows)}", title_justify="left", box=box.SIMPLE_HEAVY,
                  header_style="bold")
    table.add_column("#", justify="right", width=3)
    table.add_column("섹터", width=20, no_wrap=True)
    table.add_column("분류", width=16, no_wrap=True)
    for _, d, lab in _DURATIONS:
        table.add_column(f"[bold yellow]{lab} ▼[/]" if d == duration else lab, justify="right", width=9)
    table.add_column(f"거래대금({dlabel})", justify="right", width=15)      # 고른 기간의 누적이다
    table.add_column("시가총액", justify="right", width=10)
    #  지수는 순위에 넣지 않고 맨 위에 둔다 — 섹터가 시장보다 강한지 견주는 기준이다.
    for label, by_days in indices:
        if by_days:
            table.add_row("", f"[bold]{label}[/bold]", "", *[_rate(by_days[n]) for _, _, n in _INDEX_DAYS], "", "")
    table.add_section()
    for r, got in zip(rows, rates):
        depth, parent = index.get(str(r.get('sectorId')), (None, ''))
        cls = _DEPTH_LABEL.get(depth, "")
        if parent:
            cls = f"{cls} · {parent}" if cls else parent
        table.add_row(str(r.get('rank', '')), str(r.get('name', '')), f"[dim]{cls}[/dim]",
                      *[_rate(got.get(d)) for _, d, _ in _DURATIONS], _won(r.get('tradingAmount')),
                      _won(r.get('marketCapitalization')))
    config.console.print(table)
    for label, by_days in indices:
        if not by_days:
            config.console.print(f"[yellow]{label}를 받지 못해 기준 줄에서 빠졌습니다.[/yellow]")
    if any(got.get(d) is None for got in rates for _, d, _ in _DURATIONS) \
            or any(v is None for _, by_days in indices if by_days for v in by_days.values()):
        config.console.print("[yellow]등락률 '-' 는 그 기간 값을 받지 못했거나 토스에 데이터가 없는 칸입니다"
                             "(변동 없음이 아닙니다).[/yellow]")

    choices = [str(r.get('rank')) for r in rows if r.get('rank') is not None]
    while True:
        sel = Prompt.ask("구성 종목을 볼 섹터 번호 [dim](끝내려면 Enter)[/dim]", default="", show_default=False)
        if not sel.strip():
            return True
        if sel.strip() not in choices:
            config.console.print("[yellow]표의 번호를 입력하세요.[/yellow]")
            continue
        r = next(x for x in rows if str(x.get('rank')) == sel.strip())
        _show_sector_stocks(str(r.get('sectorId')), str(r.get('name', '')), watch, held)
        #  한 번 보여 주고 하위 메뉴로 — 구성 종목 표가 섹터 표를 화면 밖으로 밀어내 번호를 다시 볼 수 없다
        #  (6-1 테마 순위의 종목 진단과 같은 흐름).
        return True


def show_toss_rankings():
    """[6-9] 하위 메뉴. 토스 모드는 이 모듈의 화면, 한투 모드는 kis_rankings 의 화면을 연다."""
    if not available():
        config.console.print("[yellow]API 키가 없어 이 화면을 쓸 수 없습니다.[/yellow]")
        return False
    from core import context
    is_toss = bool(getattr(config.session, 'is_toss', False))
    if is_toss:
        show_investors, show_sectors = show_investor_rankings, show_sector_rankings
        title = "투자자 순매수 · 섹터 순위 (토스)"
        items = [("1", "투자자별 순매수·순매도 상위", "Investor Net-Buy Ranking"),
                 ("2", "섹터 등락 순위", "Sector Ranking")]
    else:
        from modules.manage import kis_rankings
        show_investors, show_sectors = kis_rankings.show_investor_rankings, kis_rankings.show_sector_rankings
        title = "투자자 순매수 · 업종 순위 (한투)"
        items = [("1", "투자자별 순매수·순매도 상위", "Investor Net-Buy Ranking"),
                 ("2", "업종 등락 순위", "Industry Ranking")]
    base_len = len(context.USER_ACTION_BREADCRUMB)
    last = "1"
    while True:
        context.USER_ACTION_BREADCRUMB = context.USER_ACTION_BREADCRUMB[:base_len]
        choice = utils.show_menu(title, items, default_choice=last)
        if choice.lower() in ('b', 'q'):
            context.USER_ACTION_BREADCRUMB = context.USER_ACTION_BREADCRUMB[:base_len]
            return True
        names = {k: v for k, v, _ in items}
        if choice not in names:
            continue
        context.USER_ACTION_BREADCRUMB.append(f"[{choice}] {names[choice]}")
        if choice == '1':
            show_investors()
        else:
            show_sectors()
        last = choice
        utils.pause()
