# modules/manage/watchlist.py
"""[7] 관심 종목 관리 (기존 modules/manage.py).

외부 인터페이스는 패키지(__init__)가 재수출한다.
"""
import logging
from rich.markup import escape
from rich.prompt import Prompt
from rich.table import Table
from rich import box
from rich.progress import Progress, SpinnerColumn, BarColumn, TextColumn
import time
from datetime import datetime
import pandas as pd
import config
from core import context # [추가]
import api
from core import utils
from core import constants
import re
from core import indicators
from modules import analysis
from modules import stock_search

logger = logging.getLogger(__name__)


def _pkg():
    """패키지(modules.manage) 네임스페이스 접근자 — patch('modules.manage.X') 의미론 보존용."""
    import modules.manage as _mg
    return _mg



def show_extended_info(code, is_overseas, basic_output=None):
    # [로그] 상세 정보 조회 시작
    if config.SCREEN_DEBUG_LEVEL in ["TRACE", "DEBUG"]:
        config.console.print(f"[dim cyan][TRACE] 상세/기간별 시세 정보 조회 요청: {code} (Overseas: {is_overseas})[/dim cyan]")

    def _fmt_vol(v):
        val = float(v)
        if val == 0: return "[dim]-[/dim]"
        abs_val = abs(val)
        if abs_val >= 999_950_000_000: return f"{val/1_000_000_000_000:,.1f}T"
        elif abs_val >= 999_950_000: return f"{val/1_000_000_000:,.1f}B"
        elif abs_val >= 999_500: return f"{val/1_000_000:,.1f}M"
        elif abs_val >= 999.5: return f"{val/1_000:,.0f}K"
        return f"{val:,.0f}"

    if not is_overseas:
        if basic_output:
            config.console.print()
            # [수정] 전체 정보 출력 + 그룹화 + 줄무늬 스타일 적용
            table = Table(title="[국내주식] 상세 정보 (전체)", box=box.HORIZONTALS, show_header=True, header_style="dim", border_style="dim")
            table.add_column("항목", justify="left", style="cyan")
            table.add_column("값", justify="right")
            table.add_column("항목", justify="left", style="cyan")
            table.add_column("값", justify="right")
            
            # 그룹 정의 (논리적 순서)
            groups = [
                # 1. 기본/상태
                ["rprs_mrkt_kor_name", "bstp_kor_isnm", "iscd_stat_cls_code", "stck_shrn_iscd", "stac_month", "lstn_stcn", "cpfn", "stck_fcam"],
                # 2. 가격 정보
                ["stck_prpr", "prdy_vrss", "prdy_ctrt", "stck_oprc", "stck_hgpr", "stck_lwpr", "stck_mxpr", "stck_llam", "stck_sdpr"],
                # 3. 거래/수급
                ["acml_vol", "acml_tr_pbmn", "prdy_vrss_vol_rate", "vol_tnrt", "hts_frgn_ehrt", "frgn_ntby_qty", "pgtr_ntby_qty", "whol_loan_rmnd_rate"],
                # 4. 투자지표
                ["hts_avls", "per", "pbr", "eps", "bps", "d250_hgpr", "d250_lwpr", "w52_hgpr", "w52_lwpr"]
            ]

            def _fmt(v, label):
                s = str(v).strip()
                if label.endswith("일자") and len(s) == 8 and s.isdigit(): return f"{s[:4]}/{s[4:6]}/{s[6:]}"
                if s.replace('-','').isdigit(): return f"{int(s):,}"
                return s

            # 전체 키 추적용
            processed_keys = set()
            
            # (1) 그룹별 출력
            for group_keys in groups:
                items = []
                for k in group_keys:
                    if k in basic_output:
                        items.append((k, basic_output[k]))
                        processed_keys.add(k)
                
                if items:
                    for i in range(0, len(items), 2):
                        k1, v1 = items[i]
                        label1 = constants.FIELD_MAP_DOMESTIC.get(k1, k1)
                        k2, v2 = items[i+1] if i+1 < len(items) else ("", "")
                        label2 = constants.FIELD_MAP_DOMESTIC.get(k2, k2) if k2 else ""
                        table.add_row(label1, _fmt(v1, label1), label2, _fmt(v2, label2) if k2 else "")
                    table.add_section()

            # (2) 나머지(기타) 출력
            remaining = []
            for k, v in basic_output.items():
                if k not in processed_keys:
                    remaining.append((k, v))
            
            if remaining:
                for i in range(0, len(remaining), 2):
                    k1, v1 = remaining[i]
                    label1 = constants.FIELD_MAP_DOMESTIC.get(k1, k1)
                    k2, v2 = remaining[i+1] if i+1 < len(remaining) else ("", "")
                    label2 = constants.FIELD_MAP_DOMESTIC.get(k2, k2) if k2 else ""
                    table.add_row(label1, _fmt(v1, label1), label2, _fmt(v2, label2) if k2 else "")

            config.console.print(table)

        # [수정] 기간별 시세 출력 (analysis.py와 동일한 형식 및 로직 적용)
        df = None
        investor_map = {} # [추가]

        # [수정] 단순 조회이므로 status 사용
        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            console=config.console,
            transient=True
        ) as progress:
            progress.add_task("[cyan]기간별 시세 데이터 조회 중...[/cyan]", total=None)
            df = api.get_chart_data(code, is_overseas=False)
            # [추가] 수급 데이터 조회
            try:
                inv_data = api.get_investor_trend(code)
                if inv_data:
                    for item in inv_data:
                        investor_map[item['stck_bsop_date']] = item
                        
                # 외인 소진율 데이터 조회 및 병합 (최근 30일)
                frate_data = api.get_daily_foreign_rate(code)
                if frate_data:
                    for item in frate_data:
                        d_key = item['stck_bsop_date']
                        if d_key in investor_map:
                            investor_map[d_key]['hts_frgn_ehrt'] = item.get('hts_frgn_ehrt')
                        else:
                            investor_map[d_key] = {'hts_frgn_ehrt': item.get('hts_frgn_ehrt')}
                            
                # [추가] 실제 외국인 지분율 역산 로직 (상장주수, 외국인보유수량 기반)
                frgn_rates_map = {}
                cp_res = api.get_current_price_data(code, is_overseas=False)
                if cp_res.get('rt_cd') == '0':
                    out = cp_res['output']
                    lstn_stcn = api.safe_int(out.get('lstn_stcn'))
                    frgn_hldn_qty = api.safe_int(out.get('frgn_hldn_qty'))
                    
                    if lstn_stcn > 0:
                        sorted_dates = sorted(list(investor_map.keys()), reverse=True)
                        current_hldn = frgn_hldn_qty
                        for d_key in sorted_dates:
                            frgn_rates_map[d_key] = (current_hldn / lstn_stcn) * 100
                            # 과거로 가면서 해당 일자의 순매수를 빼줌 (과거 보유량 = 현재 보유량 - 최근 순매수량)
                            f_net = api.safe_int(investor_map[d_key].get('frgn_ntby_qty'))
                            current_hldn -= f_net
            except Exception: pass
        
        if df is not None and not df.empty:
            # 이동평균선 계산
            for w in [5, 20, 60, 120]:
                df[f'ma{w}'] = df['close'].ewm(span=w, adjust=False).mean()

            # 등락폭/등락률 계산
            df['diff'] = df['close'].diff()
            df['rate'] = df['close'].ffill().pct_change(fill_method=None) * 100

            # OBV 및 OBV_MA 계산
            df['OBV'] = indicators.get_obv_full_series(df)
            df['OBV_MA'] = df['OBV'].ewm(span=config.INDICATOR_PARAMS["OBV_MA_PERIOD"], adjust=False).mean()

            # 최신순 정렬 및 20개 추출
            recent_df = df.sort_values('date', ascending=False).head(20)

            config.console.print()
            table_d = Table(title="[국내주식] 기간별 시세 (최근 20일)", box=box.HORIZONTALS, show_header=True, header_style="dim", border_style="dim")
            table_d.add_column("일자", justify="center")
            table_d.add_column("종가", justify="right")
            table_d.add_column("등락폭 (등락률)", justify="right")
            table_d.add_column("시가", justify="right")
            table_d.add_column("고가", justify="right")
            table_d.add_column("저가", justify="right")
            table_d.add_column("5일선", justify="right")
            table_d.add_column("20일선", justify="right")
            table_d.add_column("60일선", justify="right")
            table_d.add_column("120일선", justify="right")
            table_d.add_column("OBV", justify="right") # [이동]
            table_d.add_column("외인률", justify="right") # [추가]
            table_d.add_column("수급(개/외/기)", justify="center") # [수정]
            
            rows_buf = []
            for i, (idx, row) in enumerate(recent_df.iterrows()):
                date_str = str(row['date'])
                if len(date_str) == 8: date_str = f"{date_str[:4]}/{date_str[4:6]}/{date_str[6:]}"
                
                close = row['close']
                diff = row['diff'] if not pd.isna(row['diff']) else 0
                rate = row['rate'] if not pd.isna(row['rate']) else 0
                
                def fmt_p(val): return f"{int(val):,}"
                def fmt_diff(val): return f"{int(val):+}"
                
                c_color = "[red]" if diff > 0 else ("[blue]" if diff < 0 else "[white]")
                #  [정렬] 등락폭·등락률을 값 단위로 나눠 담고, 표에 넣기 직전 폭을 맞춘다
                #   (utils.align_rows_column). 셀 전체 우측 정렬은 오른쪽 끝만 맞춘다.
                diff_str = (f"{c_color}{fmt_diff(diff)}[/]{utils.CELL_PART_SEP}"
                            f"{c_color}({rate:+.2f}%)[/]")
                
                ma5_val, ma20_val = row['ma5'], row['ma20']
                ma60_val, ma120_val = row['ma60'], row['ma120']

                def get_ma_color(val, ma_type):
                    if pd.isna(val): return "dim"
                    
                    if ma_type == 5:
                        if pd.isna(ma20_val): return "dim"
                        return "red" if val > ma20_val else "blue"
                    elif ma_type == 20:
                        if pd.isna(ma60_val): return "white"
                        return "red" if val > ma60_val else "blue"
                    elif ma_type == 60:
                        if pd.isna(ma120_val): return "white"
                        return "red" if val > ma120_val else "blue"
                    elif ma_type == 120:
                        if i + 1 < len(recent_df):
                            prev_ma120 = recent_df.iloc[i+1]['ma120']
                            if not pd.isna(prev_ma120):
                                return "red" if val > prev_ma120 else "blue"
                        return "white"
                    return "dim"

                def fmt_ma(val, color):
                    if pd.isna(val): return "[dim]-[/dim]"
                    return f"[{color}]{fmt_p(val)}[/]"

                #  OBV 셀은 utils 가 단일 소스다 — 종전에는 이 블록이 세 표에 복제돼 있었고
                #  OBV 이동평균이 없을 때의 색(여기는 '상승'으로 폴백)과 결측 표기가 표마다
                #  달랐다. 판정 불가는 white 로 통일한다.
                obv_disp = utils.format_obv_cell(row['OBV'], row['OBV_MA'])

                # [추가] 수급 데이터 포맷팅
                inv_str = "[dim]-[/dim]"
                foreign_rate_str = "[dim]-[/dim]"
                d_key = str(row['date']).replace('-', '')[:8]
                if d_key in investor_map:
                    item = investor_map[d_key]
                    p = api.safe_int(item.get('prsn_ntby_qty'))
                    f = api.safe_int(item.get('frgn_ntby_qty'))
                    o = api.safe_int(item.get('orgn_ntby_qty'))
                    
                    # [수정] 역산된 실제 외국인 지분율 우선 적용, 실패 시 기존 소진율 사용
                    if d_key in frgn_rates_map:
                        foreign_rate_str = f"{frgn_rates_map[d_key]:.2f}%"
                    else:
                        f_rate = item.get('hts_frgn_ehrt')
                        if f_rate is not None and str(f_rate).strip():
                            try: foreign_rate_str = f"{float(f_rate):.2f}%"
                            except Exception: pass

                    def _fmt_i(val):
                        if val == 0: return "[dim]-[/dim]"
                        abs_val = abs(val)
                        if abs_val >= 1_000_000: s = f"{val/1_000_000:,.1f}M"
                        elif abs_val >= 1000: s = f"{val/1000:,.0f}K"
                        else: s = f"{val:,}"
                        return f"[red]{s}[/]" if val > 0 else f"[blue]{s}[/]"
                    
                    inv_str = f"{_fmt_i(p)} {_fmt_i(f)} {_fmt_i(o)}"

                rows_buf.append([
                    date_str, fmt_p(close), diff_str, fmt_p(row['open']), fmt_p(row['high']), fmt_p(row['low']),
                    fmt_ma(ma5_val, get_ma_color(ma5_val, 5)), fmt_ma(ma20_val, get_ma_color(ma20_val, 20)),
                    fmt_ma(ma60_val, get_ma_color(ma60_val, 60)), fmt_ma(ma120_val, get_ma_color(ma120_val, 120)),
                    obv_disp, foreign_rate_str, inv_str
                ])

            utils.align_rows_column(rows_buf, 2)      # 등락 컬럼
            for i, row_data in enumerate(rows_buf):
                table_d.add_row(*row_data)
                if (i + 1) % 5 == 0 and (i + 1) < len(rows_buf):
                    table_d.add_section()
            config.console.print(table_d)
        else:
            config.console.print("[yellow]기간별 시세 데이터가 없습니다.[/yellow]")

    else:
        excd = config.session.exchange_cache.get(code, "NAS")
        detail_data = api.fetch_overseas_detail_price(code, excd)
        if detail_data:
            config.console.print()
            table = Table(title="[해외주식] 현재가 상세 정보 (전체)", box=box.HORIZONTALS, show_header=True, header_style="dim", border_style="dim")
            table.add_column("항목", justify="left", style="cyan")
            table.add_column("값", justify="right")
            table.add_column("항목", justify="left", style="cyan")
            table.add_column("값", justify="right")
            
            groups = [
                # 1. 기본
                ["rsym", "ovrs_nm", "excd", "curr", "zdiv", "vnit", "e_ordyn", "e_icod"],
                # 2. 가격
                ["last", "diff", "rate", "open", "high", "low", "base", "uplp", "dnlp"],
                # 3. 거래/재무
                ["tvol", "tamt", "tomv", "mcap", "shar", "perx", "pbrx", "epsx", "bpsx"],
                # 4. 52주
                ["h52p", "l52p", "h52d", "l52d"],
                # 5. 원화 환산
                ["t_xprc", "t_xdif", "t_xrat", "t_rate"]
            ]

            def _fmt(v, label):
                s = str(v).strip()
                if label.endswith("일자") and len(s) == 8 and s.isdigit(): return f"{s[:4]}/{s[4:6]}/{s[6:]}"
                try:
                    if s.replace('-','').isdigit(): return f"{int(s):,}"
                    if s.replace('.','',1).replace('-','').isdigit(): return f"{float(s):,.2f}"
                except Exception: pass
                return s

            processed_keys = set()
            for group_keys in groups:
                items = []
                for k in group_keys:
                    if k in detail_data:
                        items.append((k, detail_data[k]))
                        processed_keys.add(k)
                
                if items:
                    for i in range(0, len(items), 2):
                        k1, v1 = items[i]
                        label1 = constants.FIELD_MAP_OVERSEAS_DETAIL.get(k1, k1)
                        k2, v2 = items[i+1] if i+1 < len(items) else ("", "")
                        label2 = constants.FIELD_MAP_OVERSEAS_DETAIL.get(k2, k2) if k2 else ""
                        table.add_row(label1, _fmt(v1, label1), label2, _fmt(v2, label2) if k2 else "")
                    table.add_section()

            remaining = []
            for k, v in detail_data.items():
                if k not in processed_keys: remaining.append((k, v))
            
            if remaining:
                for i in range(0, len(remaining), 2):
                    k1, v1 = remaining[i]
                    label1 = constants.FIELD_MAP_OVERSEAS_DETAIL.get(k1, k1)
                    k2, v2 = remaining[i+1] if i+1 < len(remaining) else ("", "")
                    label2 = constants.FIELD_MAP_OVERSEAS_DETAIL.get(k2, k2) if k2 else ""
                    table.add_row(label1, _fmt(v1, label1), label2, _fmt(v2, label2) if k2 else "")

            config.console.print(table)
        
        # [수정] 해외 주식 기간별 시세 출력 (analysis.py와 동일한 형식 및 로직 적용)
        df = None
        # [수정] 단순 조회이므로 status 사용
        with Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            console=config.console,
            transient=True
        ) as progress:
            progress.add_task("[cyan]기간별 시세 데이터 조회 중...[/cyan]", total=None)
            df = api.get_chart_data(code, is_overseas=True)
        
        if df is not None and not df.empty:
            # 이동평균선 계산
            for w in [5, 20, 60, 120]:
                df[f'ma{w}'] = df['close'].ewm(span=w, adjust=False).mean()

            # 등락폭/등락률 계산
            df['diff'] = df['close'].diff()
            df['rate'] = df['close'].ffill().pct_change(fill_method=None) * 100

            # OBV 및 OBV_MA 계산
            df['OBV'] = indicators.get_obv_full_series(df)
            df['OBV_MA'] = df['OBV'].ewm(span=config.INDICATOR_PARAMS["OBV_MA_PERIOD"], adjust=False).mean()

            # 최신순 정렬 및 20개 추출
            recent_df = df.sort_values('date', ascending=False).head(20)

            config.console.print()
            table_d = Table(title="[해외주식] 기간별 시세 (최근 20일)", box=box.HORIZONTALS, show_header=True, header_style="dim", border_style="dim")
            table_d.add_column("일자", justify="center")
            table_d.add_column("종가", justify="right")
            table_d.add_column("등락폭 (등락률)", justify="right")
            table_d.add_column("시가", justify="right")
            table_d.add_column("고가", justify="right")
            table_d.add_column("저가", justify="right")
            table_d.add_column("OBV", justify="right")
            table_d.add_column("5일선", justify="right")
            table_d.add_column("20일선", justify="right")
            table_d.add_column("60일선", justify="right")
            table_d.add_column("120일선", justify="right")
            
            rows_buf = []
            for i, (idx, row) in enumerate(recent_df.iterrows()):
                date_str = str(row['date'])
                if len(date_str) == 8: date_str = f"{date_str[:4]}/{date_str[4:6]}/{date_str[6:]}"
                
                close = row['close']
                diff = row['diff'] if not pd.isna(row['diff']) else 0
                rate = row['rate'] if not pd.isna(row['rate']) else 0
                
                def fmt_p(val): return f"{val:,.2f}"
                def fmt_diff(val): return f"{val:+.2f}"
                
                c_color = "[red]" if diff > 0 else ("[blue]" if diff < 0 else "[white]")
                #  [정렬] 등락폭·등락률을 값 단위로 나눠 담고, 표에 넣기 직전 폭을 맞춘다
                #   (utils.align_rows_column). 셀 전체 우측 정렬은 오른쪽 끝만 맞춘다.
                diff_str = (f"{c_color}{fmt_diff(diff)}[/]{utils.CELL_PART_SEP}"
                            f"{c_color}({rate:+.2f}%)[/]")
                
                ma5_val, ma20_val = row['ma5'], row['ma20']
                ma60_val, ma120_val = row['ma60'], row['ma120']

                def get_ma_color(val, ma_type):
                    if pd.isna(val): return "white"
                    
                    if ma_type == 5:
                        if pd.isna(ma20_val): return "white"
                        return "red" if val > ma20_val else "blue"
                    elif ma_type == 20:
                        if pd.isna(ma60_val): return "white"
                        return "red" if val > ma60_val else "blue"
                    elif ma_type == 60:
                        if pd.isna(ma120_val): return "white"
                        return "red" if val > ma120_val else "blue"
                    elif ma_type == 120:
                        if i + 1 < len(recent_df):
                            prev_ma120 = recent_df.iloc[i+1]['ma120']
                            if not pd.isna(prev_ma120):
                                return "red" if val > prev_ma120 else "blue"
                        return "white"
                    return "white"

                def fmt_ma(val, color):
                    if pd.isna(val): return "-"
                    return f"[{color}]{fmt_p(val)}[/]"

                #  OBV 셀은 utils 가 단일 소스다 — 종전에는 이 블록이 세 표에 복제돼 있었고
                #  OBV 이동평균이 없을 때의 색(여기는 '상승'으로 폴백)과 결측 표기가 표마다
                #  달랐다. 판정 불가는 white 로 통일한다.
                obv_disp = utils.format_obv_cell(row['OBV'], row['OBV_MA'])

                rows_buf.append([
                    date_str, fmt_p(close), diff_str, fmt_p(row['open']), fmt_p(row['high']), fmt_p(row['low']), obv_disp,
                    fmt_ma(ma5_val, get_ma_color(ma5_val, 5)), fmt_ma(ma20_val, get_ma_color(ma20_val, 20)),
                    fmt_ma(ma60_val, get_ma_color(ma60_val, 60)), fmt_ma(ma120_val, get_ma_color(ma120_val, 120))
                ])

            utils.align_rows_column(rows_buf, 2)      # 등락 컬럼
            for i, row_data in enumerate(rows_buf):
                table_d.add_row(*row_data)
                if (i + 1) % 5 == 0 and (i + 1) < len(rows_buf):
                    table_d.add_section()
            config.console.print(table_d)

