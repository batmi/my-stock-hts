import threading
import concurrent.futures
import logging
import time
import requests
import re
import json
import os
from datetime import datetime, timedelta, timezone

import config
from core import context # [추가]
import api
from core import utils
from core import indicators
from core import trade_tags
from core import tv_scanner
from modules import analysis, account, chart, db_manager, auto_trade, market, theme_analysis, stock_search
from modules.auto_trade import AutoTrader
from core.executors import bot_executor
from modules.scheduler import SystemScheduler

logger = logging.getLogger(__name__)
console = config.console

def _status_button_emojis():
    """'상태 요약' 버튼에 붙을 수 있는 모든 이모지.

    analysis.all_regime_emojis() 가 단일 소스다. import 가 실패해도 버튼이 죽지 않도록
    최소 집합으로 폴백한다(그 경우 이모지가 늘어난 국면은 매핑에서 빠질 수 있으나,
    아래 button_map 에 고정 키가 함께 있어 최소한의 동작은 유지된다).
    """
    try:
        from modules import analysis
        return analysis.all_regime_emojis()
    except Exception:
        return ["🔴", "🟠", "🔷", "🔵", "🟡", "⚪"]


class TelegramCommander:
    """텔레그램 명령어를 수신하고 처리하는 클래스"""
    _instance = None
    _instance_lock = threading.RLock()

    #  [동시성 2026-09-05] 싱글톤 생성을 락으로 감싼다. 종전 `if cls._instance is None:` 는
    #   검사와 대입 사이가 열려 있었고, 더 나쁜 것은 **인스턴스를 먼저 대입하고 속성을 그 뒤에
    #   채운다**는 점이었다 — 두 번째 스레드는 그 사이에 들어와 '있다'고 보고 반쯤 만들어진
    #   객체를 그대로 가져간다. 초기화 도중에 파일 I/O(로거 생성)·DB 접근이 있어 GIL 이 실제로
    #   놓이므로 이론상의 경합이 아니다(실측: 8스레드 중 7개가 미완성 객체를 받는다).
    #   기동 순서상 열려 있다 — main 이 텔레그램 봇 스레드를 먼저 띄우고(telegram_cmd.start())
    #   스케줄러·트레이더는 그 뒤에 처음 만든다. 봇 스레드의 명령 처리는 이 생성자를 부른다.
    def __new__(cls, *args, **kwargs):
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = super(TelegramCommander, cls).__new__(cls)
                cls._instance._initialized = False
            return cls._instance

    def __init__(self):
        #  [동시성 2026-09-05] __init__ **전체**를 락 안에 둔다. __new__ 만 잠그면
        #   그것이 인스턴스를 돌려준 뒤 __init__ 이 끝나기 전에 다른 스레드가 들어와,
        #   `_initialized` 만 보고 **아직 채워지지 않은 객체**를 완성품으로 가져간다
        #   (실측: SystemScheduler.trader 가 없는 객체를 받는다). 가드만 잠가서는
        #   한 겹 아래로 같은 구멍이 내려갈 뿐이다.
        with self._instance_lock:
            if self._initialized:
                return
            self._initialized = True
            self.bot_token = config.TELEGRAM_BOT_TOKEN
            self.is_running = False
            self.thread = None
            self.last_update_id = 0
            self.trader = AutoTrader() # 싱글톤 인스턴스 참조
            self._trade_cache = {}
            self._trade_cache_lock = threading.Lock()
            self.session = requests.Session() # 커넥션 풀링(소켓 누수 방지)
        
            # [리팩토링] 명령어 핸들러 매핑
            self.command_handlers = {
                "/status": self._cmd_status,
                "/health": self._cmd_health,
                "/start": self._cmd_start,
                "/stop": self._cmd_stop,
                "/restart": self._cmd_restart,
                "/help": self._cmd_help,
                "/report": self._cmd_report,
                "/market": self._cmd_market,
                "/signal": self._cmd_signal,
                "/analyze": self._cmd_analyze, # [추가] AI 심층 진단
                "/ask": self._cmd_ask,
                "/chart": self._cmd_chart,
                "/stocks": self._cmd_stocks,
                "/config": self._cmd_config,
                "/history": self._cmd_history,
                "/log": self._cmd_log,
                # [PRESET_RETIRED] /preset 제거 — 전략 프리셋 폐지 (settings.py PRESET_RETIRED 주석 참조)
                "/balance": self._cmd_balance,
                "/holdings": self._cmd_holdings,
                "/position": self._cmd_position,
                "/closing": self._cmd_closing, # [추가] AI 장 마감 종합 브리핑
                "/curate": self._cmd_curate, # [추가] AI 종목 큐레이션
                "/scan": self._cmd_scan, # [추가] 트레이딩뷰 스크리너
                "/news": self._cmd_news, # [추가] AI 최신 뉴스 검색
                "/memo": self._cmd_memo, # [추가] 종목 메모 관리
                "/rules": self._cmd_rules,
                "/profit": self._cmd_profit,
                "/restrict": self._cmd_restricted,
                "/pending": self._cmd_pending,           # [추가] 미체결 조회
                "/reserves": self._cmd_reserves,         # [추가] 예약 주문 현황 및 취소
                "/addrestrict": self._cmd_addrestrict,   # [추가] 제한 종목 추가
                "/delrestrict": self._cmd_delrestrict,   # [추가] 제한 종목 해제
                "/briefing": self._cmd_briefing,         # [추가] 온디맨드 시황 브리핑
                "/stats": self._cmd_stats,               # [추가] 종목별 성과 분석
                "/calendar": self._cmd_calendar,         # [추가] 투자 캘린더(경제 이벤트·배당/실적)
                "/disclosure": self._cmd_disclosure       # [추가] 관심종목 공시 모니터링 (메뉴 6-6)
            }

    def start(self):
        if not self.bot_token: return
        if not config.ENABLE_TELEGRAM: return # [추가] 텔레그램 비활성화 시 시작 안 함
        if self.is_running: return # [추가] 중복 실행 방지

        # [추가] 명령 수신은 fail-closed 다(_handle_message). 알림 전송은 되지만 명령이
        #  전부 무시되는 상태를 운용자가 모르면 '봇이 죽었다'로 오해하므로 여기서 알린다.
        if not config.TELEGRAM_CHAT_ID:
            config.console.print(
                "[bold yellow]⚠️ TELEGRAM_CHAT_ID가 설정되지 않아 텔레그램 명령을 "
                "받지 않습니다.[/bold yellow] [dim]알림 전송은 정상입니다. "
                "tools/get_telegram_chat_id.py 로 확인해 환경변수에 넣으세요.[/dim]")
            logger.warning("[Telegram] TELEGRAM_CHAT_ID 미설정 — 모든 수신 명령을 무시합니다(fail-closed).")
        self.is_running = True
        self.thread = threading.Thread(target=self._run_loop, daemon=True, name="TelegramBot")
        self.thread.start()
        logger.debug("[Telegram] 명령어 수신 대기 시작...")

        SystemScheduler().start()

        # [추가] 봇 재시작 알림 전송
        try:
            api.send_telegram_message("🤖 [시스템 알림] 텔레그램 봇이 재연결되었습니다.", reply_markup=self._get_default_keyboard())
        except Exception as e:
            logger.error(f"[Telegram] 재시작 알림 전송 실패: {e}")

    def stop(self):
        self.is_running = False
        if self.thread:
            self.thread.join(timeout=2)

        SystemScheduler().stop()

    def _run_loop(self):
        my_thread = threading.current_thread()
        url = f"https://api.telegram.org/bot{self.bot_token}/getUpdates"
        timeout = config.TELEGRAM_POLLING_TIMEOUT
        
        while self.is_running and self.thread is my_thread:
            try:
                params = {"offset": self.last_update_id + 1, "timeout": timeout, "allowed_updates": ["message"]}
                # 매번 새로운 소켓을 열지 않고 연결을 재사용
                response = self.session.get(url, params=params, timeout=timeout + 5)
                
                if response.status_code == 200:
                    data = response.json()
                    if data.get('ok'):
                        stale = 0
                        for result in data.get('result', []):
                            self.last_update_id = result['update_id']
                            if self._handle_message(result.get('message', {})) == 'stale':
                                stale += 1
                        if stale:
                            # 한 번만 알린다 — 24시간 치 백로그면 답장이 도배된다.
                            self._send_reply(
                                f"⏳ 기동 전에 도착한 오래된 명령 {stale}건을 실행하지 않고 버렸습니다.\n"
                                f"필요하면 다시 보내주세요.")
                elif response.status_code == 409:
                    # Conflict: 다른 인스턴스가 이미 폴링 중임
                    # [수정] 자정 로그 로테이션이나 네트워크 재접속 시 일시적으로 발생할 수 있으므로 즉시 종료하지 않고 대기
                    logger.warning("[Telegram] 409 Conflict 감지. 30초 대기 후 재시도합니다.")
                    time.sleep(30)
                    
            except Exception as e:
                if self.is_running:
                    err_msg = str(e)
                    if "Max retries exceeded" in err_msg or "Network is unreachable" in err_msg or "Connection reset by peer" in err_msg:
                        logger.warning(f"[Telegram] 일시적인 네트워크 연결 오류로 폴링 재시도 중...")
                    else:
                        logger.error(f"[Telegram] Polling Error: {err_msg}")
                time.sleep(5) # 에러 시 대기

    def _handle_message(self, message):
        text = message.get('text', '').strip()
        chat_id = str(message.get('chat', {}).get('id'))
        
        # 설정된 Chat ID와 다르면 무시 (보안)
        # [Fix 2026-08-10] 종전에는 `if config.TELEGRAM_CHAT_ID and ...` 였다. 환경변수가
        #  비면 앞 항이 거짓이 되어 **검사 자체가 사라졌다** — 봇 토큰만 알면 제3자가
        #  /stop·/config·/addrestrict 를 보낼 수 있었다. 기본값이 ""(config.py)이므로
        #  기계를 옮기며 변수 하나를 빠뜨리면 조용히 인증이 꺼진 채 실계좌 봇이 돈다.
        #  fail-closed 로 뒤집는다 — 수신자를 모르면 아무 명령도 받지 않는다.
        if not config.TELEGRAM_CHAT_ID or chat_id != str(config.TELEGRAM_CHAT_ID):
            return

        # [명령 신선도] 텔레그램은 봇이 내려가 있는 동안의 메시지를 최대 24시간 큐에 쌓아
        #  두었다가 재기동 첫 폴링에서 한꺼번에 내려준다. 종전에는 그것을 전부 지금 온
        #  명령처럼 실행했다 — 어젯밤 보낸 /stop 이 오늘 아침 기동과 동시에 자동매매를
        #  다시 끄고, 장 마감 후 무시된 /start 가 다음 날 개장 전에 되살아난다. 긴 네트워크
        #  단절 뒤 재연결에서도 같은 일이 생긴다(폴링 루프가 예외를 삼키고 되돌아온다).
        #  원격 제어 명령은 '보낸 그 시점'의 의도이므로, 늦게 도착한 것은 실행하지 않는다.
        #  (버린 사실은 호출부가 모아서 1회 통지한다 — 조용히 버리면 '봇이 죽었다'로 읽힌다)
        sent_at = message.get('date')
        if sent_at:
            try:
                age = time.time() - float(sent_at)
            except (TypeError, ValueError):
                age = 0
            max_age = getattr(config, 'TELEGRAM_COMMAND_MAX_AGE_SEC', 180)
            if age > max_age:
                logger.warning(f"[Telegram] 만료된 명령 무시({int(age)}초 지남): "
                               f"{str(message.get('text', ''))[:40]}")
                return 'stale'

        # [추가] 하단 고정 메뉴 버튼 텍스트 매핑
        #  '상태 요약' 버튼의 이모지는 KOSPI 국면에 따라 바뀌므로, 나올 수 있는 값을
        #  analysis.all_regime_emojis() 에서 받아 매핑을 만든다. 손으로 나열하면 국면이
        #  늘거나 이모지를 바꿀 때 한 줄이 빠져 버튼이 조용히 안 먹는다.
        button_map = {f"{e} 상태 요약": "/status" for e in _status_button_emojis()}
        button_map.update({
            "📊 상태 요약": "/status",   # 이모지 판정 전(기동 직후) 기본 버튼
            "🟢 상태 요약": "/status",   # 옛 프리셋 이모지로 만들어진 키보드 호환
            "💰 계좌 잔고": "/balance",
            "📅 투자 일정": "/calendar",
            "📝 관심 종목": "/stocks",
            "📈 시장 지수": "/market",
            "🔎 종목 스캔": "/scan k",
            "❓ 도움말": "/help",
            "💵 일간 손익": "/profit d",
            "📜 주간 거래": "/history w",
            "📊 월간 성과": "/report m",
            "🎯 포지션": "/position",
            "🛑 거래 정지": "/stop",
            "▶️ 거래 시작": "/start",
        })
        if text in button_map:
            text = button_map[text]

        if not text.startswith('/'): return

        # 명령어 파싱 (인자 포함)
        parts = text.split()
        command = parts[0].lower()
        args = parts[1:]

        # [추가] /signal_종목코드 단축 명령어 지원
        if command.startswith('/signal_'):
            target = command.replace('/signal_', '')
            args = [target] + args
            command = '/signal'

        # [추가] /analyze_종목코드 단축 명령어 지원
        if command.startswith('/analyze_'):
            target = command.replace('/analyze_', '')
            args = [target] + args
            command = '/analyze'

        # [추가] /news_종목코드 단축 명령어 지원
        if command.startswith('/news_'):
            target = command.replace('/news_', '')
            args = [target] + args
            command = '/news'

        # [추가] /chart_종목코드 단축 명령어 지원
        if command.startswith('/chart_'):
            target = command.replace('/chart_', '')
            
            # [수정] 차트 유형(일/시/분)이 포함된 단축 명령어 지원 (/chart_h_005930 등)
            if target.startswith('h_'):
                args = ['h', target[2:]] + args
            elif target.startswith('m_'):
                args = ['m', target[2:]] + args
            elif target.startswith('d_'):
                args = ['d', target[2:]] + args
            else:
                args = [target] + args
            command = '/chart'

        # 핸들러 호출
        if command in self.command_handlers:
            def execute_cmd():
                # 명령어 처리에 앞서 접수 알림을 동기적(순차적)으로 먼저 완전히 전송
                # sleep 없이 실행 순서를 명확하게 보장함
                self._send_reply(f"⌨️ 명령어 접수: {command}", sync=True)
                try:
                    response = self.command_handlers[command](args)
                    if response:
                        self._send_reply(response)
                except Exception as e:
                    logger.error(f"[Telegram] 명령어({command}) 처리 중 에러: {e}")
                    self._send_reply("⚠️ 명령어 처리 중 시스템 오류가 발생했습니다.")
                    
            bot_executor.submit(execute_cmd)
        else:
            self._send_reply(f"⚠️ 지원하지 않는 명령어입니다: {command}\n전체 명령어 목록을 보려면 /help 를 입력해주세요.")

    def _cmd_briefing(self, args):
        self._send_reply("⏳ [AI 시황 브리핑] 실시간 글로벌 마켓 데이터를 수집하고 AI 시황 브리핑을 작성 중입니다. 잠시만 기다려주세요...")
        bot_executor.submit(SystemScheduler().execute_briefing)
        return None

    def _cmd_closing(self, args):
        self._send_reply("⏳ [AI 장 마감 종합 브리핑] 오늘 시장 흐름, 보유 종목 특이사항 및 당일 매매 내역을 종합 분석 중입니다. 잠시만 기다려주세요...")
        bot_executor.submit(SystemScheduler().execute_daily_closing_report)
        return None
            
    def _cmd_stats(self, args):
        keyword = " ".join(args).strip() if args else None
        return self._get_stock_stats_message(keyword)

    def _cmd_calendar(self, args):
        """투자 캘린더 — 주요 경제 이벤트 + 관심종목 예정 일정 (메뉴 6-5와 동일 소스)."""
        days = 30
        if args and args[0].isdigit():
            days = max(1, min(180, int(args[0])))  # 너무 긴 구간은 메시지만 길어져 무의미

        self._send_reply(f"⏳ [투자 캘린더] 향후 {days}일 경제 이벤트·배당/실적 일정을 수집 중입니다...")
        try:
            from modules.manage import events as calendar_events
            return calendar_events.build_telegram_message(days=days)
        except Exception as e:
            logger.error(f"[Telegram] 투자 캘린더 조회 실패: {e}")
            return "⚠️ 투자 캘린더 조회 중 오류가 발생했습니다."

    def _cmd_disclosure(self, args):
        """관심종목 공시 모니터링 — 메뉴 6-6과 같은 소스.

        인자로 일수를 받는다(기본 14일). '전체'/'all'을 붙이면 중요도 하한을 낮춰
        일반 공시까지 본다 — 화면 6-6은 노이즈를 줄이려고 level>=1만 보여주는데,
        원문을 훑어야 할 때가 있어 그 경로도 남긴다.
        """
        days, min_level = 14, 1
        for a in args or []:
            if a.isdigit():
                days = max(1, min(90, int(a)))   # 길게 잡아도 메시지만 길어진다
            elif a.lower() in ("all", "전체"):
                min_level = 0

        scope = " (일반 공시 포함)" if min_level == 0 else ""
        self._send_reply(f"⏳ [공시 모니터링] 최근 {days}일 관심종목 공시를 수집 중입니다{scope}...")
        try:
            from modules.manage import disclosure
            return disclosure.build_telegram_message(days=days, min_level=min_level)
        except Exception as e:
            logger.error(f"[Telegram] 공시 조회 실패: {e}")
            return "⚠️ 공시 조회 중 오류가 발생했습니다."

    def _get_stock_stats_message(self, keyword=None):
        """종목별 매매 성과 분석 조회"""
        target_account = None
        if config.session.auto_cano:
            target_account = f"{config.session.auto_cano}-{config.session.auto_acnt_prdt_cd}"
            
        trades = self._get_refined_trades_cached(target_account=target_account)

        if not trades:
            return "📭 매매 기록이 없습니다."

        # [추가] 체결된 내역만 통계에 포함 (접수, 취소 등 미체결 제외)
        trades = [r for r in trades if "체결" in r.get('order_status', '')]
        
        if not trades:
            return "📭 체결된 매매 기록이 없습니다."

        filter_code = None
        if keyword:
            code, name, _ = self._resolve_stock(keyword)
            if not code:
                return stock_search.candidates_text(keyword, "/stats <종목>")
            filter_code = code

        from collections import Counter
        stock_stats = {}
        buy_times_per_stock = {}

        trades.sort(key=lambda x: x.get('time', ''))

        for r in trades:
            code = r['code']
            if filter_code and code != filter_code:
                continue

            if code not in stock_stats:
                stock_stats[code] = {
                    'name': r['name'], 'buy': 0, 'sell': 0,
                    'profit': 0, 'rates': [], 'wins': 0,
                    'reasons': [], 'holding_secs': [],
                    'max_rate': -999.0, 'min_rate': 999.0
                }
            if code not in buy_times_per_stock:
                buy_times_per_stock[code] = []

            try:
                dt = datetime.strptime(r['time'], "%Y-%m-%d %H:%M:%S")
            except Exception as e:
                logger.debug(f"Date parse error in stats: {e}")
                dt = datetime.now()

            if r['type'] == 'buy':
                stock_stats[code]['buy'] += 1
                buy_times_per_stock[code].append(dt)
            elif r['type'] == 'sell':
                stock_stats[code]['sell'] += 1
                p = int(float(r.get('profit_amt') or 0))
                rate = float(r.get('profit_rate') or 0.0)

                stock_stats[code]['profit'] += p
                stock_stats[code]['rates'].append(rate)
                if p > 0: stock_stats[code]['wins'] += 1

                reason_raw = r.get('reason', '')
                reason_simple = "기타"
                if "반익절" in reason_raw: reason_simple = "반익절"
                elif "과열" in reason_raw: reason_simple = "과열매도"
                elif "익절" in reason_raw: reason_simple = "익절"
                elif "ATR손절" in reason_raw: reason_simple = "ATR손절"
                elif "손절" in reason_raw: reason_simple = "손절"
                elif "트레일링" in reason_raw: reason_simple = "트레일링스탑"
                elif "시간청산" in reason_raw: reason_simple = "시간청산"
                elif "추세" in reason_raw or "점수하락" in reason_raw or "매도진입" in reason_raw: reason_simple = "추세이탈"
                elif "수동" in reason_raw: reason_simple = "수동매도"
                stock_stats[code]['reasons'].append(reason_simple)

                if rate > stock_stats[code]['max_rate']: stock_stats[code]['max_rate'] = rate
                if rate < stock_stats[code]['min_rate']: stock_stats[code]['min_rate'] = rate

                if buy_times_per_stock[code]:
                    buy_dt = buy_times_per_stock[code].pop(0)
                    hold_sec = (dt - buy_dt).total_seconds()
                    stock_stats[code]['holding_secs'].append(hold_sec)

        if not stock_stats:
            return f"📭 '{keyword}' 종목의 매매 기록이 없습니다."

        msg = "📊 [종목별 성과 분석]\n"
        
        sorted_stats = sorted(stock_stats.items(), key=lambda x: x[1]['profit'], reverse=True)
        
        for code, stat in sorted_stats:
            s_cnt = stat['sell']
            win_rate = (stat['wins'] / s_cnt * 100) if s_cnt > 0 else 0.0
            avg_rate = (sum(stat['rates']) / s_cnt) if s_cnt > 0 else 0.0

            max_r = stat['max_rate'] if stat['max_rate'] != -999.0 else 0.0
            min_r = stat['min_rate'] if stat['min_rate'] != 999.0 else 0.0
            range_str = f"{max_r:+.1f}% / {min_r:+.1f}%" if s_cnt > 0 else "-"

            reason_str = "-"
            if stat['reasons']:
                c = Counter(stat['reasons'])
                most_common = c.most_common(1)[0]
                reason_str = f"{most_common[0]}({most_common[1]}회)"

            hold_str = "-"
            if stat['holding_secs']:
                avg_sec = sum(stat['holding_secs']) / len(stat['holding_secs'])
                if avg_sec < 60: hold_str = f"{int(avg_sec)}초"
                elif avg_sec < 3600: hold_str = f"{int(avg_sec//60)}분"
                elif avg_sec < 86400: hold_str = f"{int(avg_sec//3600)}시간"
                else: hold_str = f"{int(avg_sec//86400)}일"

            p_icon = "🔴" if stat['profit'] > 0 else ("🔵" if stat['profit'] < 0 else "⚪")

            item_msg = f"\n• {stat['name']} ({code})\n"
            item_msg += f"  매매: {stat['buy']} / {stat['sell']} (매수/매도)\n"
            item_msg += f"  승률: {win_rate:.1f}% | {p_icon} 총손익: {stat['profit']:+,}원\n"
            item_msg += f"  평균수익: {avg_rate:+.2f}% (Max/Min: {range_str})\n"
            item_msg += f"  주요사유: {reason_str} | 평균보유: {hold_str}\n"

            msg += item_msg

        return msg.strip()

    def _cmd_curate(self, args):
        self._send_reply("⏳ [AI 종목 큐레이션] 실시간 시장 매크로 데이터 및 뉴스를 분석하여 주도주를 발굴 중입니다. 잠시만 기다려주세요...")
        bot_executor.submit(self._execute_curate)
        return None
        
    def _execute_curate(self):
        try:
            result = theme_analysis.generate_stock_curation()
            if result:
                if result.startswith("⚠️"):
                    self._send_reply(result)
                else:
                    msg = f"{result}\n\n마음에 드는 종목이 있다면 터미널 HTS 메뉴 [7] 관심 종목 관리 -> [2] 관심 종목 검색 추가 를 통해 수동으로 등록해주세요."
                    self._send_reply(msg)
            else:
                self._send_reply("⚠️ AI 큐레이션 생성에 실패했습니다.")
        except Exception as e:
            logger.error(f"Curation error: {e}")
            self._send_reply("⚠️ 큐레이션 실행 중 오류가 발생했습니다.")

    def _cmd_scan(self, args):
        self._send_reply("⏳ [TradingView Screener] 시장을 스캔 중입니다. 잠시만 기다려주세요...")
        bot_executor.submit(self._execute_scan, args)
        return None
        
    def _execute_scan(self, args):
        try:
            from tradingview_screener import Query, Column
            import pandas as pd
        except ImportError:
            self._send_reply("⚠️ 이 기기에서는 트레이딩뷰 종목 검색을 쓸 수 없습니다. 필요한 패키지의 배포가 중단됐습니다.")
            return

        market = "korea"
        
        if args:
            arg_str = "".join(args).lower()
            if 'k' in arg_str:
                market = "korea"
            elif 'u' in arg_str:
                market = "america"

        presets = [
            ("TopGainers", "당일 급상승 상위 15종목"),
            ("TopLosers", "당일 급하락 상위 15종목"),
            ("GapUp", "갭상승 출발"),
            ("Breakout", "신고가 돌파 주도주"),
            ("Pullback", "정배열 눌림목"),
            ("VolumeMomentum", "폭발적 수급 유입"),
            ("OversoldRebound", "낙폭과대 바닥 탈출"),
            ("ValueTurnaround", "저평가 우량주 턴어라운드"),
            ("HighDividend", "고배당 상승 추세"),
            ("TrendReversal", "상승 추세 전환")
        ]

        # [단일 관리 지점] 프리셋 조건/설명/쿼리는 theme_analysis(SCREENER_*)에서 공유한다.
        #   텔레그램 프리셋 키 -> 정식 프리셋 ID 매핑
        tg_to_id = {
            "TopGainers": "gainers", "TopLosers": "losers", "GapUp": "gapup", "Breakout": "breakout", "Pullback": "pullback",
            "VolumeMomentum": "volume", "OversoldRebound": "oversold", "ValueTurnaround": "value",
            "HighDividend": "dividend", "TrendReversal": "reversal"
        }
        preset_conditions = {k: theme_analysis.screener_condition_str(market, cid) for k, cid in tg_to_id.items()}
        preset_desc = {k: theme_analysis.SCREENER_PRESETS[cid]["desc"] for k, cid in tg_to_id.items()
                       if theme_analysis.SCREENER_PRESETS[cid]["desc"]}

        try:
            market_str = "미국" if market == "america" else "국내"
            final_msg = f"🔎 [TradingView 시장 스캔 결과]\n• 시장: {market_str}\n"
            failed = []     # 건너뛴 프리셋 — 조용히 빠지면 '결과 없음'과 구분되지 않는다

            blocked = None  # 트레이딩뷰가 요청을 거부함 — 남은 조건도 똑같이 거부되므로 멈춘다
            for preset_key, desc in presets:
                # 공용 빌더로 쿼리/후처리 생성 (메뉴6 종목트렌드분석과 동일 로직)
                query, post_fn = theme_analysis.build_screener_query(market, tg_to_id[preset_key])

                count, df = 0, None
                for attempt in range(3):
                    try:
                        count, df = tv_scanner.fetch(query.get_scanner_data, asked_by_user=True)
                        break
                    except tv_scanner.ScannerBlocked as e:
                        blocked = e
                        break
                    except Exception as e:
                        if "timed out" in str(e).lower() or "timeout" in str(e).lower():
                            if attempt < 2:
                                time.sleep(1.5)
                            else:
                                logger.warning(f"TradingView Screener Timeout: {preset_key}")
                        else:
                            # [Fix 2026-09-04] 종전에는 그대로 올려보내 바깥 except 로 나갔다.
                            #  10개 프리셋 중 하나가 실패하면 — 시장마다 없는 필드 하나면
                            #  충분하다 — 그때까지 쌓아 둔 final_msg 가 통째로 버려지고
                            #  사용자는 오류 문구만 받았다. 실패한 프리셋만 건너뛴다.
                            #  (메뉴 6-2 스크리너도 같은 이유로 함께 고쳤다)
                            logger.warning(f"Screener preset '{preset_key}' failed: {e}",
                                           exc_info=True)
                            failed.append(desc)
                            break
                if blocked:
                    break

                if df is not None and not df.empty and post_fn is not None:
                    df = post_fn(df)
                
                cond_str = f" {preset_conditions[preset_key]}" if preset_key in preset_conditions else ""
                final_msg += f"\n▶ {desc}{cond_str}\n"
                if preset_key in preset_desc:
                    final_msg += f"  : {preset_desc[preset_key]}\n"
                if df is None:
                    final_msg += "  ⚠️ 조회하지 못했습니다\n"
                    continue
                if df.empty:
                    final_msg += "  📭 조건에 맞는 종목 없음\n"
                    continue
                    
                for idx, row in df.iterrows():
                    ticker = str(row.get('name', '')).strip()
                    name = str(row.get('description', ticker)).strip()
                    
                    # 국내 주식인 경우 한글 종목명 변환 (알파벳으로만 구성된 경우 API 직접 호출)
                    if market == "korea":
                        kor_name = api.get_stock_name_by_code(ticker, is_overseas=False)
                        if not kor_name or kor_name == ticker or all(ord(c) < 128 for c in kor_name.replace(' ', '')):
                            try:
                                res = api.get_current_price_data(ticker, is_overseas=False)
                                if res and res.get('rt_cd') == '0':
                                    out = res.get('output', {})
                                    fetched_name = out.get('prdt_abrv_name') or out.get('prdt_name')
                                    if fetched_name: kor_name = fetched_name
                            except Exception:
                                pass
                        if kor_name: name = kor_name

                    close = row.get('close', 0)
                    change = row.get('change', 0)
                    rsi = row.get('RSI', 0)
                    adx = row.get('ADX', 0)
                    
                    close_str = f"${close:,.2f}" if market == "america" else f"{int(close):,}원"
                    rsi_str = f"RSI: {rsi:.1f}" if pd.notna(rsi) else ""
                    adx_str = f" / ADX: {adx:.1f}" if pd.notna(adx) else ""
                    
                    extra_str = ""
                    # [Fix 2026-09-04] 종전 조건은 "ValueRebound" 였는데 그런 프리셋 키는
                    #  없다(정식 키는 ValueTurnaround). 이름이 바뀌면서 죽은 분기라,
                    #  PER 1~12 · ROE>15% 로 고른 '저평가 우량주'인데 정작 그 수치가
                    #  결과에 안 붙었다(메뉴 표에는 붙는다). 정식 ID로 판정한다.
                    if tg_to_id[preset_key] in ("value", "dividend"):
                        per = row.get('price_earnings_ttm')
                        roe = row.get('return_on_equity')
                        div = row.get('dividend_yield_recent')
                        
                        per_str = f"PER:{per:.1f}" if pd.notna(per) else ""
                        roe_str = f"ROE:{roe:.1f}%" if pd.notna(roe) else ""
                        div_str = f"배당:{div:.2f}%" if pd.notna(div) else ""
                        
                        tags = [t for t in [per_str, roe_str, div_str] if t]
                        if tags: extra_str = f" | {' '.join(tags)}"
                    
                    final_msg += f"• {name} ({ticker})\n  {close_str} ({change:+.2f}%) {rsi_str}{adx_str}{extra_str}\n\n"
                
            if failed:
                final_msg += f"\n⚠️ 조회 실패로 건너뛴 조건: {', '.join(failed)}\n"
            if blocked:
                self._send_reply(f"{final_msg}\n⛔ {blocked}")
                return
            final_msg += "\n상세 분석을 원하시면 '/analyze 종목코드'를 입력하세요."
            self._send_reply(final_msg.strip())
            
        except Exception as e:
            logger.error(f"Screener Scan Error: {e}")
            self._send_reply(f"⚠️ 스크리너 실행 중 오류가 발생했습니다.\n{e}")

    # --- 명령어 핸들러 메서드 ---
    def _cmd_status(self, args):
        self._send_reply("⏳ [시스템 상태 조회] 현재 상태 및 자산 정보를 수집 중입니다. 잠시만 기다려주세요...")
        return self.trader.get_status_message()

    def _cmd_health(self, args):
        """외부 API 장애 때도 확인 가능한 경량 운영 관제 명령."""
        return self.trader.get_health_message()

    #  [기동 실패를 성공으로 답하지 않는다 · 2026-09-07] AutoTrader.start() 는 여섯 갈래로
    #   **조용히 되돌아간다** — 방어 모드(buy_halted), 자격증명 없음(토스/실전),
    #   계좌 잠금 거부(같은 계좌로 다른 엔진이 이미 매매 중), DB 건강검진 실패
    #   (손절 기준이 든 DB 손상), 초기화 실패. 반환값이 없어 호출부는 그것을 알 수 없다.
    #   종전 응답은 그 전부에 대해 "시작했습니다" 였다.
    #   이 명령을 쓰는 사람은 화면 앞에 없다(그래서 텔레그램이다) — 자동매매가 돌고
    #   손절·트레일링이 감시 중이라고 믿게 만드는 거짓 확인은 가장 비싼 종류다.
    #   결과는 상태(is_running)로 확인한다.
    def _start_failure_reason(self):
        """기동이 거절된 이유 중 여기서 알 수 있는 것. 모르면 ''."""
        if getattr(self.trader, 'buy_halted', False):
            return f"방어 모드가 켜져 있습니다({getattr(self.trader, 'buy_halt_reason', '') or '사유 미기록'})"
        blocked = getattr(self.trader, 'start_block_reason', '')
        if blocked:
            return blocked
        return ""

    def _cmd_start(self, args):
        if self.trader.is_running:
            return "⚠️ 이미 시스템 트레이딩이 실행 중입니다."
        self.trader.start(interactive=False)
        if self.trader.is_running:
            return "🚀 시스템 트레이딩을 시작했습니다."
        reason = self._start_failure_reason()
        return ("❌ 시스템 트레이딩을 시작하지 못했습니다."
                + (f"\n사유: {reason}" if reason else "")
                + "\n\n⛔ 손절·트레일링 감시가 돌지 않습니다. 서버 로그를 확인하세요"
                  "(계좌 잠금·DB 손상·자격증명·초기화 실패 중 하나입니다).")

    def _cmd_stop(self, args):
        if not self.trader.is_running:
            return "⚠️ 실행 중인 시스템 트레이딩이 없습니다."
        else:
            # 한 단어로 멈출 수 있는 만큼, 무엇이 함께 꺼지는지 응답에서 바로 밝힌다.
            #  (상세한 보유 목록은 stop()이 보내는 종료 알림에 담긴다)
            held = 0
            try:
                held = len(getattr(self.trader, 'trailing_stop_cache', {}) or {})
            except Exception:
                held = 0
            self.trader.stop(use_status=False)
            reply = "🛑 시스템 트레이딩 중단 요청을 처리했습니다."
            if held:
                reply += f"\n\n⛔ 보유 {held}종목의 손절·트레일링 감시도 함께 멈춥니다."
            return reply

    def _cmd_restart(self, args):
        msg = []
        if self.trader.is_running:
            self.trader.stop(use_status=False)
            msg.append("🛑 시스템 트레이딩 중단 완료.")
            time.sleep(1)  # 상태 정리 대기

        self.trader.start(interactive=False)
        #  재시작은 더 나쁘다 — 멈추는 데는 성공하고 켜는 데 실패하면, 종전 응답을 믿은
        #  운용자는 **꺼진 채로 돌고 있다고** 믿는다.
        if self.trader.is_running:
            msg.append("🚀 시스템 트레이딩을 재시작했습니다.")
        else:
            reason = self._start_failure_reason()
            msg.append("❌ 다시 시작하지 못했습니다 — **중단된 상태로 남아 있습니다**."
                       + (f"\n사유: {reason}" if reason else "")
                       + "\n⛔ 손절·트레일링 감시가 돌지 않습니다. 서버 로그를 확인하세요.")
        return "\n".join(msg)

    def _cmd_help(self, args):
        return (
            "🤖 [시스템 트레이딩 봇 도움말]\n\n"
            "⚙️ [시스템 제어]\n"
            "• /start : 자동매매 시작\n"
            "• /stop : 자동매매 중단\n"
            "• /restart : 자동매매 재시작\n"
            "• /status : 시스템 상태 조회\n"
            "• /health : 운영 관제 모니터링\n"
            "• /config : 트레이딩 전략 설정값 조회\n\n"
            "💰 [계좌 및 자산]\n"
            "• /balance : 자산 및 예수금 조회\n"
            "• /holdings : 보유 종목 및 수익률 조회\n"
            "• /position : 수동 포지션 분석 조회\n"
            "• /pending : 미체결 주문 내역 조회\n"
            "• /reserves  : 예약매매 현황 및 취소 (d)\n"
            "• /profit [기간] : 실현 손익 (d/w/m/n)\n"
            "• /history [기간] : 거래 내역 (d/w/m/n)\n"
            "• /report [기간] : 성과 리포트 (d/w/m/n)\n"
            "• /stats [종목] : 종목별 매매 성과 분석\n\n"
            "📈 [시장 및 종목 분석]\n"
            "• /market [그룹] : 지수 현황 (k/u/s/r/g/c/b)\n"
            "• /signal <종목/지수> : 기술적 분석 및 진단\n"
            "• /analyze <종목/지수> : AI 종목/지수 심층 진단\n"
            "• /chart [기간] <종목/지수> : 차트 전송 (d/h/m)\n"
            "• /chart [기간] batch [그룹] : 웹차트 갱신\n"
            "• /briefing : 온디맨드 AI 시황 브리핑\n"
            "• /closing : AI 장 마감 종합 브리핑\n"
            "• /curate : 실시간 시장 주도주 AI 추천\n"
            "• /scan [시장] : 트레이딩뷰 종목 스캔 (k/u)\n"
            "• /news <종목> : AI 최신 뉴스 5개 및 링크\n"
            "• /calendar [일수] : 경제 이벤트·배당/실적 일정\n"
            "• /disclosure [일수] [all] : 관심종목 공시 모니터링\n"
            "• /ask <질문> : AI 주식/경제 자유 질문\n\n"
            "📝 [관리 및 기타]\n"
            "• /stocks : 감시 중인 관심 종목 리스트\n"
            "• /rules [종목] : 개별 트레이딩 룰 조회\n"
            "• /restrict : 트레이딩 제한 종목 조회\n"
            "• /memo [a/d/종목] : 메모 조회/추가/삭제\n"
            "• /addrestrict <종목> [사유] : 제한 종목 추가\n"
            "• /delrestrict <종목> : 제한 종목 해제\n"
            "• /log : 최근 시스템 트레이딩 로그\n"
            "• /help : 명령어 목록 확인\n\n"
            "💡 <종목>에는 코드나 이름을 씁니다. 관심 종목이 아니어도 되고, 이름이 정확하지 않으면 후보를 답합니다."
        )

    def _cmd_report(self, args):
        days = 0 # 기본값: 당일(0)
        if args:
            arg = args[0].lower()
            if arg in ["d", "day", "daily", "일간"]: days = 0
            elif arg in ["w", "week", "weekly", "주간"]: days = 7
            elif arg in ["m", "month", "monthly", "월간"]: days = 30
            elif arg.isdigit(): days = int(arg)
        return self.trader.get_performance_report(days=days)

    def _cmd_market(self, args):
        group_map = {
            'k': "국내 지수 (Domestic Indices)",
            'u': "미국 지수 (US Indices)",
            's': "섹터 및 지표 (Sectors & Indicators)",
            'r': "금리 및 환율 (Rates & FX)",
            'g': "글로벌 지수 (Global Indices)",
            'c': "원자재 (Commodities)",
            'b': "암호화폐 (Cryptocurrency)"
        }
        
        self._send_reply("⏳ [시장 지수 조회] 지수 데이터를 수집 중입니다. 약간의 시간이 소요될 수 있습니다...")
        
        if not args:
            return self._get_market_status(None)
            
        keys = "".join(args).lower()
        target_groups = []
        invalid_keys = []
        
        for k in keys:
            if k in group_map:
                if group_map[k] not in target_groups:
                    target_groups.append(group_map[k])
            else:
                if k not in invalid_keys:
                    invalid_keys.append(k)
                    
        if invalid_keys:
            return f"⚠️ 잘못된 그룹 키가 포함되어 있습니다: {', '.join(invalid_keys)}\n(사용 가능: {', '.join(group_map.keys())})"
            
        return self._get_market_status(target_groups)

    def _cmd_signal(self, args):
        if not args: return "⚠️ 종목명이나 코드를 입력해주세요.\n예: /signal 삼성전자"
        keyword = " ".join(args)
        code, name, _ = self._resolve_stock(keyword)
        if not code:
            return stock_search.candidates_text(keyword, "/signal_<종목>")
        self._send_reply(f"⏳ '{name}({code})' 기술적 분석 및 진단 중...\n(데이터 조회 및 지표 계산에 약간의 시간이 소요될 수 있습니다)")
        return self._analyze_stock(keyword)
        
    def _cmd_analyze(self, args):
        if not args: return "⚠️ 종목명이나 코드를 입력해주세요.\n예: /analyze 삼성전자"
        
        keyword = " ".join(args)
        code, name, is_overseas = self._resolve_stock(keyword)
        if not code:
            return stock_search.candidates_text(keyword, "/analyze_<종목>")

        self._send_reply(f"⏳ '{name}({code})' 심층 진단 중...\n(차트 분석 + AI 모멘텀 분석 중이므로 10~20초 소요됩니다)")
        
        try:
            df = api.get_chart_data(code, is_overseas)
            if df is None or df.empty:
                return f"⚠️ 차트 데이터를 불러올 수 없어 분석할 수 없습니다."
            
            # [추가] 실시간 현재가 조회 및 차트 당일 고가/저가 실시간 갱신 (점수 불일치 방지)
            #  (봉 반영은 KRX 정규장에만 — 정규장 밖 현재가는 NXT 체결가라 지표를 흔든다)
            live_price = 0.0
            try:
                live_price = float(api.get_current_price(code, is_overseas=is_overseas) or 0)
                indicators.apply_realtime_price(df, api.chart_overlay_price(live_price, is_overseas))
            except Exception: pass

            ind = indicators.calculate_indicators(df)
            current_price = float(df.iloc[-1]['close'])   # [판단 기준] 지표·상태·점수
            # [표시 전용] NXT 거래시간에는 살아있는 실시간가를 현재가로 보여준다.
            display_price = current_price
            if live_price > 0 and not api.chart_overlay_enabled(is_overseas) \
                    and not api.display_price_krx_fixed(is_overseas):
                display_price = live_price

            # 상태 분류를 위한 전일 RSI — calculate_indicators가 계산한 값 재사용 (중복 계산 제거·SSOT)
            prev_rsi = ind.get('prev_rsi') if len(df) >= 16 else None

            w52_pos = 0.0
            if len(df) > 0:
                w52_pos = indicators.w52_position(df, current_price)
                    
            sm_flag, _ = analysis.check_smart_money_turnaround(code, is_overseas)
            
            # [추가] 시장 국면(적응형 임계값) 보정 적용
            score_adj = 0.0
            if config.MARKET_REGIME_PARAMS.get("USE_ADAPTIVE_THRESHOLD", False) and not is_overseas:
                #  시장 구분 판정은 analysis.get_market_type 하나만 쓴다. 종전에는 현재가
                #  응답의 rprs_mrkt_kor_name 을 보는 사본을 여기서 굴렸는데, 그 필드는
                #  토스 모드 응답에 없어 코스닥 종목까지 KOSPI 국면 보정을 받았다.
                market_type = analysis.get_market_type(code)
                if market_type:
                    _, score_adj = analysis.get_market_regime(market_type)
                
            thresholds = {
                "BUY_SCORE": config.ANALYSIS_THRESHOLDS["BUY_SCORE"] + score_adj,
                "BUY_RSI_MAX": config.ANALYSIS_THRESHOLDS["BUY_RSI_MAX"],
                "WEIGHTS": config.SCORING_WEIGHTS
            }

            state, _, state_reason = analysis.classify_stock_state(
                df=df, ind=ind, prev_rsi=prev_rsi, thresholds=thresholds, w52_pos=w52_pos, smart_money=sm_flag
            )

            score, _ = analysis.calculate_score(
                df=df, ind=ind, weights=thresholds.get('WEIGHTS') if thresholds else None, smart_money=sm_flag
            )
            score = round(score, 1)

            plus_di = ind.get('plus_di')
            minus_di = ind.get('minus_di')
            dmi_str = "-"
            if plus_di is not None and minus_di is not None:
                if plus_di > minus_di:
                    dmi_str = f"+DI 우위 ({plus_di:.1f} / {minus_di:.1f})"
                elif minus_di > plus_di:
                    dmi_str = f"-DI 우위 ({plus_di:.1f} / {minus_di:.1f})"
                else:
                    dmi_str = f"중립 ({plus_di:.1f} / {minus_di:.1f})"

            is_domestic_index = not is_overseas and code in ["KOSPI", "KOSDAQ", "KOSPI200", "KOSDAQ150"]
            from modules import market
            all_idx_codes = [c for n, c in market.ALL_INDICES]
            is_index = is_domestic_index or (is_overseas and code in all_idx_codes)

            rsi_val = f"{ind['rsi']:.1f}" if ind['rsi'] is not None else "-"
            adx_val = f"{ind['adx']:.1f}" if ind['adx'] is not None else "-"
            cci_val = f"{ind['cci']:.1f}" if ind['cci'] is not None else "-"
            
            if is_index:
                price_str = f"{display_price:,.0f}" if display_price >= 1000 else f"{display_price:,.2f}"
                tech_info = (
                    f"• 현재가: {price_str}\n"
                    f"• 시스템 상태: {state} (사유: {state_reason})\n"
                    f"• 핵심 지표: RSI {rsi_val} | ADX {adx_val} | CCI {cci_val} | DMI {dmi_str}"
                )
            else:
                price_str = f"${display_price:,.2f}" if is_overseas else f"{int(display_price):,}원"
                tech_info = (
                    f"• 현재가: {price_str}\n"
                    f"• 시스템 상태: {state} (사유: {state_reason})\n"
                    f"• 퀀트 점수: {score}점 / 10점 만점\n"
                    f"• 핵심 지표: RSI {rsi_val} | ADX {adx_val} | CCI {cci_val} | DMI {dmi_str}"
                )

            if is_index:
                answer = theme_analysis.analyze_index_with_gemini(code, name, tech_info)
                return f"🤖 [AI 지수 심층 진단] {name}({code})\n\n{answer}"
            else:
                answer = theme_analysis.analyze_stock_with_gemini(code, name, tech_info)
                return f"🤖 [AI 종목 심층 진단] {name}({code})\n\n{answer}"
        except Exception as e:
            return f"⚠️ 진단 중 오류 발생: {e}"

    def _cmd_memo(self, args):
        """종목 메모 관리 (조회, 추가, 삭제)"""
        if not args:
            # 전체 메모 요약 조회
            memos = utils.get_all_stock_memos()
            if not memos: return "📭 저장된 종목 메모가 없습니다."
            
            grouped_memos = {}
            for m in memos:
                if m['code'] not in grouped_memos:
                    grouped_memos[m['code']] = {'name': m['name'], 'count': 0, 'latest': m['memo'], 'date': m['updated_at']}
                grouped_memos[m['code']]['count'] += 1
                
            msg = "📋 [전체 종목 메모 현황]\n\n"
            for code, data in grouped_memos.items():
                msg += f"• {data['name']}({code}) : {data['count']}건\n"
            msg += "\n상세조회 : /memo [종목명]\n추가 : /memo a [종목] [내용]"
            return msg
            
        subcmd = args[0].lower()
        
        if subcmd == "a":
            if len(args) < 3: return "⚠️ 사용법: /memo a [종목명/코드] [메모 내용...]"
            code, name, _, keyword, rest = self._take_stock(args[1:], rest_min=1)
            memo_text = " ".join(rest)
            if not code: return stock_search.candidates_text(keyword, f"/memo a <종목> {memo_text}")
            if utils.add_stock_memo(code, name, memo_text):
                return f"✅ '{name}' 종목에 메모가 추가되었습니다."
            return "⚠️ 메모 추가에 실패했습니다."
            
        elif subcmd == "d":
            if len(args) < 2: return "⚠️ 사용법: /memo d [메모ID 또는 종목명]"
            target = args[1]
            #  [Fix 2026-09-07] 지웠다·없었다·모른다를 갈라 답한다. 종전에는 두 답이
            #   서로 뒤바뀌어 있었다 — 없는 ID 는 DELETE 가 0행에 성공하므로 "삭제되었습니다",
            #   DB 오류는 "(존재하지 않는 ID)". 아래 갈래는 반환을 아예 보지 않아 메모가
            #   그대로 남아 있어도 "모두 삭제되었습니다"였다(셋 다 실측 재현).
            if target.isdigit():
                n = utils.delete_stock_memo_by_id(int(target))
                if n is None:
                    return "⚠️ 메모 DB 오류로 삭제하지 못했습니다. (로그를 확인하세요)"
                if n == 0:
                    return f"⚠️ 메모(ID: {target})를 찾을 수 없습니다."
                return f"🗑 메모(ID: {target})가 삭제되었습니다."
            else:
                target = " ".join(args[1:])
                code, name, _ = self._resolve_stock(target)
                if not code: return stock_search.candidates_text(target, "/memo d <종목>")
                n = utils.delete_all_stock_memos(code)
                if n is None:
                    return f"⚠️ 메모 DB 오류로 '{name}' 종목의 메모를 삭제하지 못했습니다. (로그를 확인하세요)"
                if n == 0:
                    return f"📭 '{name}' 종목에 삭제할 메모가 없습니다."
                return f"🗑 '{name}' 종목에 작성된 메모 {n}건이 삭제되었습니다."
                
        else:
            # 특정 종목 상세 조회
            keyword = " ".join(args)
            code, name, _ = self._resolve_stock(keyword)
            if not code: return stock_search.candidates_text(keyword, "/memo <종목>")
            memos = utils.get_stock_memos(code)
            if not memos: return f"📭 '{name}' 종목에 저장된 메모가 없습니다."
            
            msg = f"📝 [{name} ({code}) 메모 현황]\n\n"
            for m in memos:
                msg += f"ID: {m['id']} | {m['updated_at']}\n{m['memo']}\n\n"
            msg += "메모 삭제 : /memo d [ID]"
            return msg.strip()

    def _cmd_news(self, args):
        """/news <종목> : AI 기반 최신 뉴스 5개 및 링크 검색"""
        if not args:
            return "⚠️ 사용법: /news <종목명 또는 코드>\n(예: /news 삼성전자, /news TSLA)"
            
        keyword = " ".join(args)
        code, name, is_overseas = self._resolve_stock(keyword)
        
        display_name = name if name else keyword
        self._send_reply(f"🔍 '{display_name}'의 최신 뉴스를 수집 및 분석 중입니다... (약 10초 소요)")
        
        def _task():
            from modules import theme_analysis
            # 해외 주식은 네이버 국내 뉴스 크롤링이 안 되므로 코드를 넘기지 않음
            target_code = code if not is_overseas else None
            result = theme_analysis.get_latest_news_with_gemini(display_name, target_code)
            self._send_reply(result)
            
        bot_executor.submit(_task)
        return None

    def _cmd_ask(self, args):
        if not args:
            return "⚠️ 질문을 입력해주세요.\n예: /ask 오늘 삼성전자 주식 가격이 왜 오르는거야?"
        question = " ".join(args)
        
        self._send_reply(f"⏳ '{question}'\n\nAI가 분석 중입니다. 잠시만 기다려주세요...")
        
        answer = theme_analysis.ask_gemini(question)
        return f"🤖 [AI 답변]\n\n{answer}"

    def _cmd_chart(self, args):
        if not args:
            self._send_reply("⚠️ 종목명이나 코드를 입력해주세요.\n예: /chart [d/h/m] 삼성전자")
            return None

        period_type = 'daily'
        period_label = "일봉"
        keyword_args = args

        if args[0].lower() in ['d', 'h', 'm']:
            p = args[0].lower()
            if p == 'd': period_type, period_label = 'daily', '일봉'
            elif p == 'h': period_type, period_label = 'hourly', '시봉'
            elif p == 'm': period_type, period_label = 'intraday', '분봉'
            keyword_args = args[1:]
            
        if not keyword_args:
            self._send_reply("⚠️ 종목명이나 코드를 입력해주세요.\n예: /chart [d/h/m] 삼성전자")
            return None

        keyword = " ".join(keyword_args)
        if keyword_args[0].lower() == "batch":
            #  /chart [기간] batch [그룹] — 그룹은 A~Z 한 글자(대소문자 무관), 생략하면 A.
            from modules import chart_batch
            rest = keyword_args[1:]
            slot = rest[0].upper() if len(rest) == 1 else ("A" if not rest else None)
            if slot is None or slot not in chart_batch.GROUP_SLOTS:
                self._send_reply("⚠️ 그룹은 A~Z 중 한 글자입니다.\n예: /chart batch B · /chart h batch c")
                return None
            self._send_batch_charts(period_type, period_label, slot)
            return None
        self._send_chart(keyword, period_type, period_label)
        return None

    def _cmd_stocks(self, args):
        return self._get_monitoring_list()

    def _cmd_config(self, args):
        return self._get_strategy_config()

    def _cmd_rules(self, args):
        custom_rules = db_manager.db.get_all_stock_strategies()
        custom_rules = auto_trade._enrich_rules_with_weights(custom_rules)
        if not custom_rules:
            return "📭 설정된 개별 종목 룰이 없습니다."

        target = " ".join(args).strip()
        filtered_rules = []

        if target:
            for r in custom_rules:
                if target.upper() == r['code'] or target in r['name']:
                    filtered_rules.append(r)
            
            if not filtered_rules:
                return f"📭 '{target}'에 대한 개별 룰 설정이 없습니다."
        else:
            filtered_rules = custom_rules

        msg = f"🔧 [개별 종목 룰 ({len(filtered_rules)}개)]\n"
        for r in filtered_rules:
            code = r['code']
            name = r['name']
            
            memo_part = f"   메모: {r.get('memo', '')}\n" if r.get('memo') else ""
            
            # [추가] 가중치 표시
            w_str = "기본"
            if r.get('weights'):
                try:
                    w = r['weights']
                    if isinstance(w, str): w = json.loads(w)
                    if isinstance(w, dict):
                        w_str = f"{w.get('TREND',0):.1f}/{w.get('MOMENTUM',0):.1f}/{w.get('STRENGTH',0):.1f}/{w.get('SYNERGY',0):.1f}"
                except Exception as e:
                    logger.debug(f"Weight parse error in _cmd_rules: {e}")
                
            sl_str = f"ATR(x{r.get('atr_stop_multiplier', 2.0)})" if r.get('use_atr_stop') else f"{r['stop_loss']}%"
            #  [Fix 2026-09-04] 기한 폴백이 리터럴 10 이었다 — 정본은 config(현재 15)이고
            #   룰에 값이 없으면 판정도 그리로 폴백한다. 안내가 실제 청산 기한과 달랐다.
            from modules.auto_trade import common as _at_common

            msg += (f"\n• {name}({code})\n"
                    f"   매수: {r['buy_score']}점 / RSI {r.get('buy_rsi', 65.0)}↓ / 체결 {r.get('buy_vol_strength', config.ANALYSIS_THRESHOLDS.get('BUY_VOL_STRENGTH', 100.0))}% / 비대칭 {auto_trade.rule_value(r, 'buy_ask_bid_ratio', config.ANALYSIS_THRESHOLDS.get('BUY_ASK_BID_RATIO', 1.0))}배↑\n"
                    f"   청산: 익절 +{r['take_profit']}% / 과열 RSI {r.get('take_profit_rsi', 75.0)}↑ / TS +{r['ts_activation']}%(-{r['ts_callback']}%) / 기한 {_at_common.effective_time_stop_days(rule=r)}일\n"
                    f"   리스크: 비중 {config.format_invest_ratio(r.get('invest_ratio'))} / 손절 {sl_str}\n"
                    f"   가중치: {w_str}\n"
                    f"{memo_part}")
        return msg

    def _cmd_restricted(self, args):
        data = auto_trade.load_restricted_stocks()
        if not data:
            return "📭 트레이딩 제한 종목이 없습니다."

        msg = f"🚫 [트레이딩 제한 종목 ({len(data)}개)]\n"
        for code, info in data.items():
            name = info.get('name', code)
            
            global_memo = info.get('memo', '')
            accounts = info.get('accounts', {})
            
            memo_parts = []
            if global_memo:
                memo_parts.append(f"전체: {global_memo}")
            for acc, acc_info in accounts.items():
                if isinstance(acc_info, str):
                    memo_parts.append(f"{acc.rstrip('-')}(지정계좌): {acc_info}")
                else:
                    a_type = acc_info.get("type", "지정계좌")
                    a_memo = acc_info.get("memo", "")
                    memo_parts.append(f"{acc.rstrip('-')}({a_type}): {a_memo}")
                
            display_memo = " | ".join(memo_parts) if memo_parts else "-"
            msg += f"\n• {name}({code})\n   메모: {display_memo}"
        return msg

    def _cmd_addrestrict(self, args):
        if not args:
            return "⚠️ 사용법: /addrestrict <종목명/코드> [사유]\n(예: /addrestrict 삼성전자 어닝쇼크)"
            
        code, name, is_overseas, keyword, rest = self._take_stock(args)
        if not code:
            return stock_search.candidates_text(keyword, " ".join(["/addrestrict <종목>"] + rest))
            
        memo = " ".join(rest) or "텔레그램 원격 차단"
        
        auto_trade.add_restricted_stock(code, name, memo, is_overseas=is_overseas)

        msg = (f"🚫 [제한 종목 추가 완료]\n• 종목: {name}({code})\n• 사유: {memo}\n\n"
               f"즉시 글로벌 자동매매 대상에서 차단되었습니다.")
        # [2026-09-20] _resolve_stock 은 관심종목에 없는 6자리·영문 입력을 '코드'로 받아들이고,
        #  종목명을 못 찾으면 입력값을 이름으로 되돌려 준다. 제한은 안전장치라 오타로 엉뚱한
        #  코드가 등록되면 **의도한 종목은 제한되지 않은 채** '완료'만 남는다 — 이름을 확인하지
        #  못한 등록은 그 사실을 밝힌다(등록 자체는 무해하므로 막지 않는다).
        if str(name or "").strip().upper() == str(code).strip().upper():
            msg += ("\n\n⚠️ 종목명을 확인하지 못한 코드입니다 — 오타라면 의도한 종목은 제한되지 않은 상태입니다. "
                    "/restricted 로 목록을 확인하세요.")
        # [무엇이 함께 꺼지는가] 제한은 매수만 막는 것이 아니라 **매도 판정에서도 통째로
        #  뺀다** — 들고 있는 종목이면 손절·트레일링이 그 순간 멈춘다. /stop 은 이 사실을
        #  응답에서 밝히는데 여기는 "차단되었습니다"로만 끝나, 같은 크기의 결정을 더 가벼운
        #  말로 안내하고 있었다. 보유 중일 때만 덧붙인다(안 든 종목엔 해당 없는 경고다).
        try:
            held = code in (getattr(self.trader, 'trailing_stop_cache', {}) or {})
        except Exception:
            held = False
        if held:
            msg += ("\n\n⛔ 이 종목은 보유 중입니다 — 손절·트레일링 자동 청산도 함께 멈춥니다.\n"
                    "(손절선을 이탈하면 알림은 계속 갑니다. 청산은 직접 하셔야 합니다)")
        return msg

    def _cmd_delrestrict(self, args):
        if not args:
            return "⚠️ 사용법: /delrestrict <종목명/코드>"
            
        keyword = " ".join(args)
        code, name, _ = self._resolve_stock(keyword)
        if not code:
            return stock_search.candidates_text(keyword, "/delrestrict <종목>")
            
        data = auto_trade.load_restricted_stocks()
        if code not in data:
            return f"⚠️ '{name}({code})' 종목은 현재 제한 목록에 없습니다."

        # [계좌 스코프 보존] 항목을 통째로 지우면 안 된다. /addrestrict가 넣는 것은
        #  전역 차단뿐인데, 같은 종목에 '계좌별 수동매매 보호'(운용자가 그 계좌에서 직접
        #  매수해 시스템 자동매도에서 제외된 상태)가 함께 붙어 있을 수 있다. 통째 삭제는
        #  운용자가 무관한 전역 차단을 푸는 순간 그 보호까지 조용히 걷어내고, 시스템이
        #  운용자의 수동 매수분을 제 손절 기준으로 청산하게 만든다.
        #  remove_restricted_stock(cano 미지정)은 전역 사유만 비우고 계좌 스코프는 남기며,
        #  남은 사유가 하나도 없을 때만 항목을 삭제한다.
        auto_trade.remove_restricted_stock(code)

        remaining = auto_trade.load_restricted_stocks().get(code, {})
        accounts = remaining.get('accounts', {}) if remaining else {}
        msg = f"✅ [제한 종목 해제 완료]\n• 종목: {name}({code})\n\n전역 자동매매 제한이 해제되었습니다."
        if accounts:
            acc_list = ", ".join(accounts.keys())
            msg += (f"\n\n⚠️ 계좌별 제한은 그대로 남아 있습니다: {acc_list}\n"
                    f"(운용자가 해당 계좌에서 직접 매수한 종목이라 시스템 자동매도에서 제외된 상태입니다. "
                    f"해제하려면 메뉴에서 계좌를 지정해 푸십시오.)")
        return msg

    def _cmd_pending(self, args):
        self._send_reply("⏳ [미체결 주문 내역] 데이터를 조회 중입니다. 잠시만 기다려주세요...", sync=True)
        
        accounts = []
        if config.session.cano:
            accounts.append((config.session.cano, config.session.acnt_prdt_cd, "실전"))
        
        if config.session.auto_cano and config.session.auto_cano != config.session.cano:
            accounts.append((config.session.auto_cano, config.session.auto_acnt_prdt_cd, "자동"))

        msg = "⏳ [미체결 주문 내역]\n"
        has_any_orders = False
        failed_scopes = []      # 조회 실패한 계좌·시장 ('없음'과 구분해 밝힌다)

        for cano, acnt, label in accounts:
            with utils.AccountContext(cano):
                #  None = 조회 실패다. '미체결 없음'으로 답하면 운영자가 주문이 정리된
                #  줄 알고 다시 낸다 — 실패는 실패라고 말한다.
                try:
                    dom_orders = api.get_domestic_open_orders(cano, acnt)
                except Exception as e:
                    logger.error(f"국내 미체결 조회 에러: {e}")
                    dom_orders = None
                if dom_orders is None:
                    failed_scopes.append(f"{label} 국내")
                    dom_orders = []

                try:
                    us_orders = api.get_overseas_open_orders(cano, acnt)
                except Exception as e:
                    logger.error(f"해외 미체결 조회 에러: {e}")
                    us_orders = None
                if us_orders is None:
                    failed_scopes.append(f"{label} 해외")
                    us_orders = []
                
                if dom_orders or us_orders:
                    has_any_orders = True
                    msg += f"\n[{label} 계좌: {cano}-{acnt}]\n"
                    
                    for o in (dom_orders or []):
                        name = o.get('prdt_name')
                        pdno = o.get('pdno')
                        odno = o.get('odno')
                        rmn_qty = api.safe_int(o.get('rmn_qty', 0) or o.get('psbl_qty', 0))
                        ord_unpr = api.safe_int(o.get('ord_unpr', 0))
                        
                        sll_buy = o.get('sll_buy_dvsn_cd_name', '').strip()
                        if not sll_buy:
                            cd = o.get('sll_buy_dvsn_cd', '')
                            sll_buy = "매도" if cd == '01' else ("매수" if cd == '02' else cd)
                            
                        price_str = f"{ord_unpr:,}원" if ord_unpr > 0 else "시장가"
                        msg += f"• [국내] {sll_buy} | {name}({pdno})\n  잔량: {rmn_qty}주 | 단가: {price_str} | No.{odno}\n"
                        
                    for o in (us_orders or []):
                        name = o.get('prdt_name')
                        pdno = o.get('pdno')
                        odno = o.get('odno')
                        
                        qty_val = o.get('nccs_qty', 0)
                        if not qty_val or str(qty_val).strip() == "": qty_val = 0
                        rmn_qty = api.safe_int(float(qty_val))
                        
                        ord_unpr = 0.0
                        for key in ['ft_ord_unpr3', 'ft_ord_unpr', 'ord_unpr', 'ord_init_unpr', 'ovrs_ord_unpr']:
                            val = o.get(key)
                            if val and str(val).strip():
                                try:
                                    f_val = float(val)
                                    if f_val > 0:
                                        ord_unpr = f_val
                                        break
                                except ValueError:
                                    pass
                                
                        sll_buy_code = o.get('sll_buy_dvsn_cd')
                        sll_buy = "매수" if sll_buy_code == "02" else ("매도" if sll_buy_code == "01" else sll_buy_code)
                        
                        price_str = f"${ord_unpr:,.2f}" if ord_unpr > 0 else "시장가"
                        msg += f"• [해외] {sll_buy} | {name}({pdno})\n  잔량: {rmn_qty}주 | 단가: {price_str} | No.{odno}\n"
        
        if failed_scopes:
            #  '없습니다'보다 먼저 밝힌다 — 실패를 '없음'으로 읽으면 중복 주문이 나간다.
            msg += (f"\n⚠️ 조회에 실패한 곳이 있습니다: {', '.join(failed_scopes)}. "
                    f"위 목록에는 빠져 있습니다 — '주문 없음'이 아닙니다.\n")
        elif not has_any_orders:
            msg += "\n미체결 주문이 없습니다."

        return msg.strip()

    def _cmd_reserves(self, args):
        from modules import trading
        if not args:
            return trading.get_reserved_orders_summary()
            
        subcmd = args[0].lower()
        if subcmd in ["d", "del", "delete", "cancel", "c"]:
            if len(args) < 2:
                return "⚠️ 사용법: /reserves d [예약주문ID]\n(다중: 5, 6 / 전체: 0)"
                
            orders = db_manager.db.get_pending_reserved_orders()
            if not orders:
                return "📭 취소할 예약 주문이 없습니다."
                
            raw_ids = " ".join(args[1:]).replace(',', ' ').split()
            
            if "0" in raw_ids or "all" in [x.lower() for x in raw_ids]:
                cancel_ids = [str(o['id']) for o in orders]
            else:
                cancel_ids = [cid.strip() for cid in raw_ids if cid.strip().isdigit()]
            
            if not cancel_ids:
                return "⚠️ 유효한 예약 주문 ID를 입력해주세요."
                
            canceled_msgs = []
            
            for cid in cancel_ids:
                cancel_id = int(cid)
                target_order = next((o for o in orders if o['id'] == cancel_id), None)
                
                if not target_order:
                    canceled_msgs.append(f"⚠️ 대기 중인 예약 주문(ID: {cancel_id})을 찾을 수 없습니다.")
                    continue
                    
                t_type = "매수" if target_order['order_type'] == 'buy' else "매도"
                # 조건부 취소 — 목록을 뽑은 뒤 감시 스레드가 발동시켰을 수 있다.
                #  무조건 덮으면 거래소엔 주문이 나갔는데 기록만 취소가 된다
                #  (db_manager.cancel_reserved_order 주석).
                if not db_manager.db.cancel_reserved_order(cancel_id, reason="사용자 수동 취소"):
                    canceled_msgs.append(
                        f"⚠️ {target_order['name']} ({t_type}, ID: {cancel_id})은 이미 발동/처리 중이라 "
                        f"취소하지 못했습니다. /pending 으로 확인하세요.")
                    continue

                canceled_msgs.append(f"🗑️ [예약 취소 완료] {target_order['name']} ({t_type}, ID: {cancel_id})")
                
            return "\n".join(canceled_msgs)
        else:
            return "⚠️ 알 수 없는 명령어입니다.\n사용법:\n• 전체 현황: /reserves\n• 특정 취소: /reserves d [ID,ID,...]"

    def _cmd_profit(self, args):
        days = 0
        if args:
            arg = args[0].lower()
            if arg in ["d", "day", "daily", "일간"]: days = 0
            elif arg in ["w", "week", "weekly", "주간"]: days = 7
            elif arg in ["m", "month", "monthly", "월간"]: days = 30
            elif arg.isdigit(): days = int(arg)
        
        period_str = "일간" if days == 0 else ("주간" if days == 7 else ("월간" if days == 30 else f"최근 {days}일"))
        self._send_reply(f"⏳ [{period_str} 손익 조회] 매매 내역 및 자산 데이터를 분석 중입니다. 데이터 양에 따라 시간이 다소 소요될 수 있습니다...")

        now = datetime.now()
        today_str = now.strftime("%Y-%m-%d")
        start_dt = (now - timedelta(days=days)).strftime("%Y-%m-%d")
        end_dt = today_str
        
        # [추가] 타겟 계좌 문자열 생성 및 현재 총 자산/기초 자산 조회
        target_cano = config.session.auto_cano
        acnt = config.session.auto_acnt_prdt_cd
        if not target_cano:
            target_cano = config.session.cano
            acnt = config.session.acnt_prdt_cd
            
        target_account = f"{target_cano}-{acnt}"
        
        current_asset = 0
        sec_buy = 0
        sec_pl = 0
        #  [Fix 2026-09-08] 자산 집계는 구간별로 실패해도 **숫자로** 나온다(그만큼 작을
        #   뿐이다 — account.get_asset_status_data 의 degraded 주석). 그 값이 여기서
        #   '총 계좌 자산 증감'의 분자가 되므로, 국내 잔고 한 번 못 읽은 것이 큰 손실로
        #   보고된다. 자동매매는 이 표식을 읽고 판단을 미루는데 사람에게 가는 이 화면만
        #   표식을 버리고 있었다.
        asset_degraded = []
        try:
            with utils.AccountContext(target_cano):
                asset_data = account.get_asset_status_data(target_cano, acnt)
                if asset_data:
                    current_asset = asset_data.get('tot_asset', 0)
                    sec_buy = asset_data.get('sec_buy', 0)
                    sec_pl = asset_data.get('sec_pl', 0)
                    asset_degraded = list(asset_data.get('degraded') or [])
        except Exception as e:
            logger.error(f"Profit 자산 조회 실패: {e}")

        initial_asset = db_manager.db.get_daily_asset(start_dt, target_account)

        # 시장 대비 성과 계산 (KOSPI)
        kospi_rate = 0.0
        try:
            kospi_df = analysis.get_domestic_index_data("KOSPI")
            if kospi_df is not None and not kospi_df.empty:
                s_dt = start_dt.replace('-', '')
                e_dt = end_dt.replace('-', '')
                
                if 'date' in kospi_df.columns:
                    def to_yyyymmdd(x):
                        if hasattr(x, 'strftime'): return x.strftime('%Y%m%d')
                        return str(x).replace('-', '')[:8]
                    
                    dates = kospi_df['date'].apply(to_yyyymmdd)
                    mask = (dates >= s_dt) & (dates <= e_dt)
                    period_df = kospi_df[mask]
                    if not period_df.empty:
                        first_idx = kospi_df.index.get_loc(period_df.index[0])
                        last_idx = kospi_df.index.get_loc(period_df.index[-1])
                        
                        if first_idx > 0:
                            start_val = kospi_df.iloc[first_idx - 1]['close']
                        else:
                            start_val = kospi_df.iloc[first_idx]['close']
                            
                        end_val = kospi_df.iloc[last_idx]['close']
                        if start_val > 0:
                            kospi_rate = ((end_val - start_val) / start_val) * 100
        except Exception as e:
            logger.error(f"KOSPI 지수 조회 실패: {e}")

        if days == 0:
            title = "📅 [일간 실현 손익]"
        elif days == 7:
            title = "📅 [주간 실현 손익 (최근 7일)]"
        elif days == 30:
            title = "📅 [월간 실현 손익 (최근 30일)]"
        else:
            title = f"📅 [기간별 실현 손익 (최근 {days}일)]"
            
        all_trades = self._get_refined_trades_cached(target_account=None)
        
        trades = []
        for t in all_trades:
            t_date = t.get('time', '')[:10]
            if start_dt <= t_date <= end_dt:
                trades.append(t)
                
        # [추가] 체결된 내역만 통계에 포함 (접수, 취소 등 미체결 제외)
        trades = [r for r in trades if "체결" in r.get('order_status', '')]
            
        stats = self.trader._calculate_statistics(trades)
        
        # 매도(청산) 내역만 필터링하여 손익 합산
        sell_trades = [t for t in trades if "매도" in t.get('type', '') or "sell" in t.get('type', '').lower()]

        total_sell_amt = 0
        total_buy_amt_for_sell = 0
        gross_profit = 0
        gross_loss = 0
        
        for t in sell_trades:
            qty = api.safe_int(t.get('qty'))
            price = api.safe_float(t.get('price'), default=0.0)
            profit = int(t.get('profit_amt') or 0)
            
            if profit > 0: gross_profit += profit
            else: gross_loss += abs(profit)
            
            sell_amt = qty * price
            buy_amt = sell_amt - profit
            
            total_sell_amt += sell_amt
            total_buy_amt_for_sell += buy_amt
            
        profit_factor = (gross_profit / gross_loss) if gross_loss > 0 else (99.9 if gross_profit > 0 else 0.0)
            
        msg = f"{title}\n기간: {start_dt} ~ {end_dt}\n\n"
        
        if not stats['sell_trades_exist']:
            msg += "실현된 손익이 없습니다."
        else:
            total_profit = stats['total_profit']
            tot_roi = (total_profit / total_buy_amt_for_sell * 100) if total_buy_amt_for_sell > 0 else 0.0
            
            msg += "[손익 현황]\n"
            if initial_asset and current_asset > 0:
                total_asset_profit = int(current_asset - initial_asset)
                total_asset_roi = (total_asset_profit / initial_asset * 100) if initial_asset > 0 else 0.0
                
                msg += f"총 계좌 시작 자산: {int(initial_asset):,}원\n"
                msg += f"총 계좌 현재 자산: {current_asset:,}원\n"
                msg += f"총 계좌 자산 증감: {total_asset_profit:+,}원 ({total_asset_roi:+.2f}%)\n"
                if asset_degraded:
                    msg += (f"⚠️ 자산 집계 일부 실패({', '.join(asset_degraded)}) — "
                            f"위 현재 자산·증감은 그만큼 적게 잡힌 값입니다.\n")
            else:
                msg += "총 계좌 자산 증감: - (데이터 부족)\n"
                
            msg += f"총 실현 손익: {total_profit:+,}원 (매매원금 대비 {tot_roi:+.2f}%)\n"
            unrealized_roi = (sec_pl / sec_buy * 100) if sec_buy > 0 else 0.0
            msg += f"현재 평가 손익: {sec_pl:+,}원 ({unrealized_roi:+.2f}%)\n"
            
            total_invested = total_buy_amt_for_sell + sec_buy
            total_net_profit = total_profit + sec_pl
            strategy_roi = 0.0
            if total_invested > 0:
                strategy_roi = (total_net_profit / total_invested) * 100
            msg += f"현재 전략 손익: {total_net_profit:+,}원 (실현+평가 손익 {strategy_roi:+.2f}%)\n"

            msg += "\n[시장 대비 성과]\n"
            msg += f"코스피 지수: {kospi_rate:+.2f}%\n"
            
            if total_invested > 0:
                alpha = strategy_roi - kospi_rate
                # [수정] 초과/부진 여부를 명시적으로 표시하여 가독성 향상
                if alpha > 0:
                    msg += f"시장 대비 초과 수익 (Outperform): +{alpha:.2f}%\n"
                else:
                    msg += f"시장 대비 성과 (Underperform): {alpha:.2f}%\n"
            else:
                msg += "시장 대비 성과: -\n"
                
            msg += "\n[매매 요약]\n"
            msg += f"총 매입금액: {int(total_buy_amt_for_sell):,}원\n"
            msg += f"총 매도금액: {int(total_sell_amt):,}원\n"
            
            trade_profit = total_sell_amt - total_buy_amt_for_sell
            trade_roi = (trade_profit / total_buy_amt_for_sell * 100) if total_buy_amt_for_sell > 0 else 0.0
            msg += f"총 매매손익: {int(trade_profit):+,}원 ({trade_roi:+.2f}%)\n"
            
            pf_str = f"{profit_factor:.2f}" if profit_factor != 99.9 else "Inf"
            msg += f"평균 손익비: {pf_str}\n"

        return msg.strip()

    def _cmd_history(self, args):
        days = 0 # 기본값: 당일 조회
        if args:
            arg = args[0].lower()
            if arg in ["d", "day", "daily", "일간"]: days = 0
            elif arg in ["w", "week", "weekly", "주간"]: days = 7
            elif arg in ["m", "month", "monthly", "월간"]: days = 30
            elif arg.isdigit(): days = int(arg)
        return self._get_trade_history(days)

    def _cmd_log(self, args):
        return self.trader.get_recent_logs()

    # [PRESET_RETIRED] _cmd_preset / _get_preset_status 제거 (2026-08-30).
    #  전략 프리셋은 2026-07-20 폐지됐고 command_handlers 에서 /preset 을 뺐는데,
    #  두 메서드는 남아 아무도 부르지 않은 채 settings.apply_strategy_preset 을
    #  가리키고 있었다(전체 스위트 실행률 3~6%). 폐지된 레버가 핸들러 한 줄 등록만으로
    #  되살아나는 상태였다 — 그 프리셋은 진입 임계값·손절·TS 폭·스코어 가중치를 통째로
    #  덮어쓴다(설정 메뉴에서 봉인한 키들이다). 폐지 근거는 settings.py PRESET_RETIRED 주석.
    #  현재 설정과 기본값의 차이는 /config 가 보여준다.

    def _cmd_balance(self, args):
        self._send_reply("⏳ [계좌 잔고 조회] 자산 및 잔고 정보를 수집 중입니다. 잠시만 기다려주세요...")
        target_cano = config.session.auto_cano
        acnt = config.session.auto_acnt_prdt_cd
        
        if not target_cano:
            target_cano = config.session.cano
            acnt = config.session.acnt_prdt_cd

        try:
            with utils.AccountContext(target_cano):
                # account 모듈의 통합 데이터 조회 함수 사용
                data = account.get_asset_status_data(target_cano, acnt)
                
                if not data:
                     return "⚠️ 자산 조회 실패 (데이터 없음)"
                
                # 수익률 계산
                roi = 0.0
                if data['sec_buy'] > 0:
                    roi = (data['sec_pl'] / data['sec_buy']) * 100
                
                # 총 예수금 계산
                total_deposit = data['dep_dom'] + data['dep_ovs']

                msg = f"💰 [계좌 자산 현황]\n"
                msg += f"총 평가금액: {data['tot_asset']:,}원\n"
                msg += f"총 예수금(D+0): {total_deposit:,}원\n"
                msg += f"  • 원화: {data['dep_dom']:,}원\n"
                
                msg += f"    └ D+1 (익일): {data['d1_dep']:,}원\n"
                msg += f"    └ D+2 (가수도): {data['d2_dep']:,}원\n"

                next_plus = data.get('next_day_plus', 0)
                next_minus = data.get('next_day_minus', 0)
                if next_plus > 0:
                    msg += f"    └ 익일결재(+): {next_plus:,}원\n"
                if next_minus > 0:
                    msg += f"    └ 익일결재(-): {next_minus:,}원\n"

                msg += f"  • 외화: {data['dep_ovs']:,}원\n"
                
                # [추가] 주문가능금액 표시
                ord_psbl = data.get('order_possible')
                if ord_psbl is None:
                    try:
                        bal = api.get_deposit_balance(target_cano, acnt, skip_balance_check=True)
                        if bal: ord_psbl = bal.get('order_possible', 0)
                    except Exception as e:
                        logger.debug(f"ord_psbl fallback balance fetch error: {e}")
                
                if ord_psbl is None: ord_psbl = 0
                msg += f"주문가능금액: {ord_psbl:,}원\n"
                msg += f"출금가능금액: {data['withdraw']:,}원\n\n"
                
                msg += f"유가증권매입: {data['sec_buy']:,}원\n"
                msg += f"유가증권평가: {data['sec_eval']:,}원\n"
                if data.get('ovrs_eval_krw', 0) > 0:
                    msg += f"  └ 해외주식(원화): {data['ovrs_eval_krw']:,}원\n"

                msg += f"평가손익(보유): {data['sec_pl']:+,}원 ({roi:.2f}%)\n\n"
                
                msg += f"금일매수: {data['buy_today']:,}원\n"
                msg += f"금일매도: {data['sell_today']:,}원\n"
                msg += f"금일비용: {data['total_cost']:,}원\n"
                
                msg += f"실현손익: {data['realized_pl']:+,}원"

                #  구간별 조회 실패는 총액을 **줄이기만** 하고 예외를 내지 않는다.
                #   못 읽었다는 사실을 적지 않으면 그 숫자가 실제 자산으로 읽힌다.
                _deg = list(data.get('degraded') or [])
                if _deg:
                    msg += (f"\n\n⚠️ 집계하지 못한 구간: {', '.join(_deg)} — "
                            f"위 금액은 그만큼 빠진 값입니다(실제 자산이 준 것이 아닙니다).")

                return msg

        except Exception as e:
            return f"⚠️ 자산 조회 중 오류 발생: {str(e)}"

    def _cmd_holdings(self, args):
        target_cano = config.session.auto_cano
        acnt = config.session.auto_acnt_prdt_cd
        
        if not target_cano:
            target_cano = config.session.cano
            acnt = config.session.acnt_prdt_cd

        try:
            with utils.AccountContext(target_cano):
                holdings, summary = api.get_domestic_balance(target_cano, acnt)
            
            #  holdings is None = 조회 실패다. 아래의 '없음' 응답으로 흘려보내면 운영자가
            #  포지션이 정리된 줄 안다 — 손절 판단이 그 위에 선다([[unknown-vs-empty]]).
            if holdings is None:
                return "⚠️ 잔고를 조회하지 못했습니다 — '보유 없음'이 아닙니다.\n(증권사 API 응답 실패, 잠시 후 다시 시도하세요)"
            # [수정] 보유수량 0 초과인 종목만 필터링
            valid_holdings = [h for h in holdings if api.safe_int(h.get('hldg_qty')) > 0] if holdings else []
            
            # [추가] 제한 종목 및 개별 룰 로드
            restricted_stocks = auto_trade.get_restricted_stocks()
            custom_rules = db_manager.db.get_all_stock_strategies()
            rules_map = {r['code']: True for r in custom_rules}

            if not valid_holdings:
                return "📋 [보유 종목] 없음"
            
            def _decorate(code, name):
                if code in restricted_stocks: name += "-"
                if code in rules_map: name += "+"
                return name

            # [수정] 표기는 공용 포매터로 통일 (/status·시작/종료 알림과 동일 형식)
            from modules import account
            analysis_results = account.run_holding_analysis(valid_holdings, [], restricted_stocks,
                                                            account=f"{target_cano}-{acnt}")
            msg = auto_trade.format_holdings_block(valid_holdings, name_decorator=_decorate, analysis_results=analysis_results)

            # [추가] 총 매입금액 직접 계산용 (API 0일 경우 대비)
            calc_total_pchs = sum(
                int(api.safe_int(h.get('hldg_qty')) * float(h.get('pchs_avg_pric') or 0)) for h in valid_holdings
            )

            # [추가] 총 평가금액 및 손익 요약
            if summary and len(summary) > 0:
                s_data = summary[0]
                
                # 총 주식 평가금액
                stock_evlu = api.safe_int(s_data.get('scts_evlu_amt'))
                if stock_evlu == 0 and valid_holdings:
                    stock_evlu = sum(api.safe_int(h.get('evlu_amt')) for h in valid_holdings)
                
                # 총 평가손익
                tot_profit = api.safe_int(s_data.get('evlu_pfls_smtl_amt'))
                if tot_profit == 0 and valid_holdings:
                    tot_profit = sum(api.safe_int(h.get('evlu_pfls_amt')) for h in valid_holdings)
                
                # [추가] 수익률 계산
                tot_pchs = api.safe_int(s_data.get('pchs_amt_smtl'))
                if tot_pchs == 0: tot_pchs = calc_total_pchs
                
                total_rate = 0.0
                if tot_pchs > 0:
                    total_rate = (tot_profit / tot_pchs) * 100
                
                msg += f"\n\n 총 평가금액: {stock_evlu:,}원"
                msg += f"\n 총 평가손익: {tot_profit:+,}원 ({total_rate:+.2f}%)"

            return msg
        except Exception as e:
            return f"⚠️ 보유 종목 조회 중 오류 발생: {str(e)}"

    def _cmd_position(self, args):
        try:
            from modules import account, auto_trade
            positions = account.load_manual_positions()
            if not positions:
                return "📋 [포지션 분석] 저장된 수동 포지션이 없습니다."
            
            priced = []
            for pos in positions:
                cur_price = api.get_current_price(pos['code'], pos['is_overseas'])
                if not cur_price or cur_price <= 0:
                    continue
                pos['current_price'] = float(cur_price)
                pos['profit_rate'] = ((pos['current_price'] - pos['buy_price']) / pos['buy_price']) * 100
                priced.append(pos)
                
            if not priced:
                return "📋 [포지션 분석] 현재가를 조회할 수 있는 종목이 없습니다."
                
            holding_analysis = account._analyze_manual_positions(priced)
            
            valid_holdings = []
            for p in priced:
                valid_holdings.append({
                    'pdno': p['code'],
                    'prdt_name': p['name'],
                    'hldg_qty': p['qty'],
                    'prpr': p['current_price'],
                    'pchs_avg_pric': p['buy_price'],
                    'evlu_amt': p['current_price'] * p['qty'],
                    'evlu_pfls_amt': (p['current_price'] - p['buy_price']) * p['qty'],
                    'evlu_pfls_rt': p['profit_rate']
                })
                
            restricted_stocks = auto_trade.get_restricted_stocks()
            custom_rules = db_manager.db.get_all_stock_strategies()
            rules_map = {r['code']: True for r in custom_rules}
            
            def _decorate(code, name):
                if code in restricted_stocks: name += "-"
                if code in rules_map: name += "+"
                return name
                
            msg = auto_trade.format_holdings_block(
                valid_holdings, 
                title="포지션 분석", 
                name_decorator=_decorate, 
                analysis_results=holding_analysis,
                show_auto_status=False
            )
            
            # 총합 계산
            calc_total_pchs = sum(p['buy_price'] * p['qty'] for p in priced)
            calc_total_eval = sum(p['current_price'] * p['qty'] for p in priced)
            calc_total_profit = calc_total_eval - calc_total_pchs
            calc_total_rate = (calc_total_profit / calc_total_pchs) * 100 if calc_total_pchs > 0 else 0.0
            
            msg += f"\n\n 총 평가금액: {int(calc_total_eval):,}원"
            msg += f"\n 총 평가손익: {int(calc_total_profit):+,}원 ({calc_total_rate:+.2f}%)"
            
            # 청산 신호 요약
            signals = []
            for p in priced:
                res = holding_analysis.get(p['code'])
                if res and res.get('action') == 'sell':
                    signals.append((p['name'], p['code'], res.get('reason', '알 수 없음')))
                    
            if signals:
                msg += f"\n\n⚠️ 청산 신호 {len(signals)}건 (시스템 트레이딩 매도 기준)"
                for name, code, reason in signals:
                    msg += f"\n · {name}({code}): {reason}"
                    
            return msg
        except Exception as e:
            return f"⚠️ 포지션 분석 조회 중 오류 발생: {str(e)}"

    # --- 내부 로직 메서드 ---
    def _get_refined_trades_cached(self, target_account=None):
        """DB에서 전체 거래 내역을 조회 및 정제(Refine)한 결과를 60초간 메모리에 캐싱"""
        now = time.time()
        is_sim = False
        cache_key = f"{is_sim}_{target_account}"
        
        with self._trade_cache_lock:
            cached = self._trade_cache.get(cache_key)
            if cached and now - cached['time'] < 60: # 60초 이내 캐시 반환 (속도 대폭 향상)
                return cached['data']
                
            raw_trades = db_manager.db.get_trades(limit=None, is_sim=is_sim, account=target_account)
            
            trades = []
            for r in reversed(raw_trades):
                type_str = r.get('type', '')
                simple_type = "buy" if "매수" in type_str or "buy" in type_str.lower() else "sell"
                parsed_r = dict(r)
                # [Fix] type을 'buy'/'sell'로 덮어쓰면 주문 출처 꼬리표((AUTO)/(수동)/(예약)/(외부))가
                #  통째로 사라진다. 집계 코드는 단순 타입을 쓰고(_refine_trade_records 등), 화면
                #  표기는 꼬리표가 필요하므로 원본을 type_full로 함께 보존한다.
                #  (종전에는 /history의 모든 거래가 꼬리표 없는 '매수'/'매도'로 남아 자동·수동·예약
                #   주문까지 전부 '(외부)'로 표시됐다)
                parsed_r['type'] = simple_type
                parsed_r['type_full'] = type_str
                trades.append(parsed_r)

            if hasattr(self.trader, '_refine_trade_records'):
                trades = self.trader._refine_trade_records(trades)
                
            if trades:
                # 통계 계산 최적화를 위해 시간순(과거->최신)으로 기본 정렬
                trades.sort(key=lambda x: x.get('time', ''))
                
            self._trade_cache[cache_key] = {'time': now, 'data': trades}
            return trades

    def _send_reply(self, text, reply_markup=None, is_urgent=False, sync=False):
        if reply_markup is None:
            reply_markup = self._get_default_keyboard()
        api.send_telegram_message(text, reply_markup=reply_markup, is_urgent=is_urgent, sync=sync)

    def _get_default_keyboard(self):
        """하단 고정 메뉴 버튼 (Reply Keyboard) 구성"""
        # [추가] 봇 명령어 수신이 비활성화(--no-bot)된 인스턴스인 경우,
        # 다른 메인 인스턴스의 키보드 상태를 덮어씌우지 않도록 키보드 마크업을 반환하지 않습니다.
        if not getattr(config, 'ENABLE_TELEGRAM', True):
            return None
            
        try:
            from modules import analysis
            #  판정 불가를 '판정 보류'(🟡)로 적지 않는다 — 버튼 매칭은 all_regime_emojis()
            #   가 ⚪ 를 이미 포함하고 있어 그대로 동작한다.
            emoji, _label = analysis.describe_regime(analysis.get_market_regime_detail("KOSPI"))
        except Exception:
            emoji = "⚪"   # analysis 를 못 불러온 경우까지 대비 (analysis.REGIME_EMOJI_UNKNOWN)
            
        toggle_btn = {"text": "🛑 거래 정지"} if self.trader.is_running else {"text": "▶️ 거래 시작"}
        return {
            "keyboard": [
                [{"text": "❓ 도움말"}, {"text": "📈 시장 지수"}, {"text": "💰 계좌 잔고"}],
                [{"text": "📝 관심 종목"}, {"text": "🎯 포지션"}, {"text": "📅 투자 일정"}],
                [{"text": "💵 일간 손익"}, {"text": "📜 주간 거래"}, {"text": "📊 월간 성과"}],
                [{"text": f"{emoji} 상태 요약"}, toggle_btn]
            ],
            "resize_keyboard": True
        }

    def _get_market_status(self, target_group_names=None):
        """시장 지수(KOSPI/KOSDAQ/원자재/환율) 현황 조회"""
        msg = "📊 [시장 지수 현황]\n"
        
        # [수정] 통합 지수 리스트 사용
        targets = market.ALL_INDICES

        # [추가] KIS 실전 전용 지수(코스피200선물·V코스피200)는 토스(3) 모드에서 제외.
        #  이름을 여기 다시 적지 않고 market 의 판정 함수를 그대로 쓴다 — 목록이 갈라지면
        #  화면과 텔레그램이 서로 다른 지수 집합을 보고, 어느 쪽이 맞는지 알 수 없게 된다.
        _blocked = market.blocked_kis_only_indices()
        if _blocked:
            targets = [(n, c) for n, c in targets if n not in _blocked]

        # [수정] 지수별 시세 산출은 market.fetch_index_quote 공용 함수 사용 —
        #  메뉴 1과 소스 선택(코스피200선물 TR/국내 KIS/국채 현물/해외 fast_info)이 항상 일치한다.
        #  구분선 위치도 market.SECTION_START_INDICES 공유 (별도 하드코딩으로 국채 2년물
        #  신설이 텔레그램에만 누락됐던 문제 재발 방지).

        # [추가] 다중 그룹 필터링 로직
        if target_group_names:
            if isinstance(target_group_names, str):
                target_group_names = [target_group_names]

            group_indices = set()
            found_group_labels = []

            for g_info in config.INDICES_GROUPS.values():
                if g_info['name'] in target_group_names:
                    group_indices.update(g_info['indices'])
                    label = g_info['name'].split(" (")[0]
                    if label not in found_group_labels:
                        found_group_labels.append(label)

            if group_indices:
                targets = [(name, code) for name, code in targets if name in group_indices]
                msg = f"📊 [{' + '.join(found_group_labels)} 현황]\n"
            else:
                return f"⚠️ 지정한 그룹을 찾을 수 없습니다."

        for name, code in targets:
            if name in market.SECTION_START_INDICES:
                msg += "\n"

            try:
                display_name, current, prev = market.fetch_index_quote(name, code)

                # [수정] 장 중인 경우 지수명 앞 구분자를 '*'로, 아니면 '•'로 표시
                is_open = market.is_market_open_for_index(name)
                prefix = "*" if is_open else "•"

                if current is None:
                    msg += f"\n{prefix} {display_name}: 데이터 조회 실패"
                    continue

                #  전일값을 모르면 등락을 **지어내지 않는다.** 종전에는 봉이 하나뿐이면
                #  prev = current 로 채워 0.00%('변동 없음')로 찍혔다 — 모르는 것을 아는
                #  것처럼 말하는 자리다([[unknown-vs-empty]]).
                if prev is None or prev <= 0:
                    if "미국채" in display_name:
                        msg += f"\n{prefix} {display_name} {current:,.3f}% (전일대비 모름)"
                    elif code == "^KRXGOLD":
                        msg += f"\n{prefix} {display_name} {current:,.0f} (전일대비 모름)"
                    else:
                        val_fmt = f"{current:,.2f}" + ("원" if code == "KRW=X" else "")
                        msg += f"\n{prefix} {display_name} {val_fmt} (전일대비 모름)"
                    continue

                diff = current - prev
                rate = (diff / prev) * 100

                if "미국채" in display_name:
                    # 지수 화면과 동일하게 소수점 3자리 (선물적용 폴백 표기 포함)
                    msg += f"\n{prefix} {display_name} {current:,.3f}% ({diff:+.3f}p)"
                elif code == "^KRXGOLD":
                    # KRX 금현물은 원/g 정수 호가 — 지수 화면과 같은 표기를 쓴다
                    msg += f"\n{prefix} {display_name} {current:,.0f} ({rate:+.2f}%)"
                else:
                    val_fmt = f"{current:,.2f}"
                    if code == "KRW=X": val_fmt += "원"
                    msg += f"\n{prefix} {display_name} {val_fmt} ({rate:+.2f}%)"

            except Exception:
                msg += f"\n• {name}: 오류"

        return msg

    def _resolve_stock(self, keyword):
        """종목명/코드를 입력받아 (코드, 이름, 해외여부)를 반환하는 헬퍼 함수"""
        # 0. 시장 지수 검색 (종목보다 우선)
        from modules import market
        domestic_map = {
            "코스피": "KOSPI", "코스피200": "KOSPI200",
            "코스닥": "KOSDAQ", "코스닥150": "KOSDAQ150"
        }
        if keyword.upper() in domestic_map.values():
            name = next((k for k, v in domestic_map.items() if v == keyword.upper()), keyword)
            return keyword.upper(), name, False
            
        for n, c in market.ALL_INDICES:
            if keyword.lower() == n.lower() or keyword.upper() == c.upper():
                if n in domestic_map:
                    return domestic_map[n], n, False
                return c, n, True

        # 1. config에 등록된 종목에서 검색
        all_stocks = config.session.stock_data.get("stocks_kr", []) + config.session.stock_data.get("etfs_kr", [])
        for item in all_stocks:
            if keyword == item['code'] or keyword == item['name']:
                return item['code'], item['name'], False
        
        all_us = config.session.stock_data.get("stocks_us", []) + config.session.stock_data.get("etfs_us", [])
        for item in all_us:
            if keyword.upper() == item['code'] or keyword.lower() == item['name'].lower():
                return item['code'], item['name'], True
        
        # 2. 등록된 종목이 아니면 코드로 보거나, 전체 종목에서 이름으로 찾는다.
        if stock_search.is_kr_code(keyword):
            code = keyword.upper()
            return code, api.get_stock_name_by_code(code, False) or code, False

        #  답장으로만 고를 수 있어, 정확히 같은 종목이 하나뿐일 때만 그 종목으로 정한다. 여럿이거나 이름의 일부면
        #  (None, None, False) 를 주고, 부른 쪽이 stock_search.candidates_text 로 후보를 답한다.
        exact = stock_search.find_exact([keyword])[keyword]
        if len(exact) == 1:
            s = exact[0]
            if not s.is_overseas:
                return s.code, s.name, False
            name = api.get_stock_name_by_code(s.code, True)
            return s.code, (name if name and name != s.code else s.name_en), True
        #  종목 파일에 없는 티커(^GSPC·갓 상장한 종목)나 미국 목록을 못 받은 때는 영문 한 단어를 티커로 본다.
        if not exact and keyword.isascii() and len(keyword.split()) == 1:
            us = stock_search.load("US")
            if us is None or not stock_search.search(keyword, (stock_search.load("KR") or []) + us):
                code = keyword.upper()
                return code, api.get_stock_name_by_code(code, True) or keyword, True

        return None, None, False

    def _take_stock(self, args, rest_min=0):
        """'<종목> <내용...>' 에서 앞의 종목을 떼어 (코드, 이름, 해외여부, 종목으로 읽은 글자, 나머지 낱말)을 준다.

        'LG 전자 악재' 처럼 띄어 쓴 이름을 'LG' 로 읽지 않도록 긴 것부터 맞춰 본다. rest_min 은 내용으로 남길 낱말 수다."""
        lengths = range(min(len(args) - rest_min, 6), 1, -1)
        heads = {n: " ".join(args[:n]) for n in lengths}
        registered = {"".join(item['name'].split()).lower() for key in ("stocks_kr", "etfs_kr", "stocks_us", "etfs_us")
                      for item in config.session.stock_data.get(key, [])}
        exact = stock_search.find_exact(heads.values()) if heads else {}
        for n, head in heads.items():
            if len(exact[head]) == 1 or "".join(head.split()).lower() in registered:
                code, name, is_overseas = self._resolve_stock(head)
                if code:
                    return code, name, is_overseas, head, args[n:]
        return (*self._resolve_stock(args[0]), args[0], args[1:])

    def _analyze_stock(self, keyword):
        """특정 종목 기술적 분석 및 진단"""
        code, name, is_overseas = self._resolve_stock(keyword)
        
        if not code:
            return stock_search.candidates_text(keyword, "/signal_<종목>")

        # [추가] 개별 룰 존재 여부 확인
        custom_rule = db_manager.db.get_stock_strategy(code)
        rule_tag = " [개별]" if custom_rule else ""
        
        # [추가] 제한 종목 로드
        restricted_stocks = auto_trade.get_restricted_stocks()
        
        name_display = name
        if code in restricted_stocks: name_display += "-"
        if custom_rule: name_display += "+"

        # [수정] 기본값 설정
        buy_score = config.ANALYSIS_THRESHOLDS["BUY_SCORE"]
        buy_rsi = config.ANALYSIS_THRESHOLDS["BUY_RSI_MAX"]
        weights = config.SCORING_WEIGHTS
        
        # [수정] 개별 룰 적용
        if custom_rule:
            buy_score = custom_rule['buy_score']
            buy_rsi = custom_rule['buy_rsi']
            if custom_rule.get('weights'):
                try:
                    w_data = custom_rule['weights']
                    if isinstance(w_data, str): weights = json.loads(w_data)
                    elif isinstance(w_data, dict): weights = w_data
                except Exception as e:
                    logger.debug(f"Weights parsing error: {e}")

        try:
            # 3. 데이터 조회 및 분석
            df = api.get_chart_data(code, is_overseas)
            if df is None or df.empty:
                return f"⚠️ {name}({code}) 차트 데이터를 불러올 수 없습니다."
            
            # [추가] 실시간 현재가 조회 및 차트 당일 고가/저가 실시간 갱신 (점수 불일치 방지)
            #  (봉 반영은 KRX 정규장에만 — 정규장 밖 현재가는 NXT 체결가라 지표를 흔든다)
            live_price = 0.0
            try:
                live_price = float(api.get_current_price(code, is_overseas=is_overseas) or 0)
                indicators.apply_realtime_price(df, api.chart_overlay_price(live_price, is_overseas))
            except Exception: pass

            ind = indicators.calculate_indicators(df)
            current_price = float(df.iloc[-1]['close'])   # [판단 기준] 지표·상태·점수
            # [표시 전용] NXT 거래시간에는 살아있는 실시간가를 현재가로 보여준다.
            display_price = current_price
            if live_price > 0 and not api.chart_overlay_enabled(is_overseas) \
                    and not api.display_price_krx_fixed(is_overseas):
                display_price = live_price

            # 52주 최고/최저 및 위치 계산 (최근 250일 데이터 기준)
            high_52 = df['high'].max()
            low_52 = df['low'].min()
            pos_52 = 0.0
            if high_52 > low_52:
                pos_52 = (current_price - low_52) / (high_52 - low_52) * 100
            
            # 전일 RSI (상태 분류용) — calculate_indicators가 계산한 값 재사용 (중복 계산 제거·SSOT)
            prev_rsi = ind.get('prev_rsi') if len(df) >= 16 else None
                
            # 52주 위치 계산 (슈퍼 모멘텀 판정용)
            w52_pos = 0.0
            if len(df) > 0:
                w52_pos = indicators.w52_position(df, current_price)

            # [수정] 적응형 임계값 적용
            score_adj = 0.0
            regime_msg = ""
            if config.MARKET_REGIME_PARAMS.get("USE_ADAPTIVE_THRESHOLD", False) and not is_overseas:
                #  판정 정본은 analysis.get_market_type (마스터 → KRX 상장목록).
                #  모르면 국면 보정을 얹지 않는다 — 틀린 지수로 임계값을 흔드느니 안 흔든다.
                market_type = analysis.get_market_type(code)
                regime, score_adj = analysis.get_market_regime(market_type) if market_type else ("", 0.0)
                if score_adj != 0:
                    if not custom_rule: # [수정] 개별 룰이 없을 때만 보정 적용
                        buy_score += score_adj
                        regime_msg = f" [시장국면 보정 {score_adj:+.1f}점]"
                        
            sm_flag, _ = analysis.check_smart_money_turnaround(code, is_overseas)

            thresholds = {
                "BUY_SCORE": buy_score,
                "BUY_RSI_MAX": buy_rsi,
                "WEIGHTS": weights
            }

            state, _, reason = analysis.classify_stock_state(
                df=df, ind=ind, prev_rsi=prev_rsi, thresholds=thresholds, w52_pos=w52_pos, smart_money=sm_flag
            )
            score, _ = analysis.calculate_score(
                df=df, ind=ind, weights=weights, smart_money=sm_flag
            )
            score = round(score, 1)
            
            # 4. 메시지 구성
            rsi_str = f"{ind['rsi']:.1f}" if ind['rsi'] is not None else "-"
            adx_str = f"{ind['adx']:.1f}" if ind['adx'] is not None else "-"
            cci_str = f"{ind['cci']:.1f}" if ind['cci'] is not None else "-"
            
            # [통화 축] 해외 여부가 아니라 '달러로 값이 매겨지는가'로 가른다.
            #  KRX 금현물(^KRXGOLD)·국내 지수는 6자리 코드가 아니어서 해외로 잡히지만 원화다.
            _usd = utils.is_usd_quoted(code)
            price_fmt = f"${display_price:,.2f}" if _usd else f"{int(display_price):,}원"
            h52_fmt = f"${high_52:,.2f}" if _usd else f"{int(high_52):,}원"
            l52_fmt = f"${low_52:,.2f}" if _usd else f"{int(low_52):,}원"
            
            # SAR 상태
            sar_state = "-"
            if ind['psar'] is not None:
                sar_state = "상승" if ind['psar'] < current_price else "하락"

            # OBV 상태
            obv_trend = ind.get('obv_trend')
            vol_sum = df['volume'].tail(5).sum() if df is not None and 'volume' in df.columns else 0
            if vol_sum == 0 or obv_trend is None:
                obv_state = "-"
            else:
                obv_state = "상승" if obv_trend else "하락"

            # MACD 상태
            macd_val = ind.get('macd')
            sig_val = ind.get('macd_signal')
            macd_state = "-"
            if macd_val is not None and sig_val is not None:
                macd_state = "골든" if macd_val > sig_val else "데드"

            # DMI 상태
            plus_di = ind.get('plus_di')
            minus_di = ind.get('minus_di')
            dmi_str = "-"
            if plus_di is not None and minus_di is not None:
                if plus_di > minus_di:
                    dmi_str = f"+DI 우위 ({plus_di:.1f} / {minus_di:.1f})"
                elif minus_di > plus_di:
                    dmi_str = f"-DI 우위 ({plus_di:.1f} / {minus_di:.1f})"
                else:
                    dmi_str = f"중립 ({plus_di:.1f} / {minus_di:.1f})"

            # 이평선 상태
            ema_state = "혼조/역배열"
            if ind.get('ema_20') is not None and ind.get('ema_60') is not None and ind.get('ema_120') is not None:
                if ind['ema_20'] > ind['ema_60'] > ind['ema_120']: ema_state = "정배열"
                elif ind['ema_20'] < ind['ema_60'] < ind['ema_120']: ema_state = "역배열"
            
            def _fmt_ema(v): return f"${v:,.2f}" if _usd else f"{int(v):,}"
            e5 = _fmt_ema(ind.get('ema_5')) if ind.get('ema_5') is not None else "-"
            e20 = _fmt_ema(ind.get('ema_20')) if ind.get('ema_20') is not None else "-"
            e60 = _fmt_ema(ind.get('ema_60')) if ind.get('ema_60') is not None else "-"
            e120 = _fmt_ema(ind.get('ema_120')) if ind.get('ema_120') is not None else "-"

            # [수정] 매수/보유 판단 로직 (보정된 기준 사용)
            buy_score_limit = buy_score
            buy_rsi_limit = buy_rsi
            
            # [추가] 실시간 체결강도 및 매도잔량비 조회 (자동매매와 조건 일치)
            vol_strength = None
            ask_bid_ratio = None
            if not is_overseas:
                try:
                    vol_strength = api.get_realtime_vol_strength(code)
                    ask_bid_ratio = api.get_ask_bid_ratio(code, False)
                except Exception: pass
            
            is_buy_score = score >= buy_score_limit
            is_buy_rsi = (ind['rsi'] is not None) and (ind['rsi'] < buy_rsi_limit)
            is_safe_state = state not in ["매도", "주의", "-"]
            
            # [SSOT 2026-10-24] 수급 게이트는 실매매 analyze_buy 와 같은 함수(engine.flow_gate)·같은 문턱 조립
            #  (engine.build_buy_thresholds)으로 판정한다. 종전 사본(주석은 '자동매매와 동일')은 체결강도를 못
            #  구하면 통과로 보았고(실매매는 07-27 부터 보류), 토스에서 체결강도가 없으면 매도잔량비 검사까지
            #  건너뛰었다(실매매 토스는 그것만으로 판정). '-'(판정 불가) 상태도 안전으로 보았다.
            from modules.auto_trade import engine as _eng
            is_vol_ok, _flow_reason, min_vol, min_ask_bid_ratio = _eng.flow_gate(
                state, vol_strength, ask_bid_ratio, _eng.build_buy_thresholds(rule=custom_rule), is_overseas)
            vol_reason = ""
            if not is_vol_ok:
                if _flow_reason.startswith("체결:"):
                    vol_reason = f"체결미달({vol_strength:.1f}%<{min_vol}%)"
                elif _flow_reason.startswith("매도비:"):
                    vol_reason = f"매도잔량부족(비율 {ask_bid_ratio:.2f}<{min_ask_bid_ratio})"
                else:
                    vol_reason = "체결강도 미확인(시스템은 보류)"

            # [2026-10-24] 시장 필터 — 이 시장의 신규 매수가 막혀 있으면 시스템은 사지 않는다(매매 루프와 같은 판정).
            market_reason = ""
            if not is_overseas and getattr(config, 'USE_MARKET_FILTER', True):
                try:
                    _m_type = auto_trade.resolve_market_type(code)
                    _mstat = _eng.market_filter_status(_m_type) if _m_type in ("KOSPI", "KOSDAQ") else None
                    if _mstat is None or _mstat.get('unknown'):
                        market_reason = "시장필터 판단불가(보류)"
                    elif not _mstat.get('is_healthy'):
                        market_reason = f"시장필터:{_m_type} {getattr(config, 'MARKET_FILTER_MA', 80)}일선 아래"
                except Exception as e:      # noqa: BLE001 - 분석 응답은 끝까지 보낸다
                    logger.debug(f"[분석] 시장 필터 판정 실패: {e}")
                    market_reason = "시장필터 판단불가(보류)"
            
            if is_buy_score and is_buy_rsi and is_safe_state and is_vol_ok and not market_reason:
                buy_result = f"🔴 매수 가능 (조건 충족{regime_msg})"
            else:
                reasons = []
                if not is_safe_state: reasons.append(f"상태:{state}")
                if not is_buy_score: reasons.append(f"점수미달({score}<{buy_score_limit}{regime_msg})")
                if not is_buy_rsi:
                    rsi_val = f"{ind['rsi']:.1f}" if ind['rsi'] is not None else "N/A"
                    reasons.append(f"RSI과열({rsi_val}>={buy_rsi_limit})")
                if not is_vol_ok:
                    reasons.append(vol_reason)
                if market_reason:
                    reasons.append(market_reason)
                buy_result = f"🔵 매수 불가 ({', '.join(reasons)})"

            # [추가] TradingView 종합 기술적 평가 (Technical Rating) 조회
            tv_rating_str = "조회 불가"
            try:
                import pandas as pd # [추가] pd 참조 누락 수정
                from tradingview_screener import Query, Column
                market_str = 'america' if is_overseas else 'korea'
                _, tv_df = tv_scanner.fetch(lambda: Query().set_markets(market_str).select('Recommend.All').where(Column('name') == code).limit(1).get_scanner_data())
                if tv_df is not None and not tv_df.empty:
                    rating_val = tv_df.iloc[0].get('Recommend.All')
                    if pd.notna(rating_val):
                        if rating_val >= 0.5: tv_rating_str = f"🔴 Strong Buy ({rating_val:+.2f})"
                        elif rating_val >= 0.1: tv_rating_str = f"🔴 Buy ({rating_val:+.2f})"
                        elif rating_val > -0.1: tv_rating_str = f"⚪️ Neutral ({rating_val:+.2f})"
                        elif rating_val > -0.5: tv_rating_str = f"🔵 Sell ({rating_val:+.2f})"
                        else: tv_rating_str = f"🔵 Strong Sell ({rating_val:+.2f})"
            except Exception as e:
                logger.debug(f"TV rating fetch error: {e}")

            sell_score_limit = config.SELL_STRATEGY["SELL_SCORE"]
            # [추세추종] 점수 하락 매도는 추세 구조 훼손(현재가<60일선) 동반 시에만 발동 (실매매 analyze_sell과 동일 기준)
            ema60_now = ind.get('ema_60')
            structure_broken = ema60_now is None or current_price < ema60_now
            is_sell_signal = (state == "매도") or (score < sell_score_limit and structure_broken)

            if is_sell_signal:
                reasons = []
                if state == "매도": reasons.append(f"상태:{state}")
                if score < sell_score_limit and structure_broken: reasons.append(f"점수하락({score}<{sell_score_limit})+60일선 이탈")
                sell_result = f"🔵 매도 ({', '.join(reasons)})"
            elif score < sell_score_limit:
                sell_result = "🟢 보유 (점수 미달이나 60일선 위 추세 구조 유지)"
            else:
                sell_result = "🟢 보유 (추세유지)"

            state_emoji_map = {"매수": "🔴", "강매수": "🟣", "역매수": "🟤", "상승": "🟠", "대기": "🟠", "관심": "🟢", "관망": "⚪", "주의": "🟡", "매도": "🔵"}
            state_emoji = state_emoji_map.get(state, "")

            msg = f"🔍 [종목 진단{rule_tag}] {name_display}({code})\n"
            msg += f"현재가: {price_fmt}\n"
            msg += f"52주: {l52_fmt} ~ {h52_fmt} ({pos_52:.1f}%)\n"
            msg += f"종합 점수: {score}점 / 10점\n"
            msg += f"상태 분류: {state_emoji} {state} ({reason})\n"
            msg += f"매수 판단: {buy_result}\n"
            msg += f"보유 판단: {sell_result}\n"
            msg += f"TradingView 의견: {tv_rating_str}\n"
            msg += f"\n[주요 지표]\n"
            msg += f"• EMA: {ema_state}\n"
            msg += f"   5: {e5}\n"
            msg += f"   20: {e20}\n"
            msg += f"   60: {e60}\n"
            msg += f"   120: {e120}\n"
            msg += f"• SAR: {sar_state}\n"
            msg += f"• MACD: {macd_state}\n"
            msg += f"• OBV: {obv_state}\n"
            msg += f"• RSI: {rsi_str}\n"
            msg += f"• CCI: {cci_str}\n"
            msg += f"• ADX: {adx_str}\n"
            msg += f"• DMI: {dmi_str}"
            if vol_strength is not None:
                msg += f"\n• 체결강도: {vol_strength:.1f}%"
            if ask_bid_ratio is not None and ask_bid_ratio != 99.9:
                msg += f"\n• 매도/매수잔량비: {ask_bid_ratio:.2f}배"
            
            return msg
        except Exception as e:
            return f"⚠️ 분석 중 오류 발생: {str(e)}"
            
    def _send_chart(self, keyword, period_type='hourly', period_label='시봉'):
        """차트 이미지를 생성하여 텔레그램으로 전송"""
        code, name, is_overseas = self._resolve_stock(keyword)
        
        if not code:
            flag = {'hourly': 'h_', 'intraday': 'm_'}.get(period_type, '')
            self._send_reply(stock_search.candidates_text(keyword, f"/chart_{flag}<종목>"))
            return
            
        # [추가] 제한 종목 및 개별 룰 로드
        restricted_stocks = auto_trade.get_restricted_stocks()
        custom_rule = db_manager.db.get_stock_strategy(code)
        
        name_display = name
        if code in restricted_stocks: name_display += "-"
        if custom_rule: name_display += "+"

        try:
            self._send_reply(f"⏳ {name_display}({code}) {period_label} 차트 생성 중...")
            
            # 차트 생성 (config.CHART_DIR에 저장됨)
            chart.generate_visual_chart(code, name, is_overseas, open_file=False, dpi=100, quiet=True, period_type=period_type)
            
            # 파일 경로 추론
            safe_code = re.sub(r'[=\-\.\^]', '', code)
            filename = f"analysis_{safe_code}_{period_type}.png"
            file_path = os.path.join(config.CHART_DIR, filename)
            
            caption = f"📊 {name_display}({code}) 분석 차트 ({period_label})"
            
            # api.send_telegram_photo 사용
            if api.send_telegram_photo(file_path, caption):
                logger.info(f"[Telegram] 차트 전송 성공: {filename}")
            else:
                logger.error(f"[Telegram] 차트 전송 실패: {filename}")
                self._send_reply("⚠️ 차트 전송에 실패했습니다. (로그 확인)")
                
        except Exception as e:
            self._send_reply(f"⚠️ 차트 전송 중 오류 발생: {str(e)}")
            logger.error(f"[Telegram] 차트 전송 중 예외 발생: {e}")

    def _send_batch_charts(self, period_type, period_label, slot):
        """/chart [d/h/m] batch [그룹] — 메뉴 3-7 일괄 차트 그룹(slot, A~Z)을 그려 웹차트만 갱신하고, 결과를 글로 알린다.

        [2026-12-06] 사진은 보내지 않는다 — 그룹 전체를 텔레그램에 쌓지 않고 웹차트에서 본다. 차트 파일과
        갤러리 index.html 은 그리는 함수(chart.generate_visual_chart)가 갱신한다.
        그리기·건너뜀 규칙과 화질(CHART_DPI)은 메뉴 3-7 과 같다 — 웹차트에서 크게 보는 그림이라 사진을 보내는
        단건 /chart(dpi=100)처럼 낮추지 않는다. 문구는 슬롯 글자 뒤에 조사를 붙이지 않는다.
        """
        from modules import chart_batch
        groups = chart_batch.load_groups()
        if groups is None:
            self._send_reply("⚠️ 일괄 차트 그룹 파일을 읽지 못했습니다. (로그 확인)")
            return
        if slot not in groups:
            self._send_reply(f"⚠️ 일괄 차트 그룹 {slot} — 저장된 종목이 없습니다.\n"
                             f"메뉴 [3]-7 에서 종목을 담아 슬롯 {slot} 에 저장하세요.")
            return
        targets, blocked = chart_batch.group_targets(groups, slot)
        over = len(targets) - config.BATCH_CHART_MAX
        targets = targets[:config.BATCH_CHART_MAX]
        notes = []
        if blocked:
            notes.append(f"이 모드에서 그릴 수 없는 지수 제외: {', '.join(blocked)}")
        if over > 0:
            notes.append(f"최대 {config.BATCH_CHART_MAX}개라 뒤의 {over}개 제외 (BATCH_CHART_MAX)")
        if not targets:
            self._send_reply("\n".join([f"⚠️ 일괄 차트 그룹 {slot} — 그릴 수 있는 종목이 없습니다."] + notes))
            return

        n = len(targets)
        self._send_reply("\n".join([f"⏳ 일괄 차트 그룹 {slot} · {n}개 {period_label} 차트 생성 중..."] + notes))
        logger.info(f"[Telegram] 일괄 차트 그룹 {slot} 시작: {n}개 · {period_type}")
        #  [2026-12-13] 메뉴 3-7-9 와 같은 순서 — 뒤에서부터 그려 그룹 맨 앞 종목이 맨 마지막에 그려진다.
        rows = chart_batch.generate_batch_charts(targets, period_type, from_back=True)
        made = sum(1 for r in rows if r["status"] == chart_batch.STATUS_OK)
        problems = [f"• {r['name']}({r['code']}): {r['reason'] or '실패'}"
                    for r in rows if r["status"] != chart_batch.STATUS_OK]

        logger.info(f"[Telegram] 일괄 차트 그룹 {slot} 끝: {made}/{n}개 생성")
        lines = [f"✅ 일괄 차트 그룹 {slot} 완료 — {made}/{n}개 생성 ({period_label})"]
        if made:
            #  메뉴 3-7 결과표와 같은 판정 — 서버가 꺼져 있으면 '갱신'이라고 말하지 않는다.
            #  [2026-12-06] 아이폰 화면에서 접히지 않게 각 줄을 위 완료 줄(가장 짧은 '1/1개')보다 좁게 둔다.
            from modules import web_dashboard
            if getattr(config, "WEBCHART_ACTIVE", False) and web_dashboard.is_web_server_running():
                lines.append("🌐 웹차트 갱신 — 웹차트에서 확인하세요")
            else:
                lines += ["⚠️ 웹차트 서버 꺼짐 — 차트 파일만 저장", "(--webchart 로 실행하세요)"]
        self._send_reply("\n".join(lines + problems))

    def _get_monitoring_list(self):
        """현재 감시 중인 종목 리스트 반환"""
        msg = "📋 [현재 감시 종목 리스트]\n"
        
        # [추가] 제한 종목 및 개별 룰 로드
        restricted_stocks = auto_trade.get_restricted_stocks()
        custom_rules = db_manager.db.get_all_stock_strategies()
        rules_map = {r['code']: r for r in custom_rules}
        
        groups = {
            "stocks_kr": "🇰🇷 국내주식",
            "etfs_kr": "🇰🇷 국내ETF"
        }
        
        trader = auto_trade.AutoTrader()
        is_running = trader.is_running
        # [변경] 시스템 트레이딩 캐시 대신 공용 상태 저장소를 읽는다. 시스템이 멈춰 있어도
        #  운영자가 메뉴 2에서 조회한 상태가 있으면 보여준다 — 값의 의미는 같고(둘 다
        #  classify_stock_state 결과), 필요한 구분은 '언제 것인가'라 조회 시각을 함께 붙인다.
        #  세션이 넘어간 스냅샷은 context가 만료 처리하므로 여기서 신선도를 따로 볼 필요가 없다.
        state_emoji_map = {"매수": "🔴", "강매수": "🟣", "역매수": "🟤", "상승": "🟠", "대기": "🟠",
                           "관심": "🟢", "관망": "⚪", "주의": "🟡", "매도": "🔵"}
        has_any_state = False

        has_stock = False
        for key, label in groups.items():
            stocks = config.session.stock_data.get(key, [])
            if stocks:
                has_stock = True
                msg += f"\n{label}:"
                for s in stocks:
                    code = s['code']
                    name = s['name']
                    
                    # [추가] 상태 표시 (제한: -, 개별룰: +)
                    if code in restricted_stocks:
                        name += "-"
                    
                    rule = rules_map.get(code)
                    if rule:
                        name += "+"
                        
                    state_display = ""
                    snap = context.get_stock_state(code)
                    if snap:
                        state_str, at = snap
                        has_any_state = True
                        emoji = state_emoji_map.get(state_str, "❓")
                        state_display = f" {emoji} {state_str} {at}"

                    msg += (f"\n - {name} ({code}){state_display}"
                            f"\n   /signal_{code}  /chart_{code}  /analyze_{code}  /news_{code}")
                msg += "\n"

        if not has_stock:
            msg += "\n등록된 관심 종목이 없습니다."
        elif not has_any_state:
            msg += "\nℹ️ 조회된 상태가 없습니다. (시스템 트레이딩 실행 또는 메뉴 2 종목 분석 후 표시됩니다 / 개별 확인: /signal_종목코드)"
        elif not is_running:
            msg += "\nℹ️ 시스템 트레이딩 중지 중 — 위 상태는 표기된 시각 기준입니다. (최신 확인: /signal_종목코드)"

        return msg

    def _get_strategy_config(self):
        """현재 매매 전략 설정값 반환"""
        # 시스템 상태 및 계좌 정보
        status_icon = "🟢" if self.trader.is_running else "🔴"
        status_text = "실행 중" if self.trader.is_running else "중지됨"
        
        target_cano = config.session.auto_cano
        # [수정] 토스/모의는 단일계좌(시스템 트레이딩 계좌 = 기본 계좌). is_toss를 먼저 분기.
        if config.session.is_toss:
            acc_label = "토스"
        if config.session.auto_cano:
            acc_label = "자동"
        else:
            acc_label = "실전"

        msg = f"{status_icon} [시스템 상태: {status_text}]\n"
        msg += f"• 운용 계좌: {target_cano} ({acc_label})\n\n"
        msg += "⚙️ [매매 전략 설정]\n"
        
        # 매수 관련
        buy_score = config.ANALYSIS_THRESHOLDS["BUY_SCORE"]
        rise_score = config.ANALYSIS_THRESHOLDS["RISE_SCORE"]
        buy_rsi = config.ANALYSIS_THRESHOLDS["BUY_RSI_MAX"]
        buy_vol = config.ANALYSIS_THRESHOLDS.get("BUY_VOL_STRENGTH", 100.0)
        buy_ask_bid = config.ANALYSIS_THRESHOLDS.get("BUY_ASK_BID_RATIO", 1.0)
        auto_adj = "ON" if config.ANALYSIS_THRESHOLDS.get("AUTO_ADJUST_ASK_BID_RATIO", True) else "OFF"
        msg += f"\n[매수 조건]\n"
        msg += f"• 종합 점수: {buy_score}점 이상 (상승: {rise_score}점)\n"
        msg += f"• RSI 상한: {buy_rsi} 미만\n"
        msg += f"• 체결강도: {buy_vol}% 이상\n"
        msg += f"• 비대칭성 자동 연동: {auto_adj}\n"
        msg += f"• 매도잔량 비대칭성: {buy_ask_bid}배 이상 (100% 기준)\n"
        
        # [추세추종] 역매수는 OFF 고정 기조 — 켜져 있을 때만(비정상 상태 인지용) 상세를 표기
        use_mr = config.ANALYSIS_THRESHOLDS.get('USE_MEAN_REVERSION', False)
        if use_mr:
            msg += f"\n[역추세 매수 (낙폭과대 반등)]\n"
            msg += f"• 사용 여부: ON ⚠️ (추세추종 기조는 OFF 권장)\n"
            msg += f"• 발동 조건: RSI < {config.ANALYSIS_THRESHOLDS.get('MR_RSI_MAX', 40.0)} & 20일선 이격도 < {config.ANALYSIS_THRESHOLDS.get('MR_DISPARITY_MAX', 90.0)}%\n"
            msg += f"• 최소 체결강도: {config.ANALYSIS_THRESHOLDS.get('MR_VOL_STRENGTH', 120.0)}% 이상\n"

        # 매도 관련
        sl = config.SELL_STRATEGY["STOP_LOSS_RATE"]
        tp = config.SELL_STRATEGY["TAKE_PROFIT_RATE"]
        tp_rsi = config.SELL_STRATEGY["TAKE_PROFIT_RSI"]
        sell_score = config.SELL_STRATEGY["SELL_SCORE"]
        from modules.auto_trade.engine import ts_activation_label
        ts_act = ts_activation_label()
        ts_call = config.SELL_STRATEGY.get("TRAILING_STOP_CALLBACK_RATE", 5.0)
        use_atr = config.SELL_STRATEGY.get("USE_ATR_STOP", True)
        atr_mult = config.SELL_STRATEGY.get("ATR_STOP_MULTIPLIER", 2.0)
        
        use_time_stop = config.SELL_STRATEGY.get("TIME_STOP_USE", True)
        time_stop_days = config.SELL_STRATEGY["TIME_STOP_DAYS"]
        time_stop_min = config.SELL_STRATEGY.get("TIME_STOP_MIN_PROFIT_RATE", 0.0)

        msg += f"\n[매도 조건]\n"
        # [추세추종] 고정 익절/반익절은 미사용 기조 — 켜져 있을 때만(비정상 상태 인지용) 표기
        if tp > 0:
            msg += f"• 익절: +{tp}% ⚠️ (추세추종 기조는 미사용 권장)\n"
            half_tp_str = "ON (익절의 절반)" if config.SELL_STRATEGY.get("HALF_TAKE_PROFIT_USE", False) else "OFF"
            msg += f"• 반익절: {half_tp_str}\n"
        else:
            msg += f"• 익절: 미사용 (트레일링 스탑 주도)\n"

        fixed_sl_status = "OFF" if use_atr else "ON"
        msg += f"• 고정 손절: {fixed_sl_status} ({sl}%)\n"

        atr_str = f"ON (x{atr_mult})" if use_atr else "OFF"
        msg += f"• ATR 손절: {atr_str}\n"
        
        time_stop_str = f"ON ({time_stop_days}일 경과 & 수익 < {time_stop_min}%)" if use_time_stop else "OFF"
        msg += f"• 시간 청산: {time_stop_str}\n"

        msg += f"• 트레일링 스탑: {ts_act} 도달 후 -{ts_call}% 하락 시 (샹들리에 ATR 동적 확대)\n"
        if tp_rsi > 0:
            msg += f"• 과열 매도: RSI {tp_rsi} 초과 ⚠️ (추세추종 기조는 미사용 권장)\n"
        msg += f"• 추세 이탈: 점수 {sell_score}점 미만 + 60일선 이탈\n"
        
        # [추가] 스코어링 가중치
        weights = config.SCORING_WEIGHTS
        msg += f"\n[스코어링 가중치]\n"
        msg += f"• 추세: {weights.get('TREND', 4.0)}\n"
        msg += f"• 모멘텀: {weights.get('MOMENTUM', 2.5)}\n"
        msg += f"• 강도: {weights.get('STRENGTH', 1.5)}\n"
        msg += f"• 시너지: {weights.get('SYNERGY', 2.0)}\n"

        # [추가] 적응형 임계값
        regime = config.MARKET_REGIME_PARAMS
        use_adaptive = "ON" if regime.get('USE_ADAPTIVE_THRESHOLD') else "OFF"
        msg += f"\n[적응형 임계값 ({use_adaptive})]\n"
        if regime.get('USE_ADAPTIVE_THRESHOLD'):
            msg += f"• 강세장 보정: {regime.get('BULL_SCORE_ADJ', -0.5):+.1f}점\n"
            msg += f"• 상승 미확정 보정: {regime.get('PENDING_UP_SCORE_ADJ', 0.0):+.1f}점\n"
            msg += f"• 하락 미확정 보정: {regime.get('PENDING_DOWN_SCORE_ADJ', 0.5):+.1f}점\n"
            msg += f"• 약세장 보정: {regime.get('BEAR_SCORE_ADJ', 0.5):+.1f}점\n"
            msg += (f"• 기준: EMA {regime.get('REGIME_EMA_FAST', 9)}/{regime.get('REGIME_EMA_SLOW', 41)} 교차 "
                    f"+ {regime.get('REGIME_CONFIRM_PCT', 5.0):g}% 추종 확인\n")

            # [추가] 현재 시장 국면 정보
            try:
                msg += f"\n[현재 시장 국면]\n"
                for m_type in ("KOSPI", "KOSDAQ"):
                    info = analysis.get_market_regime_detail(m_type)
                    _emoji, label = analysis.describe_regime(info)
                    if info.get('unknown'):
                        msg += f"• {m_type}: {_emoji} {label} (지수 데이터 확인 불가)\n"
                        continue
                    ws = info.get('whipsaw_ratio')
                    ws_str = f", 휩소율 {ws*100:.0f}%" if ws is not None else ""
                    msg += (f"• {m_type}: {label} (보정 {info['score_adj']:+.1f}점, "
                            f"교차 후 {info['moved_pct']:+.1f}%{ws_str})\n")
            except Exception as e:
                logger.debug(f"Market regime fetch error: {e}")

        # [추가] 기술적 지표 설정
        ind = config.INDICATOR_PARAMS
        msg += f"\n[기술적 지표]\n"
        msg += f"• RSI: {ind.get('RSI_PERIOD')} (Signal {ind.get('RSI_SIGNAL')})\n"
        msg += f"• MACD: {ind.get('MACD_FAST')}/{ind.get('MACD_SLOW')}/{ind.get('MACD_SIGNAL')}\n"
        msg += f"• CCI: {ind.get('CCI_WINDOW')} ({ind.get('CCI_UPPER')}/{ind.get('CCI_LOWER')})\n"
        msg += f"• ADX: {ind.get('ADX_PERIOD')}\n"
        msg += f"• SAR: {ind.get('SAR_AF_START')}/{ind.get('SAR_AF_STEP')}/{ind.get('SAR_AF_MAX')}\n"
        msg += f"• OBV: EMA {ind.get('OBV_MA_PERIOD')}\n"

        # 기타
        invest_ratio_str = config.format_invest_ratio()
        max_holdings = config.settings.SYSTEM_MAX_HOLDINGS
        include_etf = getattr(config, 'SYSTEM_INCLUDE_ETF', False)
        etf_str = "포함" if include_etf else "제외"
        use_filter = getattr(config, 'USE_MARKET_FILTER', True)
        filter_ma = getattr(config, 'MARKET_FILTER_MA', 80)
        filter_band = getattr(config, 'MARKET_FILTER_BAND', 1.0)
        filter_str = (f"ON (SMA {filter_ma}일선" + (f" ±{filter_band:g}%)" if filter_band else ")")) if use_filter else "OFF"
        slippage = getattr(config, 'SLIPPAGE_RATE', 0.002)

        use_vol = getattr(config, 'USE_VOLATILITY_TARGETING', True)
        vol_target = getattr(config, 'TARGET_VOLATILITY', 0.250)
        vol_str = f"ON (목표 {vol_target*100:.0f}%)" if use_vol else "OFF"

        msg += f"\n[기타]\n"
        msg += f"• 종목당 투자비중: {invest_ratio_str} (최대 {max_holdings}종목, ETF {etf_str})\n"
        msg += f"• 슬리피지 비율: {slippage:.4f} ({slippage*100:.2f}%)\n"
        msg += f"• 시장 필터링: {filter_str}\n"
        msg += f"• 변동성 타겟팅: {vol_str}\n"
        
        # [추가] 개별 종목 룰 정보
        custom_rules = db_manager.db.get_all_stock_strategies()
        if custom_rules:
            msg += f"\n🔧 [개별 종목 룰 ({len(custom_rules)}개)]\n"
            for r in custom_rules:
                msg += f"• {r['name']}({r['code']})\n"
        
        # [추가] 기본 설정과 비교하여 변경된 커스텀 설정 항목 출력
        try:
            from config import GlobalSettings
            default_settings = getattr(GlobalSettings(), 'model_dump', GlobalSettings().dict)()
            current_settings = getattr(config.settings, 'model_dump', config.settings.dict)()
            
            changed_items = []
            for k, v in current_settings.items():
                if k in ["ACTIVE_PRESET"]: continue
                default_v = default_settings.get(k)
                if isinstance(v, dict) and isinstance(default_v, dict):
                    for sub_k, sub_v in v.items():
                        sub_default = default_v.get(sub_k)
                        if sub_v != sub_default:
                            desc = getattr(config, 'CONFIG_DESCRIPTIONS', {}).get(sub_k, "")
                            desc_str = f"\n  └ {desc}" if desc else ""
                            changed_items.append(f"• {sub_k}: {sub_default} ➔ {sub_v}{desc_str}")
                else:
                    if v != default_v:
                        desc = getattr(config, 'CONFIG_DESCRIPTIONS', {}).get(k, "")
                        desc_str = f"\n  └ {desc}" if desc else ""
                        changed_items.append(f"• {k}: {default_v} ➔ {v}{desc_str}")
                        
            if changed_items:
                msg += f"\n[커스텀 변경된 설정 내역]\n"
                msg += "\n".join(changed_items)
        except Exception as e:
            logger.debug(f"Changed settings extraction error: {e}")

        return msg

    def _get_trade_history(self, days=None):
        """거래 내역 조회 (기간별)"""
        now = datetime.now()
        end_date = now.strftime("%Y-%m-%d")
        start_date = None
        period_str = "전체"
        
        if days is not None:
            start_date = (now - timedelta(days=days)).strftime("%Y-%m-%d")
            if days == 0: period_str = "일간"
            elif days == 7: period_str = "주간"
            elif days == 30: period_str = "월간"
            else: period_str = f"최근 {days}일"

        all_trades = self._get_refined_trades_cached(target_account=None)
        
        trades = []
        for t in all_trades:
            t_date = t.get('time', '')[:10]
            if not start_date or t_date >= start_date:
                trades.append(t)
                
        # 최신 거래 내역이 상단에 오도록 정렬 (과거순 -> 최신순 정렬 역순)
        trades.sort(key=lambda x: x.get('time', ''), reverse=True)
        
        # 기간 표시 문자열 생성
        if start_date:
            period_msg = f"{start_date} ~ {end_date}"
        else:
            # 전체 조회인 경우 실제 데이터의 기간 표시
            if trades:
                min_date = trades[-1]['time'][:10]
                max_date = trades[0]['time'][:10]
                period_msg = f"{min_date} ~ {max_date} (전체)"
            else:
                period_msg = "전체"

        msg = f"📜 [거래 내역 ({period_str}) - {len(trades)}건]\n기간: {period_msg}"

        if not trades:
            return msg + "\n\n거래 내역이 없습니다."

        # [추가] 정제(중복 제거) 안내: 같은 주문의 접수→체결은 1건으로 병합되므로
        #  원본(메뉴) 거래 히스토리와 건수가 다를 수 있음을 알린다.
        msg += "\n💡 동일 주문의 접수→체결은 1건으로 합산 표시됩니다."

        # [추가] 제한 종목 및 개별 룰 로드
        restricted_stocks = auto_trade.get_restricted_stocks()
        custom_rules = db_manager.db.get_all_stock_strategies()
        rules_map = {r['code']: True for r in custom_rules}
        
        for t in trades:
            # [Fix] 집계용으로 단순화된 type이 아니라 꼬리표가 살아 있는 원본을 쓴다.
            raw_type = str(t.get('type_full') or t.get('type') or '')
            clean_type = raw_type.replace("buy", "매수").replace("BUY", "매수").replace("sell", "매도").replace("SELL", "매도").replace("AUTO", "자동")
            
            base_type = "기타"
            is_buy = "매수" in clean_type
            is_sell = "매도" in clean_type
            is_mod = "정정" in clean_type
            is_cancel = "취소" in clean_type
            
            if is_mod:
                if is_buy: base_type = "매수정정"
                elif is_sell: base_type = "매도정정"
                else: base_type = "정정"
            elif is_cancel:
                if is_buy: base_type = "매수취소"
                elif is_sell: base_type = "매도취소"
                else: base_type = "취소"
            elif is_buy: base_type = "매수"
            elif is_sell: base_type = "매도"
            
            # [Fix] 예약 주문에 꼬리표가 없어 (외부)로 표시됐고, 꼬리표를 판정할 수 없는
            #  레코드까지 (외부)로 단정했다. 출처를 알 수 없으면 꼬리표를 붙이지 않는다.
            if "자동" in clean_type: tag_disp = "(자동)"
            elif "수동" in clean_type: tag_disp = "(수동)"
            elif "예약" in clean_type: tag_disp = "(예약)"
            elif "외부" in clean_type: tag_disp = "(외부)"
            else: tag_disp = ""
            type_str = f"{base_type}{tag_disp}"
            name = t['name']
            code = t['code']
            qty = t['qty']
            price = float(t['price'])
            price_str = f"{price:,.2f}" if price < 1000 and "." in str(price) else f"{int(price):,}"
            
            total_val = price * float(qty)
            total_str = f"{total_val:,.2f}" if price < 1000 and "." in str(price) else f"{int(total_val):,}"
            
            # 손익
            profit_msg = ""
            if "매도" in type_str:
                amt = t.get('profit_amt', 0)
                rate = t.get('profit_rate', 0.0)
                if amt is not None:
                    profit_msg = f"\n   └ {amt:+,}원 ({rate:+.2f}%)"
            
            name_display = name
            if code in restricted_stocks: name_display += "-"
            if code in rules_map: name_display += "+"
            
            date_str = t['time'][5:19] # MM-DD HH:MM:SS
            
            status = t.get('order_status', '접수')
            raw_status = status
            if "부분체결" in status:
                status = "⏳ 부분체결"
            elif "체결(추정)" in status:
                status = "✅ 체결 추정"
            elif "취소(추정)" in status:
                status = "⚠️ 취소 추정"
            elif "거부" in status or "에러" in status or "REJECTED" in status.upper():
                status = "🚫 주문거부"
            elif "체결" in status:
                status = f"✅ {status}"
            elif "접수" in status:
                status = f"📥 {status}"
            elif "정정" in status:
                status = f"🔧 {status}"
            elif "취소" in status:
                status = f"🗑️ {status}"
            
            reason = t.get('reason') or ""
            
            # 스냅샷에서 상태(강매수 등) 추출하여 사유에 병합
            if t.get('snapshot'):
                try:
                    snap_data = json.loads(t['snapshot'])
                    state_val = snap_data.get('state')
                    if state_val and is_buy and state_val not in reason:
                        reason = f"[{state_val}] {reason}"
                except Exception: pass

            # [사유 태그] 분류 어휘는 core.trade_tags 단일 소스 — 잔고 화면(메뉴 9)과 공유한다.
            if is_buy and reason:
                reason = trade_tags.apply_buy_tag(reason)
            if is_sell and reason:
                reason = trade_tags.apply_sell_tag(reason)

            # [추가] 기간만료/발동실패 상태 사유 태그 적용
            if reason and ("기간만료" in raw_status or "발동실패" in raw_status):
                if not reason.startswith("["):
                    fail_tag = "기간만료" if "기간만료" in raw_status else "발동실패"
                    reason = f"[{fail_tag}] {reason}"

            # [추가] 예약취소 상태 사유 태그 적용
            if reason and ("예약취소" in raw_status or "RES_CAN" in str(t.get('odno', ''))):
                if not reason.startswith("["):
                    reason = f"[예약취소] {reason}"

            # [추가] 예약 주문 발동 사유 태그 적용
            if reason and ("예약" in clean_type or "예약발동" in status):
                if not reason.startswith("["):
                    reserve_tag = "예약매수" if is_buy else ("예약매도" if is_sell else "예약발동")
                    reason = f"[{reserve_tag}] {reason}"

            # [추가] 정정/취소 주문 사유 태그 적용
            if reason and (is_mod or is_cancel):
                if not reason.startswith("["):
                    mod_tag = "정정" if is_mod else "취소"
                    reason = f"[{mod_tag}] {reason}"

            # [추가] 부분체결 상태 사유 태그 적용
            if reason and "부분체결" in raw_status:
                if not reason.startswith("["):
                    reason = f"[부분체결] {reason}"

            # [추가] 체결(추정) 상태 사유 태그 적용
            if reason and "체결(추정)" in raw_status:
                if not reason.startswith("["):
                    reason = f"[체결추정] {reason}"

            # [추가] 취소(추정) 상태 사유 태그 적용
            if reason and "취소(추정)" in raw_status:
                if not reason.startswith("["):
                    reason = f"[취소추정] {reason}"

            # [추가] 주문거부 상태 사유 태그 적용
            if reason and ("거부" in raw_status or "에러" in raw_status or "REJECTED" in raw_status.upper()):
                if not reason.startswith("[") and not reason.startswith("🔴"):
                    reason = f"🔴 [주문거부] {reason}"

            # [추가] 접수(미체결) 상태 사유 태그 적용
            if reason and raw_status == "접수":
                if not reason.startswith("["):
                    reason = f"[미체결] {reason}"

            # [추가] 자동/수동/예약/외부 사유 태그 적용
            # [Fix] 종전 else 분기가 '자동·수동·예약이 아니면 외부'로 단정해, 꼬리표를 잃은
            #  레코드가 전부 [외부]로 찍혔다. 이제 꼬리표가 실제로 외부일 때만 붙인다.
            if reason:
                if "자동" in clean_type and "[자동]" not in reason:
                    reason = f"[자동] {reason}"
                elif "수동" in clean_type and "[수동]" not in reason:
                    reason = f"[수동] {reason}"
                elif "예약" in clean_type and "[예약]" not in reason:
                    reason = f"[예약] {reason}"
                elif "외부" in clean_type and "[외부]" not in reason:
                    reason = f"[외부] {reason}"

            reason_msg = ""
            if reason:
                # [수정] 사유 내에 대괄호가 포함된 경우 포맷팅 (줄바꿈 및 들여쓰기)
                if "[" in reason:
                    # 1. 대괄호 그룹 간 줄바꿈 (] [ -> ]\n         [)
                    formatted = reason.replace("] [", "]\n         [")
                    
                    # 2. 텍스트와 첫 대괄호 사이 줄바꿈
                    # 예: "조건 만족 [점수...]" -> "조건 만족\n         [점수...]"
                    first_bracket_idx = formatted.find("[")
                    if first_bracket_idx > 0:
                        pre_text = formatted[:first_bracket_idx].strip()
                        if pre_text:
                            formatted = f"{pre_text}\n         {formatted[first_bracket_idx:]}"
                    
                    reason_msg = f"\n   사유: {formatted}"
                
                # 기존 로직 (길이가 길고 소괄호가 있는 경우)
                elif len(reason) > 25 and "(" in reason:
                    parts = reason.partition("(")
                    if parts[0].strip():
                        reason_msg = f"\n   사유: {parts[0].strip()}\n         {parts[1]}{parts[2]}"
                    else:
                        reason_msg = f"\n   사유: {reason}"
                else:
                    reason_msg = f"\n   사유: {reason}"
            
            item_msg = f"\n\n• {date_str} | {type_str} | {status}\n   {name_display} {qty}주 @ {price_str}\n   평가: {total_str}원{profit_msg}{reason_msg}"
            
            msg += item_msg
            
        return msg