SEARCH_RESULT_MAX = 20     # 이름 검색 결과를 한 화면에 보여 주는 최대 개수


def _find_by_name(text):
    """입력을 종목 이름으로 찾는다. 후보 목록을 주고, **입력이 코드라 바로 조회하면 되면 None**이다."""
    parts = text.split()
    if stock_search.is_kr_code(parts[-1]):
        return None                     # '005930' 또는 '삼성전자 005930'

    #  국내 목록은 자기 진행 막대를 그린다. rich 는 진행 표시를 겹쳐 띄우지 못하므로 status 밖에서 읽는다.
    kr = stock_search.load("KR")
    with config.console.status("[cyan]미국 종목 목록 확인 중...[/cyan]"):
        us = stock_search.load("US")

    ticker = parts[-1].upper()
    is_ticker = any(s.code == ticker for s in us or [])
    if len(parts) == 1 and text.isascii():
        #  KT·SK·GS 처럼 국내 회사 이름이기도 한 티커는 어느 쪽인지 알 수 없으므로 목록에서 고르게 한다.
        same_kr_name = any(s.name.upper() == ticker for s in kr or [])
        if is_ticker and not same_kr_name:
            return None
        if us is None and not same_kr_name:
            config.console.print("[yellow]미국 종목 목록을 받지 못해 입력한 값을 티커로 보고 조회합니다.[/yellow]")
            return None

    if kr is None and us is None:
        config.console.print("[yellow]종목 목록을 받지 못해 이름으로 찾을 수 없습니다. 종목코드로 입력해주세요.[/yellow]")
        return []
    if us is None:
        config.console.print("[yellow]미국 종목 목록을 받지 못해 국내 종목만 검색했습니다.[/yellow]")
    elif kr is None:
        config.console.print("[yellow]국내 종목 목록을 받지 못해 미국 종목만 검색했습니다.[/yellow]")

    found = stock_search.search(text, (kr or []) + (us or []))
    if not found and len(parts) > 1 and is_ticker:
        return None                     # '내가 붙인 이름 NVDA'
    if not found:
        config.console.print(f"[yellow]'{escape(text)}' 검색 결과가 없습니다.[/yellow]")
    return found


def _ask_stock():
    """종목명·코드를 받아 (코드, 이름 또는 '', 해외 여부, 그룹 기본 번호)를 준다. 취소하면 None."""
    while True:
        text = Prompt.ask("종목명 또는 종목코드(6자리/티커) [dim](이전: b, 메인: q)[/dim]").strip()
        config.console.print()
        if text.lower() in ['b', 'q']: return None
        if not text:
            config.console.print("[yellow]종목명이나 종목코드를 입력해주세요.[/yellow]\n")
            continue
        logger.info(f"운영자 실행: {' - '.join(context.USER_ACTION_BREADCRUMB + [f'[종목조회] {text}'])}")

        found = _find_by_name(text)
        if found is None:
            context.USER_ACTION_BREADCRUMB.append(f"[종목조회] {text}")
            parts = text.split()
            code = parts[-1].upper()
            return code, " ".join(parts[:-1]), not stock_search.is_kr_code(code), "1"
        if not found:
            config.console.print()
            continue

        shown = found[:SEARCH_RESULT_MAX]
        config.console.print(f"'{escape(text)}' 검색 결과 {len(found)}개\n")
        table = Table(box=box.ROUNDED)
        table.add_column("번호", justify="right", no_wrap=True)
        table.add_column("종목명", overflow="fold")
        for header in ("코드", "시장", "구분"):
            table.add_column(header, no_wrap=True)
        for i, s in enumerate(shown, 1):
            #  해외 종목은 한글로 찾아도 영문 이름으로 보여 준다(2026-12-31 운용자 지시).
            table.add_row(str(i), escape(s.name_en if s.is_overseas else s.name), s.code, s.market, "ETF" if s.is_etf else "주식")
        config.console.print(table)
        if len(found) > len(shown):
            config.console.print(f"[dim]외 {len(found) - len(shown)}개 — 이름을 더 길게 입력하면 좁혀집니다[/dim]")
        config.console.print()

        while True:
            sel = Prompt.ask("번호 선택 [dim](다시 검색: Enter, 이전: b, 메인: q)[/dim]",
                             default="", show_default=False).strip()
            config.console.print()
            if sel.lower() in ['b', 'q']: return None
            if not sel: break
            if sel.isdecimal() and 1 <= int(sel) <= len(shown):
                s = shown[int(sel) - 1]
                name = s.name
                if s.is_overseas:
                    #  티커를 직접 넣었을 때와 같은 이름(NVIDIA Corporation). 못 찾으면 코드가 그대로 온다 → 파일의 영문명.
                    name = api.get_stock_name_by_code(s.code, True)
                    if not name or name == s.code: name = s.name_en
                context.USER_ACTION_BREADCRUMB.append(f"[종목조회] {name} ({s.code})")
                return s.code, name, s.is_overseas, str(1 + s.is_etf + 2 * s.is_overseas)
            config.console.print("[red]올바른 번호를 입력해주세요.[/red]\n")


def get_current_price(mode='add'):
    config.console.print()
    # [로그] 메뉴 진입
    if config.SCREEN_DEBUG_LEVEL in ["TRACE", "DEBUG"]:
        config.console.print(f"[dim cyan][TRACE] 종목 검색/추가 메뉴 진입[/dim cyan]")

    utils.print_breadcrumb()
    picked = _ask_stock()
    if not picked: return False
    code, guessed_name, is_overseas, group_default = picked

    # [로그] 입력 파싱 결과
    if config.FILE_DEBUG_LEVEL == "DEBUG":
        logger.debug(f"사용자 입력 파싱: Code={code}, Name={guessed_name}, Overseas={is_overseas}")

    stock_name = guessed_name if guessed_name else api.get_stock_name_by_code(code, is_overseas)
    if not stock_name or stock_name in ["Npay 증권", "네이버 페이 증권", "증권"]: stock_name = code 
    
    # [수정] 단순 조회이므로 status 사용
    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        console=config.console,
        transient=True
    ) as progress:
        progress.add_task("[cyan]현재가 시세 조회 중...[/cyan]", total=None)
        res = api.get_current_price_data(code, is_overseas)
    
    # [로그] 시세 조회 결과 확인
    if config.FILE_DEBUG_LEVEL == "DEBUG":
        rt_cd = res.get('rt_cd') if res else "None"
        logger.debug(f"시세 조회 결과 코드: {rt_cd}")
        
    if res and res.get('rt_cd') == '0':
        output = res['output']
        is_valid = False
        if not is_overseas:
            if int(output.get('stck_prpr') or 0) > 0: is_valid = True
        else:
            if float(output.get('last') or 0) > 0: is_valid = True
            
        if not is_valid:
            config.console.print(f"\n[bold red]오류: 유효하지 않은 종목 코드이거나 시세가 없습니다. ({code})[/bold red]\n")
            return

        try:
            show_extended_info(code, is_overseas, basic_output=output)
            config.console.print(f"\n[bold cyan]종목명: {stock_name}[/bold cyan] [dim]({code})[/dim]")
        except Exception as e:
            logger.error(f"상세 정보 출력 중 오류: {e}")

        # [수정] 단순 조회 모드일 경우 여기서 종료
        if mode == 'simple': return

        config.console.print()
        ans = Prompt.ask("이 종목을 관심 종목 리스트에 추가하시겠습니까?", choices=["y", "n"], default="n")
        config.console.print()
        if ans == "y":
            config.console.print()
            input_name = Prompt.ask("저장할 종목명 입력", default=stock_name)
            config.console.print()
            config.console.print("[bold]어떤 그룹에 추가할까요?[/bold]")
            grid = Table.grid(padding=(0, 2))
            grid.add_column(justify="left", style="menu")
            grid.add_column(justify="left", style="dim")
            grid.add_row("[1] 국내 주식", "(Domestic Stock)")
            grid.add_row("[2] 국내 ETF", "(Domestic ETF)")
            grid.add_row("[3] 미국 주식", "(US Stock)")
            grid.add_row("[4] 미국 ETF", "(US ETF)")
            config.console.print(grid)
            config.console.print()
            cat_choice = Prompt.ask("선택 [dim](이전: b, 메인: q)[/dim]", choices=["1", "2", "3", "4", "b", "q"], default=group_default)
            config.console.print()
            
            if cat_choice.lower() not in ['b', 'q']:
                context.USER_ACTION_BREADCRUMB.append(f"[그룹선택] {cat_choice}")
                logger.info("운영자 실행: " + " - ".join(context.USER_ACTION_BREADCRUMB))
            
            if cat_choice.lower() in ['b', 'q']: return False
            target_list_key = {"1": "stocks_kr", "2": "etfs_kr", "3": "stocks_us", "4": "etfs_us"}.get(cat_choice)

            new_item = {"name": input_name, "code": code}
            
            if not is_overseas:
                #  판정 정본은 analysis.get_market_type. 종전에는 현재가 응답의
                #  rprs_mrkt_kor_name 에 '코스닥'이 없으면 곧장 KOSPI 로 적었는데,
                #  그 필드는 토스 모드 응답에 아예 없어 **추가하는 모든 종목이 KOSPI 로
                #  파일에 굳었다**. 판정 불가면 exchange 를 비워 두고 넘어간다 —
                #  추측을 파일에 적는 것보다 다음 기동의 교정에 맡기는 편이 낫다.
                resolved = analysis.get_market_type(code)
                if resolved:
                    new_item["exchange"] = resolved
                else:
                    config.console.print(
                        "[yellow]시장(KOSPI/KOSDAQ) 구분을 판정하지 못했습니다 — "
                        "다음 기동 시 자동 교정됩니다.[/yellow]")
            elif code in config.session.exchange_cache:
                new_item["exchange"] = config.session.exchange_cache[code]
            elif is_overseas:
                # [추가] 토스 모드 등 캐시에 없는 해외 종목: TV/KIS로 거래소를 판별해 저장
                #  (기존엔 토스 모드에서 거래소를 채울 경로가 없어 목록에 '-'로 표시되던 문제)
                excd = api.resolve_overseas_exchange(code)
                if excd:
                    new_item["exchange"] = excd
            
            target_list = config.session.stock_data.get(target_list_key, [])
            if not any(item['code'] == code for item in target_list):
                group_map = {"1": "국내 주식", "2": "국내 ETF", "3": "미국 주식", "4": "미국 ETF"}
                group_name = group_map.get(cat_choice, "선택")
                
                if target_list:
                    config.console.print(f"\n[bold]{group_name} 목록:[/bold]")
                    for i, item in enumerate(target_list):
                        config.console.print(f"[{i+1}] {item['name']} ({item['code']})")
                
                config.console.print(f"현재 '{group_name}' 그룹에 {len(target_list)}개의 종목이 있습니다.")
                config.console.print()
                pos_input = Prompt.ask("추가할 위치 번호를 입력하세요 [dim](그냥 Enter 입력 시 맨 끝에 추가, 이전: b, 메인: q)[/dim]", default="")
                config.console.print()
                
                if pos_input.lower() in ['b', 'q']:
                    config.console.print("[yellow]종목 추가가 취소되었습니다.[/yellow]")
                    return False
                
                insert_idx = None
                if pos_input.isdigit() and 1 <= int(pos_input) <= len(target_list) + 1:
                    insert_idx = int(pos_input) - 1
                #  성공 문구는 **저장이 끝난 뒤에** 낸다. 종전에는 먼저 찍어 두고 저장했다.
                if insert_idx is not None:
                    config.session.stock_data[target_list_key].insert(insert_idx, new_item)
                    where = f"{insert_idx + 1}번 위치에"
                else:
                    config.session.stock_data[target_list_key].append(new_item)
                    where = "맨 끝에"

                saved = config.session.save_stock_config(config.session.stock_data)
                config.session.load_stock_config()
                if saved:
                    config.console.print(f"\n[green]'{input_name}' 종목이 {where} 추가되었습니다.[/green]")
                else:
                    config.console.print(
                        f"\n[bold red]'{input_name}' 종목을 저장하지 못했습니다 — 추가되지 않았습니다.[/bold red]")
            else:
                config.console.print("\n[yellow]이미 등록된 종목입니다.[/yellow]")
    else:
         config.console.print(f"\n[bold red]조회 실패: {res.get('msg1')}[/bold red]\n")

def delete_stock():
    # [로그] 메뉴 진입
    if config.SCREEN_DEBUG_LEVEL in ["TRACE", "DEBUG"]:
        config.console.print(f"[dim cyan][TRACE] 종목 삭제 메뉴 진입[/dim cyan]")

    menu_items = [("1", "국내 주식", "Domestic Stock"), ("2", "국내 ETF", "Domestic ETF"), ("3", "미국 주식", "US Stock"), ("4", "미국 ETF", "US ETF")]
    cat_choice = utils.show_menu("어떤 그룹에서 삭제하시겠습니까?", menu_items, default_choice="1")
    if cat_choice.lower() not in ['b', 'q']:
        menu_map_dict = dict((k, v) for k, v, _ in menu_items)
        context.USER_ACTION_BREADCRUMB.append(f"[{cat_choice}] {menu_map_dict[cat_choice]}")
    if cat_choice.lower() in ['b', 'q']: return False

    group_map = {"1": ("stocks_kr", "국내 주식"), "2": ("etfs_kr", "국내 ETF"), "3": ("stocks_us", "미국 주식"), "4": ("etfs_us", "미국 ETF")}
    target_key, group_name = group_map[cat_choice]
    
    # [로그] 그룹 선택
    if config.FILE_DEBUG_LEVEL == "DEBUG":
        logger.debug(f"삭제 대상 그룹 선택: {group_name} ({target_key})")
        
    target_list = config.session.stock_data[target_key]
    
    if not target_list:
        config.console.print(f"[yellow]'{group_name}' 그룹에 저장된 종목이 없습니다.[/yellow]")
        return
        
    m_codes = utils.get_memo_codes()
    idx, item_to_del = utils.search_stock_in_list(target_list, title=f"{group_name} 목록", display_func=lambda i, item: f"[{i+1}] {item['name']} ({item['code']}) {'[M]' if item['code'] in m_codes else ''}".rstrip())
    if not item_to_del: return False
    
    context.USER_ACTION_BREADCRUMB.append(f"[종목선택] {item_to_del['name']}")
    utils.print_breadcrumb()
    ans = Prompt.ask(f"정말 '{item_to_del['name']}'을(를) 삭제하시겠습니까?", choices=["y", "n"], default="n")
    config.console.print()
    if ans == "y":
        logger.info("운영자 실행: " + " - ".join(context.USER_ACTION_BREADCRUMB))
        del config.session.stock_data[target_key][idx]
        saved = config.session.save_stock_config(config.session.stock_data)
        config.session.load_stock_config()
        if not saved:
            #  load_stock_config 가 파일을 다시 읽어 옛 목록을 되살렸다 — 그 종목은
            #  여전히 매매 대상이다. '삭제되었습니다'로 끝내면 안 된다.
            config.console.print(
                f"\n[bold red]'{item_to_del['name']}'을(를) 삭제하지 못했습니다 — "
                f"목록에 그대로 남아 있습니다.[/bold red]")
            return False

        if item_to_del['code'] in m_codes:
            if Prompt.ask("이 종목에 작성된 메모도 모두 삭제하시겠습니까?", choices=["y", "n"], default="n") == 'y':
                #  반환을 보고 말한다 — DB 오류에도 "모두 삭제되었습니다"라고 답하던 자리다.
                if utils.delete_all_stock_memos(item_to_del['code']) is None:
                    config.console.print("[red]메모 DB 오류로 관련 메모를 삭제하지 못했습니다 "
                                         "— 메모는 그대로 남아 있습니다.[/red]")
                else:
                    config.console.print("[dim]관련 메모가 모두 삭제되었습니다.[/dim]")
                
        config.console.print(f"\n[green]삭제되었습니다.[/green]")
    else:
        return False

def modify_stock_info():
    """관심 종목 정보(순서 및 이름) 변경"""
    if config.SCREEN_DEBUG_LEVEL in ["TRACE", "DEBUG"]:
        config.console.print(f"[dim cyan][TRACE] 종목 정보 변경 메뉴 진입[/dim cyan]")

    menu_items = [("1", "국내 주식", "Domestic Stock"), ("2", "국내 ETF", "Domestic ETF"), ("3", "미국 주식", "US Stock"), ("4", "미국 ETF", "US ETF")]
    cat_choice = utils.show_menu("어떤 그룹의 종목 정보를 변경하시겠습니까?", menu_items, default_choice="1")
    if cat_choice.lower() not in ['b', 'q']:
        menu_map_dict = dict((k, v) for k, v, _ in menu_items)
        context.USER_ACTION_BREADCRUMB.append(f"[{cat_choice}] {menu_map_dict[cat_choice]}")
    if cat_choice.lower() in ['b', 'q']: return False

    group_map = {"1": ("stocks_kr", "국내 주식"), "2": ("etfs_kr", "국내 ETF"), "3": ("stocks_us", "미국 주식"), "4": ("etfs_us", "미국 ETF")}
    target_key, group_name = group_map[cat_choice]
    
    target_list = config.session.stock_data[target_key]
    
    if len(target_list) < 1:
        config.console.print(f"[yellow]'{group_name}' 그룹에 정보를 변경할 종목이 없습니다.[/yellow]")
        return
        
    m_codes = utils.get_memo_codes()
    from_idx, target_stock = utils.search_stock_in_list(target_list, title=f"{group_name} 목록", display_func=lambda i, item: f"[{i+1}] {item['name']} ({item['code']}) {'[M]' if item['code'] in m_codes else ''}".rstrip())
    if not target_stock: return False
    context.USER_ACTION_BREADCRUMB.append(f"[정보변경대상] {target_stock['name']}")
    
    config.console.print()
    to_idx_str = Prompt.ask(f"'{target_stock['name']}' 종목을 몇 번 위치로 이동하시겠습니까? (1~{len(target_list)}) [dim](엔터: 현위치 유지, 이전: b, 메인: q)[/dim]")
    config.console.print()
    
    if to_idx_str.lower() in ['b', 'q']: return False
    
    to_idx = from_idx
    if to_idx_str.strip() != "":
        context.USER_ACTION_BREADCRUMB.append(f"[목표위치] {to_idx_str}")
        if not to_idx_str.isdigit():
            config.console.print("[red]잘못된 번호입니다.[/red]")
            return
        to_idx = int(to_idx_str) - 1
        if to_idx < 0 or to_idx >= len(target_list):
            config.console.print("[red]잘못된 번호입니다.[/red]")
            return
            
    new_name_str = Prompt.ask(f"'{target_stock['name']}' 종목의 새 이름을 입력하세요 [dim](엔터: '{target_stock['name']}' 유지, 이전: b, 메인: q)[/dim]")
    config.console.print()
    
    if new_name_str.lower() in ['b', 'q']: return False
    
    new_name = target_stock['name']
    if new_name_str.strip() != "":
        context.USER_ACTION_BREADCRUMB.append(f"[새이름] {new_name_str}")
        new_name = new_name_str.strip()
        
    if from_idx == to_idx and new_name == target_stock['name']:
        config.console.print("[yellow]변경된 내용이 없습니다.[/yellow]")
        return
        
    logger.info("운영자 실행: " + " - ".join(context.USER_ACTION_BREADCRUMB))
    
    # 리스트 순서 변경 (pop 후 insert) 및 이름 변경
    item = target_list.pop(from_idx)
    item['name'] = new_name
    target_list.insert(to_idx, item)
    
    saved = config.session.save_stock_config(config.session.stock_data)
    config.session.load_stock_config()

    if not saved:
        config.console.print(f"\n[bold red]'{new_name}' 종목 정보를 저장하지 못했습니다 — 변경되지 않았습니다.[/bold red]")
        return False
    config.console.print(f"\n[bold green]'{new_name}' 종목 정보가 성공적으로 변경되었습니다. (위치: {to_idx + 1}번)[/bold green]")

def _manage_specific_stock_memos(code, name, mode='view'):
    """(내부) 특정 종목의 메모 리스트 상세 관리"""
    mode_name_map = {'view': '조회', 'delete': '삭제'}
    context.USER_ACTION_BREADCRUMB.append(f"[{name}] 상세")
    
    while True:
        utils.clear_screen()
        config.console.print()
        utils.print_breadcrumb()
        
        memos = utils.get_stock_memos(code)
        if not memos:
            config.console.print(f"[dim]'{name}'에 저장된 메모가 모두 삭제되어 이전 메뉴로 돌아갑니다.[/dim]")
            time.sleep(1.5)
            context.USER_ACTION_BREADCRUMB.pop()
            return True # 이전 리스트로 돌아감
        
        config.console.print(f"[bold cyan][{name} ({code}) 메모 현황][/bold cyan]")
        table = Table(box=box.HORIZONTALS, header_style="dim", border_style="dim")
        table.add_column("No.", justify="right", width=4)
        table.add_column("수정일", justify="center", width=19)
        table.add_column("메모 요약", justify="left")
        
        for i, m in enumerate(memos):
            first_line = m['memo'].split('\n')[0][:40]
            if len(m['memo']) > len(first_line) or len(m['memo'].split('\n')[0]) > 40:
                first_line += "..."
            table.add_row(str(i+1), m['updated_at'], first_line)
        config.console.print(table)
        config.console.print()
        
        help_text = "다중: 1,3 / 전체: 0 / " if mode == 'view' else "다중: 1,3 / "
        idx_str = Prompt.ask(f"{mode_name_map[mode]}할 메모 번호 선택 [dim]({help_text}이전: b, 메인: q, 취소: Enter)[/dim]")
        
        if idx_str.lower() in ['b', 'q']: 
            context.USER_ACTION_BREADCRUMB.pop()
            return 'quit_to_menu'
            
        if idx_str == "":
            context.USER_ACTION_BREADCRUMB.pop()
            return True
        
        target_indices = []
        if idx_str == '0':
            target_indices = list(range(1, len(memos) + 1))
        elif ',' in idx_str or ' ' in idx_str:
            parts = re.split(r'[, ]+', idx_str)
            target_indices = [int(p) for p in parts if p.isdigit()]
        elif idx_str.isdigit():
            target_indices = [int(idx_str)]

        valid_indices = []
        for i in target_indices:
            if 1 <= i <= len(memos) and i not in valid_indices:
                valid_indices.append(i)

        if not valid_indices:
            config.console.print("\n[red]잘못된 번호입니다.[/red]")
            time.sleep(1)
            continue
            
        if mode == 'view':
            config.console.print(f"\n[bold cyan]━━━ {name} ({code}) 메모 상세 (총 {len(valid_indices)}건) ━━━[/bold cyan]")
            
            for idx, m_idx in enumerate(valid_indices):
                m = memos[m_idx - 1]
                
                memo_lines = m['memo'].split('\n')
                max_len = 50
                for line in memo_lines:
                    line_len = sum(2 if ord(c) > 127 else 1 for c in line)
                    if line_len > max_len:
                        max_len = line_len
                max_len = min(max_len, 120)
                
                if idx > 0:
                    config.console.print()
                
                config.console.print(f"[bold]No.{m_idx}[/bold] [dim](수정일: {m['updated_at']})[/dim]")
                config.console.print("[dim]" + "─" * max_len + "[/dim]")
                config.console.print(m['memo'])
                config.console.print("[dim]" + "─" * max_len + "[/dim]")
                
            ans = Prompt.ask("\n[dim](취소: Enter / 이전: b, 메인: q)[/dim]", default="", show_default=False)
            if ans.lower() in ['b', 'q']:
                context.USER_ACTION_BREADCRUMB.pop()
                return 'quit_to_menu'
                
        elif mode == 'delete':
            idx_display = ", ".join(map(str, valid_indices))
            msg = f"정말 {idx_display}번 메모를 삭제하시겠습니까?" if len(valid_indices) > 1 else f"정말 {valid_indices[0]}번 메모를 삭제하시겠습니까?"
            ans = Prompt.ask(msg, choices=["y", "n"], default="n")
            if ans == 'y':
                success_cnt = 0
                for m_idx in valid_indices:
                    m = memos[m_idx - 1]
                    if utils.delete_stock_memo_by_id(int(m['id'])):
                        success_cnt += 1
                
                if success_cnt == len(valid_indices):
                    config.console.print(f"\n[green]선택한 메모 {success_cnt}건이 삭제되었습니다.[/green]")
                else:
                    config.console.print(f"\n[yellow]일부 메모 삭제에 실패했습니다. ({success_cnt}/{len(valid_indices)}건 성공)[/yellow]")
                time.sleep(1)
                context.USER_ACTION_BREADCRUMB.pop()
                return 'deleted'

def add_new_stock_memo():
    """새 종목 메모 추가"""
    if config.SCREEN_DEBUG_LEVEL in ["TRACE", "DEBUG"]:
        config.console.print(f"[dim cyan][TRACE] 새 종목 메모 추가 메뉴 진입[/dim cyan]")

    menu_items = [
        ("1", "국내 주식", "Domestic Stock"), ("2", "국내 ETF", "Domestic ETF"), 
        ("3", "미국 주식", "US Stock"), ("4", "미국 ETF", "US ETF"), ("5", "직접 입력", "Direct Input")
    ]
    cat_choice = utils.show_menu("메모를 추가할 종목 선택", menu_items, default_choice="5")
    if cat_choice.lower() in ['b', 'q']: return False

    code, name, is_overseas = None, None, False

    if cat_choice == '5':
        utils.print_breadcrumb()
        raw_input = Prompt.ask("종목코드(6자리/티커) 또는 종목명 [dim](이전: b, 메인: q)[/dim]")
        config.console.print()
        if not raw_input or raw_input.lower() in ['b', 'q']: return False
        
        parts = raw_input.split()
        code = parts[-1].upper()
        guessed_name = " ".join(parts[:-1])
        is_overseas = not (len(code) == 6 and code[0].isdigit() and code.isalnum())
        
        name = guessed_name if guessed_name else api.get_stock_name_by_code(code, is_overseas)
        if not name or name in ["Npay 증권", "네이버 페이 증권", "증권"]: name = code
    else:
        group_map = {"1": ("stocks_kr", "국내 주식"), "2": ("etfs_kr", "국내 ETF"), "3": ("stocks_us", "미국 주식"), "4": ("etfs_us", "미국 ETF")}
        target_key, group_name = group_map[cat_choice]
        target_list = config.session.stock_data[target_key]
        
        if not target_list:
            config.console.print(f"[yellow]'{group_name}' 그룹에 저장된 종목이 없습니다.[/yellow]")
            time.sleep(1)
            return False
            
        idx, target_stock = utils.search_stock_in_list(target_list, title=f"{group_name} 목록")
        if not target_stock: return False
        
        code = target_stock['code']
        name = target_stock['name']

    if not code: return False

    config.console.print(f"\n[bold]{name} ({code})의 새 메모를 입력하세요.[/bold]")
    config.console.print("[dim](입력을 완료하려면 새 줄에서 ':q' 또는 '종료'를 입력하세요)[/dim]\n")
    
    lines = []
    while True:
        try:
            line = config.console.input("> ")
            if line.strip() in [':q', '종료']:
                break
            lines.append(line)
        except UnicodeDecodeError:
            # 한글 바이트 깨짐 방어 (프로그램 강제 종료 방지)
            config.console.print("[red]⚠️ 입력 인코딩 오류 발생 (한글 백스페이스 충돌 등). 방금 작성하던 줄을 다시 입력해주세요.[/red]")
        except (KeyboardInterrupt, EOFError):
            config.console.print("\n[yellow]입력이 취소되었습니다.[/yellow]")
            return False
        
    if lines:
        memo_text = "\n".join(lines)
        if utils.add_stock_memo(code, name, memo_text):
            config.console.print("\n[green]새 메모가 저장되었습니다.[/green]")
        else:
            config.console.print("\n[red]메모 저장에 실패했습니다.[/red]")
        time.sleep(1)
    else:
        config.console.print("\n[yellow]입력된 내용이 없어 취소되었습니다.[/yellow]")
        time.sleep(1)

def manage_stock_memos_by_mode(mode):
    """전체 종목 다중 라인 메모 통합 관리 (모드별 그룹핑)"""
    mode_name_map = {'view': '조회', 'delete': '삭제'}
    
    if config.SCREEN_DEBUG_LEVEL in ["TRACE", "DEBUG"]:
        config.console.print(f"[dim cyan][TRACE] 종목 메모 {mode_name_map[mode]} 메뉴 진입[/dim cyan]")

    while True:
        utils.clear_screen()
        config.console.print()
        utils.print_breadcrumb()
        
        memos = utils.get_all_stock_memos()
        
        # 종목별 그룹핑 (가장 최신 메모 1개와 해당 종목의 전체 메모 개수 표시)
        grouped_memos = []
        seen_codes = set()
        for m in memos:
            if m['code'] not in seen_codes:
                count = sum(1 for x in memos if x['code'] == m['code'])
                m_copy = dict(m)
                m_copy['count'] = count
                grouped_memos.append(m_copy)
                seen_codes.add(m['code'])
        
        config.console.print("[bold cyan][전체 종목 메모 현황 (종목별)][/bold cyan]")
        if grouped_memos:
            table = Table(box=box.HORIZONTALS, header_style="dim", border_style="dim")
            table.add_column("No.", justify="right", width=4)
            table.add_column("종목명(코드)", justify="left")
            table.add_column("건수", justify="right", style="yellow")
            table.add_column("최근 수정일", justify="center", width=19)
            table.add_column("최근 메모 요약", justify="left")
            
            for i, m in enumerate(grouped_memos):
                first_line = m['memo'].split('\n')[0][:40]
                if len(m['memo']) > len(first_line) or len(m['memo'].split('\n')[0]) > 40:
                    first_line += "..."
                name_disp = f"{m['name']} ({m['code']})"
                table.add_row(str(i+1), name_disp, f"{m['count']}건", m['updated_at'], first_line)
            config.console.print(table)
        else:
            config.console.print("[dim]저장된 메모가 없습니다.[/dim]\n")
            # [수정] 비었다고 바로 나가면 아래 '작업 선택'까지 같이 사라져 첫 메모를 만들 길이 없어진다.
            #  삭제 모드는 지울 대상이 없으니 나가는 게 맞지만, 조회 모드에서는 머물러 추가를 받는다.
            if mode != 'view':
                time.sleep(1)
                return 'back'

        config.console.print()
        if mode == 'view':
            # [수정] 9-5(포지션 분석)와 같은 '작업 선택' 방식. 종목 번호를 먼저 묻던 예전 방식은
            #  목록이 비면 프롬프트 자체가 뜨지 않아 '추가' 경로까지 같이 사라졌다.
            if grouped_memos:
                act = Prompt.ask("작업 선택 (0: 조회, 1: 추가, 2: 삭제) [dim](이전: b, 메인: q)[/dim]",
                                 choices=["0", "1", "2", "b", "q"], default="0")
            else:
                act = Prompt.ask("작업 선택 (1: 추가) [dim](이전: b, 메인: q)[/dim]",
                                 choices=["1", "b", "q"], default="1")
            if act.lower() in ('b', 'q'): return 'back'

            if act == "1":
                context.USER_ACTION_BREADCRUMB.append("[메모 추가]")
                add_new_stock_memo()
                context.USER_ACTION_BREADCRUMB.pop()
                continue
            elif act == "2":
                context.USER_ACTION_BREADCRUMB.append("[메모 삭제]")
                res_del = manage_stock_memos_by_mode('delete')
                context.USER_ACTION_BREADCRUMB.pop()
                if res_del in ('quit_to_main', 'quit_to_menu'):
                    return res_del
                continue

        idx_str = Prompt.ask(f"{mode_name_map[mode]}할 종목 번호 선택 [dim](이전: b, 메인: q, 취소: Enter)[/dim]")
        if idx_str.lower() in ['b', 'q']: return 'back'
        if idx_str == "": return 'back'

        if idx_str.isdigit() and 1 <= int(idx_str) <= len(grouped_memos):
            target = grouped_memos[int(idx_str)-1]
            res = _manage_specific_stock_memos(target['code'], target['name'], mode)
            if res in ('quit_to_main', 'quit_to_menu'):
                return 'back'
            elif res == 'deleted':
                if mode == 'delete': return 'deleted'
                continue
        else:
            config.console.print("\n[red]잘못된 번호입니다.[/red]")
            time.sleep(1)

def view_watchlist():
    """현재 관심 종목 리스트 출력"""
    utils.clear_screen()
    config.console.print("\n[bold cyan]📋 [현재 감시 중인 관심 종목][/bold cyan]\n")
    
    from modules import auto_trade
    restricted_stocks = auto_trade.get_restricted_stocks()
    from modules import db_manager
    custom_rules = db_manager.db.get_all_stock_strategies()
    rules_map = {r['code']: True for r in custom_rules}
    m_codes = utils.get_memo_codes()

    groups = {
        "stocks_kr": "🇰🇷 국내 주식",
        "etfs_kr": "🇰🇷 국내 ETF",
        "stocks_us": "🇺🇸 미국 주식",
        "etfs_us": "🇺🇸 미국 ETF"
    }
    
    has_stock = False
    for key, label in groups.items():
        stocks = config.session.stock_data.get(key, [])
        if stocks:
            has_stock = True
            config.console.print(f"[bold]{label}[/bold]")
            
            table = Table(box=box.HORIZONTALS, show_header=False, padding=(0, 2), border_style="dim")
            table.add_column("No.", justify="right", style="dim")
            table.add_column("종목명")
            table.add_column("코드", style="dim")
            table.add_column("시장", style="cyan")
            table.add_column("상태")
            
            for i, s in enumerate(stocks):
                code = s['code']
                name = s['name']
                exchange = s.get('exchange', '-')
                # [추가] 거래소 누락 해외 종목 자동 보정 — 과거(토스 모드 등)에 거래소 판별
                #  경로가 없어 '-'로 저장된 항목을 표시 시점에 1회 판별·저장한다(성공 시 영구 반영).
                if exchange == '-' and key in ("stocks_us", "etfs_us"):
                    try:
                        resolved = api.resolve_overseas_exchange(code)
                        if resolved:
                            exchange = resolved
                            s['exchange'] = resolved
                    except Exception:
                        pass
                
                status_tags = []
                if code in restricted_stocks: status_tags.append("[blue]제한(-)[/]")
                if code in rules_map: status_tags.append("[magenta]개별(+)[/]")
                if code in m_codes: status_tags.append("[yellow]메모(M)[/]")
                
                tag_str = " ".join(status_tags)
                
                table.add_row(str(i+1), name, code, exchange, tag_str)
                
                if (i + 1) % 5 == 0 and (i + 1) < len(stocks):
                    table.add_section()
                
            config.console.print(table)
            config.console.print()
            
    if not has_stock:
        config.console.print("[dim]등록된 관심 종목이 없습니다.[/dim]\n")

def manage_stock_menu():
    """종목 추가 및 삭제를 통합 관리하는 메뉴"""
    if config.SCREEN_DEBUG_LEVEL in ["TRACE", "DEBUG"]:
        config.console.print(f"[dim cyan][TRACE] 관심 종목 관리 메뉴 진입[/dim cyan]")

    base_breadcrumb_len = len(context.USER_ACTION_BREADCRUMB)
    last_choice = "1"
    
    while True:
        utils.clear_screen()
        context.USER_ACTION_BREADCRUMB = context.USER_ACTION_BREADCRUMB[:base_breadcrumb_len]
        
        # [이동] 배당/공시/수급/재무 메뉴는 메인메뉴 6(종목발굴·재무분석)의 5~8번으로 이전됨
        menu_items = [
            ("1", "관심 종목 전체 조회", "View Watchlist"),
            ("2", "관심 종목 검색 추가", "Search Add Stock"),
            ("3", "관심 종목 선택 삭제", "Delete Stock"),
            ("4", "관심 종목 후보 탐색", "Discover Candidates"),
            ("5", "관심 종목 정보 변경", "Modify Stock Info"),
            ("6", "관심 종목 메모 관리", "Manage Memo")
        ]
        choice = utils.show_menu("관심 종목 관리 (Watchlist Management)", menu_items, default_choice=last_choice)
        
        if choice.lower() in ['b', 'q']: return False
        if choice.lower() == 'h':
            if getattr(utils, 'show_help', None):
                utils.show_help()
                utils.pause()
            continue
        
        # 기억은 '무엇을 골랐나'이지 '성공했나'가 아니다 — 취소하고 돌아와도 그 번호가 기본값이어야 한다.
        # (show_menu가 choices로 걸러주므로 여기 오는 choice는 항상 유효하다.)
        last_choice = choice
        menu_map = dict((k, v) for k, v, _ in menu_items)
        context.USER_ACTION_BREADCRUMB.append(f"[{choice}] {menu_map[choice]}")

        is_success = False
        if choice == "1":
            view_watchlist()
            is_success = True
        elif choice == "2":
            if _pkg().get_current_price(mode='add') is not False: is_success = True
        elif choice == "3":
            if _pkg().delete_stock() is not False: is_success = True
        elif choice == "4":
            from modules.manage import discover
            if discover.discover_candidates() is not False: is_success = True
        elif choice == "5":
            if modify_stock_info() is not False: is_success = True
        elif choice == "6":
            manage_stock_memos_by_mode('view')
            is_success = True

        if is_success:
            utils.pause()
