# modules/db_manager.py
import contextlib
import sqlite3
import json
import logging
import threading
import os
import shutil
import time
from datetime import datetime, timedelta
import config
from core import context

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# [흔적 없는 실패 방지] 이 파일의 조회 함수 다수는 예외를 삼키고 빈 값(None/[]/{}/False)을
#  돌려준다. 호출부는 그것을 '데이터 없음'으로 읽으므로, **DB 장애가 정상 상태로
#  둔갑한다** — 로그 한 줄 없이. 실제로 위험한 조합이 여럿이다:
#    · get_pending_reserved_orders() → [] : 예약 손절 감시 전체가 조용히 멈춘다
#    · check_trade_exists() → False       : 체결 행을 한 번 더 INSERT 한다(이중 계상)
#    · get_all_stock_strategies() → []    : 개별 룰이 사라지고 전역값으로 판정한다
#    · get_all_trailing_stops() → {}      : 트레일링 앵커를 잃는다
#  반환 계약을 바꾸면 호출부 전체를 손봐야 하므로 **동작은 그대로 두고 흔적만 남긴다.**
#  '모름'과 '없음'을 가르는 것은 그다음 문제이고, 지금 급한 것은 보이지 않는다는 사실이다.
#  운영기가 라즈베리파이(SD 카드)라 I/O 오류·용량 부족이 남의 일이 아니다.
_SWALLOW_LOGGED = {}
#  같은 자리가 계속 실패하면 매 호출 로그가 된다(get_highest_price 는 주기마다 종목 수만큼
#  불린다). 자리별로 이 간격에 한 번만 남긴다 — 조용해지지 않으면서 로그를 익사시키지 않는다.
_SWALLOW_THROTTLE_SEC = 60.0


def _swallowed(where, exc):
    """조회 실패를 삼키되 흔적은 남긴다. (호출부의 반환값은 바뀌지 않는다)"""
    now = time.time()
    if now - _SWALLOW_LOGGED.get(where, 0.0) < _SWALLOW_THROTTLE_SEC:
        return
    _SWALLOW_LOGGED[where] = now
    logger.warning(f"[DB] {where} 실패 — 호출부는 이것을 '데이터 없음'으로 읽는다: "
                   f"{type(exc).__name__}: {exc}")


def _daily_asset_write_failed(date_str, account, exc):
    """자산 스냅샷 쓰기 실패를 드러낸다.

    조회 실패(_swallowed)와 달리 이쪽은 **뒤늦게도 드러나지 않는다** — 다음 주기가
    같은 값을 다시 쓰려 해도 호출부가 '이미 반영했다'고 여기면 재시도 자체가 없다.
    """
    logger.error(f"[DB] 자산 스냅샷 저장 실패({account} {date_str}) — 입출금 보정과 "
                 f"드로다운 고점이 이 행에 걸려 있습니다: {type(exc).__name__}: {exc}")


# ---------------------------------------------------------------------------
# [스키마 번호 · 2026-10-25] _init_db 가 만드는 스키마(테이블·열·인덱스)의 세대. DB 파일 머리(PRAGMA user_version)에
#  남긴다. 종전에는 번호가 없어, 어느 파일이 어느 코드의 스키마인지 파일만 보고 알 수 없었고 코드를 되돌려 옛 코드로
#  새 스키마 파일을 열어도 아무 표시가 없었다.
#  · 스키마를 바꾸면 이 값을 올린다. tests/test_db_schema.py 가 새 DB 의 스키마를 기록(tests/fixtures/db_schema.json)과
#    맞대, 번호를 올리지 않은 변경을 잡는다.
#  · 열 추가는 지금처럼 '없으면 더한다'(멱등, _add_missing_columns)로 쓴다. 매 기동 돌아 어떤 세대의 파일이든 빠진
#    열을 메운다 — 번호로 건너뛰지 않는 이유다(실측 10-25: 맥 실전·파이 두 DB 모두 이 방식으로 새 DB 와 같은 열).
#  · 멱등으로 쓸 수 없는 변경(테이블 재생성 등)이 생기면 그때 `if ver < N:` 단계로 둔다. 번호는 오르기만 한다.
#  [세대] 1 = 2026-10-25 기준 · 2 = 2026-11-14 daily_asset_history.book_transfer_asof·book_income_asof
SCHEMA_VERSION = 3


class DBManager:
    def __init__(self):
        self.db_path = config.DB_FILE_PATH
        self.lock = threading.RLock() # 스레드 간 동기화를 위한 락 (RLock으로 변경)
        self.local = threading.local() # 스레드별 로컬 저장소
        # [추가] 전체 스레드 연결 추적 레지스트리 {thread_id: connection}.
        #  스레드 로컬 연결은 그 스레드가 직접 닫지 않으면 메인에서 정리할 수 없어
        #  ResourceWarning(unclosed database)을 남긴다. 모든 연결을 추적해
        #  close_all_connections()로 일괄 정리할 수 있게 한다.
        #  (sqlite3.Connection은 weakref 불가하므로 thread_id 키의 일반 dict 사용)
        self._all_conns = {}
        self._all_conns_lock = threading.Lock()
        # [추가] 연결 세대. close_all_connections/switch_path가 증가시키면 각 스레드는
        #  다음 사용 시 자신의 캐시된 연결이 낡았음을 알고 새로 연다.
        #  (이게 없으면 다른 스레드의 thread-local이 '이미 닫힌 연결'을 계속 들고 있다가
        #   ProgrammingError: Cannot operate on a closed database 로 터진다)
        self._generation = 0
        # [안전장치] 쓰기 실패 이력. 종전에는 실패해도 console.print 한 줄이 전부였고
        #  (그마저 SCREEN_DEBUG_LEVEL=OFF면 안 나온다) 호출부는 반환값이 없어 실패를
        #  알 수 없었다. 인메모리 캐시는 갱신되므로 **그 세션 동안은 정상으로 보이고,
        #  재기동해야 소실이 드러난다** — 트레일링 최고가가 그렇게 사라지면 청산선이
        #  통째로 어긋난다. 라즈베리파이 SD카드 가득 참·I/O 오류가 실제 발생 조건이다.
        self._write_failures = {'count': 0, 'last_op': '', 'last_error': '',
                                'last_at': None, 'recent': []}
        self._wf_lock = threading.Lock()
        self._init_db()

    #  유실 이력 보관 상한(1GB 라즈베리파이 — 무한히 쌓으면 안 된다)
    WRITE_FAILURE_KEEP = 20

    def _note_write_failure(self, op, detail, error):
        """쓰기 실패를 로그 파일과 카운터에 남긴다.

        console.print 만으로는 안 된다 — 헤드리스 운영이라 보는 사람이 없고,
        로그 파일에도 안 남아 사후 추적이 불가능하다.
        """
        logger.error(f"[DB] 쓰기 실패 {op}({detail}): {error}")
        with self._wf_lock:
            self._write_failures['count'] += 1
            self._write_failures['last_op'] = op
            self._write_failures['last_error'] = str(error)[:200]
            self._write_failures['last_at'] = time.time()
            self._write_failures['recent'].append(
                (datetime.now().strftime("%H:%M:%S"), op, str(detail)))
            del self._write_failures['recent'][:-self.WRITE_FAILURE_KEEP]

    def get_write_failures(self):
        with self._wf_lock:
            return dict(self._write_failures, recent=list(self._write_failures['recent']))

    def reset_write_failures(self):
        with self._wf_lock:
            self._write_failures.update({'count': 0, 'last_op': '', 'last_error': '',
                                         'last_at': None, 'recent': []})

    def disk_free_mb(self):
        """DB가 있는 파티션의 남은 공간(MB). 알 수 없으면 -1."""
        try:
            usage = shutil.disk_usage(os.path.dirname(os.path.abspath(self.db_path)) or '.')
            return usage.free / (1024 * 1024)
        except Exception:
            return -1.0

    def __del__(self):
        """객체 소멸 시 모든 연결 종료"""
        try:
            self.close_all_connections()
        except Exception: pass

    def close_connection(self):
        """현재 스레드의 DB 연결을 명시적으로 종료"""
        try:
            if hasattr(self.local, 'conn') and self.local.conn:
                self.local.conn.close()
                self.local.conn = None
                with self._all_conns_lock:
                    self._all_conns.pop(threading.get_ident(), None)
        except Exception: pass

    def close_all_connections(self):
        """모든 스레드에서 생성된 DB 연결을 닫는다.

        백그라운드 워커 스레드가 직접 close_connection()을 호출하지 못한 채
        종료되면 그 스레드 로컬 연결이 GC 시점까지 열린 채로 남아
        ResourceWarning을 유발한다. 테스트 정리(conftest) 및 프로그램 종료 시
        호출하여 모든 추적 연결을 일괄 정리한다.
        (check_same_thread=False로 생성하므로 다른 스레드에서 close 가능)
        """
        with self._all_conns_lock:
            conns = list(self._all_conns.values())
            self._all_conns.clear()
        self._generation += 1   # 다른 스레드가 닫힌 연결을 재사용하지 않도록 무효화
        for c in conns:
            try:
                c.close()
            except Exception:
                pass
        try:
            if hasattr(self.local, 'conn'):
                self.local.conn = None
        except Exception:
            pass

    def _get_conn(self):
        """스레드별 DB 연결 객체 반환 (없으면 생성)

        세대(_generation)가 바뀌었으면 캐시된 연결이 닫혔거나 다른 DB 파일을 가리키므로
        버리고 새로 연다. 이 검사가 없으면 close_all_connections/switch_path 이후
        다른 스레드가 닫힌 연결을 계속 사용하게 된다.
        """
        gen = self._generation
        if (not hasattr(self.local, 'conn') or self.local.conn is None
                or getattr(self.local, 'gen', None) != gen):
            self.local.gen = gen
            # [수정] check_same_thread=False: 스레드 로컬 구조상 연결은 한 스레드만
            #  사용하므로 동시성 위험은 없으며, 정리(close)를 메인/정리 스레드에서
            #  수행할 수 있도록 스레드 검사를 끈다.
            conn = sqlite3.connect(self.db_path, timeout=60, check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL;") # WAL 모드 설정
            conn.row_factory = sqlite3.Row
            self.local.conn = conn
            with self._all_conns_lock:
                self._all_conns[threading.get_ident()] = conn
        return self.local.conn

    def _is_screen_output_allowed(self):
        return threading.current_thread().name != "TelegramBot"

    def switch_path(self, new_path):
        """DB 파일을 통째로 교체한다 (관찰 모드 전용).

        db 인스턴스는 모듈 import 시점에 생성되므로 세션 모드가 정해지기 전에
        실계좌 경로로 고정된다. 관찰 모드는 실계좌와 **파일을 분리**해야 하므로
        (trailing_stops·half_tp_status가 code를 PK로 써서 같은 파일을 공유하면
         실계좌 포지션의 최고가가 페이퍼 포지션에 섞인다) 세션 초기화 시 이 함수로 갈아끼운다.
        열려 있는 모든 스레드 연결을 닫고 새 경로로 테이블을 재생성한다.
        """
        if not new_path or new_path == self.db_path:
            return
        self.close_all_connections()
        with self.lock:
            self.db_path = new_path
            self._generation += 1
        self._init_db()
        logger.info(f"[DB] 데이터베이스 경로 전환: {new_path}")

    def get_connection(self):
        """현재 스레드의 연결을 반환한다(외부 모듈이 직접 커서를 쓸 때)."""
        return self._get_conn()

    def execute_query(self, query, params=(), fetch=None):
        """범용 쿼리 실행 헬퍼. fetch: None(쓰기) / 'one' / 'all'.

        기존 메서드들과 동일하게 락 + 잠김 재시도를 적용한다.
        """
        with self.lock:
            for attempt in range(5):
                try:
                    conn = self._get_conn()
                    cursor = conn.cursor()
                    cursor.execute(query, params)
                    if fetch == 'one':
                        return cursor.fetchone()
                    if fetch == 'all':
                        return cursor.fetchall()
                    conn.commit()
                    return None
                except sqlite3.OperationalError as e:
                    if "locked" in str(e) and attempt < 4:
                        time.sleep(0.5)
                        continue
                    logger.error(f"[DB] execute_query 실패: {e} | {query[:80]}")
                    raise
        return None

    @contextlib.contextmanager
    def transaction(self):
        """여러 쓰기를 **한 트랜잭션**으로 묶는다. 하나라도 실패하면 전부 되돌린다.

        [왜 필요한가 · 2026-09-05] execute_query 는 호출마다 commit 한다. 원장처럼 여러
         행이 함께 맞아야 하는 갱신을 그렇게 쓰면, 중간에 하나가 실패했을 때
         **절반만 반영된 상태**가 남는다. 가상투자 체결이 그랬다 — 예수금·포지션·체결
         기록을 따로 썼다.

         쓰기는 이 커서로만 할 것. 블록 안에서 execute_query 를 부르면 같은 스레드의
         같은 연결에서 먼저 commit 해 버려 트랜잭션이 깨진다(읽기는 블록 밖에서 미리).
        """
        with self.lock:
            conn = self._get_conn()
            cur = conn.cursor()
            try:
                yield cur
            except Exception:
                try:
                    conn.rollback()
                except Exception as e:      # noqa: BLE001
                    logger.error(f"[DB] 트랜잭션 롤백 실패: {e}")
                raise
            conn.commit()

    def _init_db(self):
        """DB 초기화 (테이블 생성 등) - 메인 스레드에서 한 번만 실행"""
        with self.lock:
            conn = None
            try:
                conn = sqlite3.connect(self.db_path, timeout=60)
                conn.execute("PRAGMA journal_mode=WAL;")
                cursor = conn.cursor()
                
                # 거래 내역 테이블 생성
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS trades (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        time TEXT,
                        type TEXT,
                        code TEXT,
                        name TEXT,
                        qty TEXT,
                        price TEXT,
                        odno TEXT,
                        org_odno TEXT,
                        account TEXT,
                        is_sim INTEGER,
                        snapshot TEXT
                    )
                ''')

                # [최적화] 자동매매 주기의 배치 조회(WHERE code IN ...)가 풀스캔하지 않도록 종목코드 인덱스
                #  (라즈베리파이 SD카드 SQLite I/O 절감. 기존 DB에도 IF NOT EXISTS로 안전 적용)
                cursor.execute("CREATE INDEX IF NOT EXISTS idx_trades_code ON trades(code)")

                # 트레일링 스탑 추적 테이블 생성
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS trailing_stops (
                        code TEXT PRIMARY KEY,
                        highest_price REAL,
                        update_time TEXT,
                        ref_avg_price REAL DEFAULT 0.0,
                        ref_pchs_amt REAL DEFAULT 0.0,
                        pyramid_count INTEGER DEFAULT 0
                    )
                ''')
                
                # [추가] 종목별 개별 트레이딩 룰 테이블 생성
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS stock_strategies (
                        code TEXT PRIMARY KEY,
                        name TEXT,
                        buy_score REAL,
                        buy_rsi REAL,
                        buy_vol_strength REAL,
                        sell_score REAL,
                        stop_loss REAL,
                        take_profit REAL,
                        take_profit_rsi REAL,
                        ts_activation REAL,
                        ts_callback REAL,
                        updated_at TEXT,
                        memo TEXT,
                        weights TEXT,
                        invest_ratio REAL,
                        time_stop_days INTEGER,
                        use_atr_stop INTEGER,
                        atr_stop_multiplier REAL,
                        half_take_profit_use INTEGER,
                        buy_ask_bid_ratio REAL,
                        auto_adjust_ask_bid_ratio INTEGER
                    )
                ''')

                # [Fix: Point 2] 반익절(Half TP) 상태 추적 테이블 생성
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS half_tp_status (
                        code TEXT PRIMARY KEY,
                        update_time TEXT
                    )
                ''')
                
                # [추가] 일별 자산 스냅샷 테이블 생성
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS daily_asset_history (
                        date TEXT,
                        account TEXT,
                        asset REAL,
                        PRIMARY KEY (date, account)
                    )
                ''')

                # [추가] 공시 알림 중복방지 테이블 (접수번호 기준)
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS notified_disclosures (
                        rcept_no TEXT PRIMARY KEY,
                        notified_at TEXT
                    )
                ''')

                # [추가] 매매일지 웹서버 전송 대기열 (Outbox 패턴)
                #  체결 기록과 '같은 트랜잭션'으로 적재해 두고 백그라운드 워커가 배치 전송한다.
                #  체결 처리 루프에서 직접 HTTP를 때리면 네트워크 지연에 매매가 묶이고,
                #  전송 실패 시 그 기록이 그대로 유실된다. 큐에 남겨야 재부팅·단절 후에도 복구된다.
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS journal_outbox (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        exec_id TEXT UNIQUE,
                        payload TEXT,
                        created_at TEXT,
                        attempts INTEGER DEFAULT 0,
                        last_attempt_at TEXT,
                        last_error TEXT,
                        synced_at TEXT,
                        remote_id TEXT,
                        dead_at TEXT,
                        reject_count INTEGER DEFAULT 0,
                        is_backlog INTEGER DEFAULT 0,
                        needs_patch INTEGER DEFAULT 0
                    )
                ''')
                # dead_at      : 서버가 반복 거절한 행을 대기열에서 뺀다. 지우지 않고 표시만
                #                하는 이유 — 무엇이 왜 못 나갔는지 last_error 와 함께 남아야
                #                운용자가 원인을 찾는다.
                # reject_count : '서버가 이 건을 명시적으로 거절한' 횟수만 센다. attempts 와
                #                반드시 분리해야 한다 — attempts 로 포기 판정을 하면 웹서버가
                #                반나절만 죽어 있어도 대기열 전체가 통째로 폐기된다.
                # is_backlog  : 재동기화처럼 뒤늦게 밀어 넣은 행. 정렬에서 뒤로 보내
                #               실시간 체결이 대량 backlog 뒤에 줄 서지 않게 한다.
                # needs_patch : 이미 서버에 들어간 기록의 **정정분**. 서버는 같은
                #               brokerExecutionId 를 duplicate 로 건너뛰기만 하므로
                #               (덮어쓰지 않는다) 다시 POST 해서는 값이 갱신되지 않는다.
                #               이 표시가 붙은 행은 PATCH 로 보낸다.
                #  아래 인덱스가 is_backlog·dead_at 을 쓰므로 인덱스보다 먼저 더한다.
                failed = self._add_missing_columns(cursor, "journal_outbox", (
                    ("dead_at", "TEXT"),
                    ("reject_count", "INTEGER DEFAULT 0"),
                    ("is_backlog", "INTEGER DEFAULT 0"),
                    ("needs_patch", "INTEGER DEFAULT 0")))
                # 전송 대기 행 조회는 synced_at·dead_at 이 모두 NULL 인 것만 보고,
                # is_backlog 순으로 실시간 체결을 먼저 집는다.
                #  CREATE INDEX IF NOT EXISTS 는 '이름'만 보므로, 정의를 바꿀 때는
                #  이름에 버전을 올려야 한다. 같은 이름을 쓰면 기존 DB 는 옛 정의를
                #  그대로 들고 있게 되어 새 정렬이 인덱스를 타지 못한다.
                for stale in ('idx_journal_outbox_pending', 'idx_journal_outbox_queue'):
                    cursor.execute(f"DROP INDEX IF EXISTS {stale}")
                cursor.execute(
                    "CREATE INDEX IF NOT EXISTS idx_journal_outbox_queue_v2 "
                    "ON journal_outbox(synced_at, dead_at, is_backlog, id)")
                
                # [추가] 기초잔고 전송 표시 — 계좌당 한 번만 보낸다.
                #  연동 이전부터 들고 있던 종목은 매수 기록이 서버에 영영 없다. 그러면
                #  그 종목의 첫 매도가 '매수 기록 없음'으로 찍히고 보유 수량이 음수로
                #  내려간다. 기초잔고는 그 구멍을 메우는 1회성 씨앗이라, 두 번 보내면
                #  거꾸로 없는 매수를 만들어 낸다 — 보냈다는 사실을 반드시 남겨야 한다.
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS journal_opening (
                        account TEXT PRIMARY KEY,
                        as_of TEXT,
                        sent_at TEXT,
                        count INTEGER DEFAULT 0
                    )
                ''')

                # [추가] 예약 주문 테이블 생성
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS reserved_orders (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        cano TEXT, acnt TEXT, market TEXT,
                        order_type TEXT, code TEXT, name TEXT,
                        qty INTEGER, order_price REAL,
                        condition_type TEXT, target_price REAL, target_time TEXT,
                        status TEXT DEFAULT 'PENDING', odno TEXT,
                        fail_reason TEXT,
                        expire_dt TEXT,
                        lowest_price REAL DEFAULT 0.0,
                        highest_price REAL DEFAULT 0.0,
                        composite_json TEXT,
                        triggered_at TIMESTAMP,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                ''')

                # [추가] 권리 조정 감시 기준점.
                #  예약 주문이 걸린 **미보유** 종목은 잔고가 없어 평단 비교(engine.detect_
                #  corporate_action)를 쓸 수 없다. 대신 '우리가 기록해 둔 과거 종가'와
                #  '오늘 조회한 같은 날짜의 종가'를 맞대 본다. 권리 조정이 나면 거래소가
                #  과거 시세를 소급 수정하므로 그 차이가 곧 조정 배율이다.
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS corp_action_refs (
                        code TEXT PRIMARY KEY,
                        ref_date TEXT,
                        ref_close REAL DEFAULT 0.0,
                        source TEXT,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                ''')

                # [추가 2026-08-19] 신호 원장 — 매수 신호가 게이트에서 어떻게 됐는가.
                #  [왜 필요한가] 실매매에만 있는 게이트(체결강도·매도잔량비·재진입 차단)는
                #   일봉 백테스트에 아예 없어 이 기계의 운영 기록으로만 셀 수 있다. 그런데
                #   그 기록이 로그 **문자열**뿐이라 두 가지가 걸렸다.
                #    ① 30일 뒤 지워진다 — config가 "3개월쯤 쌓여야 답할 수 있다"고 적어 둔
                #       바로 그 증거를. 그래서 감사 창이 영원히 18거래일에 묶여 있었다.
                #    ② 파싱이 위험하다 — `[매도비:3.92]`(정보 표기)와 `매도비:3.92<1.0`
                #       (차단)을 혼동해 차단율을 1.3% → 75%로 잘못 보고한 적이 있다.
                #  [왜 하루 1행인가] 주기마다 1행이면 44종목×약 390주기 = 하루 17,000행이라
                #   파이3 SD카드에 부담이다. 감사가 묻는 것은 "그날 그 신호가 한 번도 못
                #   뚫었는가(완전 차단), 일부만 막혔는가(부분 차단)"이므로 **(일자, 종목)당
                #   1행에 주기 수를 세면 충분**하다. 하루 최대 44행 → 1년에 1.5MB 남짓.
                #  [주의] 매수 상태였던 주기만 센다. 애초에 신호가 아니었던 것까지 세면
                #   차단율의 분모가 부풀어 기회비용을 과대평가한다.
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS signal_ledger (
                        date TEXT,
                        code TEXT,
                        -- 실전/모의는 같은 DB 파일을 쓰고 trades는 is_sim으로 가른다.
                        --  원장도 같이 갈라야 한다 — 재진입 차단·상관 차단은 그 계좌의
                        --  보유 상태에 따라 달라지므로, 섞으면 차단율이 무엇을 뜻하는지
                        --  알 수 없게 된다(관찰모드는 DB 파일 자체가 분리된다).
                        is_sim INTEGER DEFAULT 0,
                        name TEXT,
                        cycles INTEGER DEFAULT 0,
                        passed INTEGER DEFAULT 0,
                        blocked_vol INTEGER DEFAULT 0,
                        blocked_abr INTEGER DEFAULT 0,
                        blocked_hold INTEGER DEFAULT 0,
                        blocked_corr INTEGER DEFAULT 0,
                        blocked_rs INTEGER DEFAULT 0,
                        blocked_tq INTEGER DEFAULT 0,
                        blocked_reentry INTEGER DEFAULT 0,
                        blocked_other INTEGER DEFAULT 0,
                        -- [계좌 상태] 게이트는 통과했는데 계좌가 못 사게 한 주기.
                        --  passed 와 함께 오른다(신호는 섰고, 막은 것은 계좌다).
                        --  이 둘이 없던 동안 원장은 '왜 안 샀나'를 답하지 못했다 — 실제로
                        --  2026-08-27~28 가상투자에서 대한항공이 287주기 내내 passed 인데
                        --  매수는 0건이었고(슬롯 4/4 만석), 그 사유는 로그에만 있었다.
                        --  로그 파싱은 원장을 만든 이유 자체이므로 되돌아갈 수 없다.
                        blocked_slot INTEGER DEFAULT 0,
                        blocked_cash INTEGER DEFAULT 0,
                        -- [주문 단계 · 2026-11-15] 게이트도 통과하고 슬롯·예수금도 있었는데 **주문을 짜다가**
                        --  접은 주기. 역시 passed 와 함께 오른다.
                        --   blocked_size: 1주 가격이 배분액의 상한 배수(MAX_POSITION_OVERSHOOT)를 넘었다
                        --   blocked_heat: 포트폴리오 총 리스크 한도(히트 캡)에 남은 예산이 1주에 못 미쳤다
                        --  이 둘이 없던 동안 그런 주기는 '통과·차단 0'으로만 남았다(2026-10-23 가상투자
                        --  삼성바이오로직스: 통과 4주기·차단 0·매수 0 — 실제는 1주 1,478,000원이 배분액의 2.3배).
                        --  같은 주기의 앞 순위 후보가 마지막 슬롯·예수금을 써서 밀린 후보는 위 두 칸에 센다.
                        blocked_size INTEGER DEFAULT 0,
                        blocked_heat INTEGER DEFAULT 0,
                        -- [시장 필터] 종목 판정 **자체를 못 한** 주기. 위 게이트들과 성격이
                        --  다르다 — 나머지는 '분석해 보니 미달'이지만 이것은 시장 필터가
                        --  분석 전에 잘라, 그 종목이 신호였는지 알 수 없다는 뜻이다.
                        --  그래서 별도 칸에 둔다(차단율의 분자로 섞으면 안 된다).
                        --  이 칸이 없던 동안 필터를 켠 계좌의 원장은 통째로 비어 있었다
                        --  (실전 trade_history.db: 2026-08-19 신설 후 2026-09-08까지 0행).
                        blocked_market INTEGER DEFAULT 0,
                        max_score REAL DEFAULT 0.0,
                        max_vol REAL,
                        min_abr REAL,
                        last_state TEXT,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY (date, code, is_sim)
                    )
                ''')

                # [체결 인지 지연 · 2026-09-13] 웹소켓이 값을 하는지는 백테스트로 못 잰다 —
                #  이득이 전략이 아니라 **지연**에 있다. 그래서 체결이 '인지된' 순간마다
                #  한 행을 남긴다: 웹소켓이 그 주문을 언제 먼저 알렸는지(못 알렸으면 NULL),
                #  감시기가 언제 알아챘는지, 그 주기가 웹소켓에 깨워진 것인지.
                #  recognized_at - ws_event_at 이 곧 '푸시 → 인지' 지연이고, poll_interval 은
                #  웹소켓이 없었다면 최대 얼마나 기다렸을지다. 행은 하루 체결 수만큼이라
                #  파이3에서도 부담이 없다. 실패해도 매매에 영향을 주지 않는다.
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS fill_latency (
                        date TEXT,
                        odno TEXT,
                        broker TEXT,                 -- 'toss' | 'kis'
                        code TEXT,
                        side TEXT,
                        ws_event_at REAL,            -- 그 주문의 첫 WS 이벤트(epoch). NULL = WS가 안 알림
                        recognized_at REAL NOT NULL, -- 감시기가 체결을 알아챈 순간(epoch)
                        woke_by_ws INTEGER DEFAULT 0,-- 이 주기가 WS 통보로 깨워졌는가
                        poll_interval REAL,          -- 그 순간의 폴링 주기(초) — WS 없을 때의 최대 대기
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY (date, odno, broker)
                    )
                ''')

                # [채점 경계 원장 · 2026-10-16] 시너지 두 항목(각 1점)은 'MACD 확산 유지'
                #  (macd_hist >= prev×0.8) 조건을 공유해, 그 경계에서 점수가 2점씩 뛴다.
                #  경계가 실제로 진입을 가르는지 — 매수 상태가 된 경우뿐 아니라 **경계 때문에
                #  후보에서 빠진 경우까지** — 알려면 signal_ledger(매수 상태 주기만 센다)로는
                #  부족하다. 그래서 '경계 근처·확산 뒤집힘·문턱 교차·가격 모멘텀 fail-open' 이
                #  있었던 종목만 (일자, 종목)당 1행에 센다. 아무 일 없던 종목은 쓰지 않는다
                #  (파이3 SD카드 쓰기 절감 — 주기당 executemany 1회, 신호 원장과 같은 규약).
                #  판단에는 쓰지 않는 관측 표다. 값은 score_model.boundary_event 정의를 따른다.
                cursor.execute('''
                    CREATE TABLE IF NOT EXISTS score_boundary_ledger (
                        date TEXT,
                        code TEXT,
                        is_sim INTEGER DEFAULT 0,
                        name TEXT,
                        cycles INTEGER DEFAULT 0,          -- 이 표에 기록된(사건이 있던) 주기 수
                        near_cycles INTEGER DEFAULT 0,     -- 비율 경계(0.8배) ±0.1 안
                        flips INTEGER DEFAULT 0,           -- 직전 관측 대비 확산 조건이 뒤집힌 횟수
                        admitted_cycles INTEGER DEFAULT 0, -- 확산 덕에 BUY_SCORE 를 넘긴 주기
                        excluded_cycles INTEGER DEFAULT 0, -- 확산 실패로 BUY_SCORE 미달인 주기
                        cf_gained_buy INTEGER DEFAULT 0,   -- 반사실 상태가 매수(실제는 아님) = 경계가 막음
                        cf_lost_buy INTEGER DEFAULT 0,     -- 반사실 상태가 매수 아님(실제는 매수) = 경계가 들임
                        fail_open_cycles INTEGER DEFAULT 0,-- 가격 모멘텀 단기 게이트 미확인 가점
                        max_unknown INTEGER DEFAULT 0,     -- 확인 불가 항목 수의 최댓값
                        min_ratio REAL,
                        max_ratio REAL,
                        max_score REAL DEFAULT 0.0,
                        last_state TEXT,
                        rules_version TEXT,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY (date, code, is_sim)
                    )
                ''')

                # [마이그레이션 2026-08-19] is_sim 없이 만들어진 원장을 옮긴다.
                #  PK가 (date, code) → (date, code, is_sim)로 바뀌므로 ALTER로는 안 되고
                #  테이블을 다시 만들어야 한다. 기존 행은 전부 실전(0)으로 본다 —
                #  원장은 2026-08-19에 신설됐고 그 전에는 모드 구분 없이 쌓인 적이 없다.
                cursor.execute("PRAGMA table_info(signal_ledger)")
                _led_cols = [c[1] for c in cursor.fetchall()]
                if _led_cols and "is_sim" not in _led_cols:
                    cursor.execute("ALTER TABLE signal_ledger RENAME TO signal_ledger_old")
                    cursor.execute('''
                        CREATE TABLE signal_ledger (
                            date TEXT, code TEXT, is_sim INTEGER DEFAULT 0, name TEXT,
                            cycles INTEGER DEFAULT 0, passed INTEGER DEFAULT 0,
                            blocked_vol INTEGER DEFAULT 0, blocked_abr INTEGER DEFAULT 0,
                            blocked_hold INTEGER DEFAULT 0, blocked_corr INTEGER DEFAULT 0,
                            blocked_rs INTEGER DEFAULT 0, blocked_tq INTEGER DEFAULT 0,
                            blocked_reentry INTEGER DEFAULT 0, blocked_other INTEGER DEFAULT 0,
                            max_score REAL DEFAULT 0.0, max_vol REAL, min_abr REAL,
                            last_state TEXT,
                            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                            PRIMARY KEY (date, code, is_sim)
                        )
                    ''')
                    cursor.execute('''
                        INSERT INTO signal_ledger
                            (date, code, is_sim, name, cycles, passed, blocked_vol, blocked_abr,
                             blocked_hold, blocked_corr, blocked_rs, blocked_tq, blocked_reentry,
                             blocked_other, max_score, max_vol, min_abr, last_state, updated_at)
                        SELECT date, code, 0, name, cycles, passed, blocked_vol, blocked_abr,
                               blocked_hold, blocked_corr, blocked_rs, blocked_tq, blocked_reentry,
                               blocked_other, max_score, max_vol, min_abr, last_state, updated_at
                        FROM signal_ledger_old
                    ''')
                    cursor.execute("DROP TABLE signal_ledger_old")
                    print("[DB] 신호 원장에 계좌 구분(is_sim) 추가됨")

                # [마이그레이션 2026-08-30] 일자별 순입출금. 자산 이력을 **옮기지 않고**
                #  드로다운 기준을 맞추기 위한 값이다(get_max_daily_asset 주석 참조).
                # [마이그레이션 2026-09-01] principal: 그날의 기준 원금(현금+매입원가-실현손익).
                #  프로그램이 꺼져 있던 사이의 입출금을 되찾는 유일한 대조점이다
                #  (trader._reconcile_offline_transfer 주석 참조).
                # [마이그레이션 2026-11-14] book_*_asof: 그 원금을 잰 **시각까지** 그날 결제된 증권사
                #  거래내역의 입출금·수익분(토스 1.2.28). 원금은 '그 시각'의 값인데 거래내역 조회는
                #  날짜 단위라, 다음 대조가 이 몫을 빼야 같은 구간을 비교한다(save_daily_asset 참조).
                #  NULL = 모른다(한투·가상·조회 실패·이 열이 생기기 전의 행).
                failed += self._add_missing_columns(cursor, "daily_asset_history", (
                    ("net_transfer", "REAL DEFAULT 0"),
                    ("principal", "REAL"),
                    ("book_transfer_asof", "REAL"),
                    ("book_income_asof", "REAL")))

                # [마이그레이션 2026-08-30 / 2026-09-08] 계좌 상태·시장 필터 차단 컬럼 추가.
                #  PK가 그대로라 ADD로 족하다. (이 지점은 위 is_sim 재생성 뒤라 컬럼 목록을
                #  다시 읽는다 — 재생성된 표에는 이 칸들이 없다.)
                #  [2026-11-15] 주문 단계 보류 2칸(blocked_size·blocked_heat) — 같은 방식.
                failed += self._add_missing_columns(cursor, "signal_ledger", (
                    ("blocked_slot", "INTEGER DEFAULT 0"),
                    ("blocked_cash", "INTEGER DEFAULT 0"),
                    ("blocked_market", "INTEGER DEFAULT 0"),
                    ("blocked_size", "INTEGER DEFAULT 0"),
                    ("blocked_heat", "INTEGER DEFAULT 0")))

                # 컬럼 확장 (마이그레이션)
                failed += self._add_missing_columns(cursor, "trades", {
                    "profit_amt": "INTEGER DEFAULT 0",
                    "profit_rate": "REAL DEFAULT 0.0",
                    "reason": "TEXT",
                    "strategy_score": "REAL DEFAULT 0",
                    "order_status": "TEXT DEFAULT '접수'",
                    "stop_loss_rate": "REAL DEFAULT 0.0",
                    # [비용] 매도 시점의 매입평균가. 체결 확인 단계에서 '실제 체결가' 기준으로
                    #  실현손익을 다시 계산하려면 매입가가 있어야 한다(주문 시점 추정치가 아니라).
                    "buy_price": "REAL DEFAULT 0.0",
                    # [2026-09-14] 실거래 profit_amt 는 총차익(비용 제외)이다. 원금 불변량만 이 비용을
                    #  빼서 순손익으로 본다(core.trading_cost.realized_profit 주석). 가상투자 행은 0.
                    "cost_amt": "REAL DEFAULT 0.0",
                })

                # stock_strategies 테이블 컬럼 확장 (memo 추가)
                failed += self._add_missing_columns(cursor, "stock_strategies", {
                    "buy_vol_strength": "REAL", "memo": "TEXT", "weights": "TEXT",
                    "invest_ratio": "REAL", "time_stop_days": "INTEGER",
                    "use_atr_stop": "INTEGER", "atr_stop_multiplier": "REAL",
                    "half_take_profit_use": "INTEGER",
                    # [2026-10-24] 룰 입력 화면이 받던 두 값의 열이 없어 저장 때마다 버려졌다
                    #  (엔진은 늘 전역값). 기존 행은 NULL = 전역값을 따른다(engine.rule_value).
                    "buy_ask_bid_ratio": "REAL", "auto_adjust_ask_bid_ratio": "INTEGER",
                })

                # [추가] trailing_stops 컬럼 확장 — 코퍼레이트 액션(액면분할·무상증자) 탐지용.
                #  최고가는 원시 가격이라 분할이 일어나면 조정 전 값으로 남는다. 직전 주기의
                #  매입평균단가·매입금액을 함께 들고 있어야 '평단만 바뀌고 매입금액은 그대로'인
                #  분할을 매수·매도와 구분할 수 있다(engine.detect_corporate_action 주석 참조).
                # [추가] pyramid_count — 증액 횟수를 자유 텍스트 사유가 아니라 여기 둔다.
                #  (사유 파싱은 기록이 유실되면 0으로 읽혀 상한을 넘겨 증액된다)
                failed += self._add_missing_columns(cursor, "trailing_stops", (
                    ("pyramid_count", "INTEGER DEFAULT 0"),
                    ("ref_avg_price", "REAL DEFAULT 0.0"),
                    ("ref_pchs_amt", "REAL DEFAULT 0.0")))

                # reserved_orders 테이블 컬럼 확장
                #  [추가 2026-09-06] triggered_at: 발동 시각. odno 는 **당일 채번**이라 그 값만으로는
                #   유일하지 않은데([[odno-daily-reset]]), 예약 주문 행은 발동 뒤에도 계속
                #   남아 있어 몇 주 전 TRIGGERED 행이 오늘 체결의 '예약 주문'으로 잡혔다.
                #   created_at 으로는 가를 수 없다 — 지난주에 걸어 둔 예약이 오늘 발동할
                #   수 있어 생성일과 발동일이 다르다. 발동한 날을 따로 적는다.
                #  composite_json: 복합(AND) 조건 예약 주문의 서브 조건 리스트(JSON)
                failed += self._add_missing_columns(cursor, "reserved_orders", (
                    ("fail_reason", "TEXT"),
                    ("expire_dt", "TEXT"),
                    ("triggered_at", "TIMESTAMP"),
                    ("lowest_price", "REAL DEFAULT 0.0"),
                    ("highest_price", "REAL DEFAULT 0.0"),
                    ("composite_json", "TEXT")))

                self._stamp_schema_version(cursor, failed)

                conn.commit()
            except Exception as e:
                # [흔적] 종전에는 console.print 한 줄이 전부였고, 그마저
                #  SCREEN_DEBUG_LEVEL=OFF면 안 나왔다. 운영은 헤드리스(라즈베리파이)라
                #  보는 사람이 없고 로그 파일에도 안 남아, **스키마가 반쯤 적용된 채
                #  시스템이 그대로 기동한다.** 그 뒤의 모든 조회는 '데이터 없음'으로
                #  보이고(_swallowed 참조) 원인은 어디에도 없다.
                #  기동을 막지는 않는다 — 포지션을 든 채 손절·트레일링이 멈추는 쪽이 더
                #  나쁘다. 대신 쓰기 실패와 **같은 창구**로 올려 운영자에게 닿게 한다
                #  (trader 가 이 카운터를 읽어 텔레그램으로 알린다).
                logger.error(f"[DB] 초기화/마이그레이션 실패 — 스키마가 불완전할 수 있다: {e}",
                             exc_info=True)
                self._note_write_failure("DB 초기화", self.db_path, e)
                if self._is_screen_output_allowed() and config.SCREEN_DEBUG_LEVEL != "OFF":
                    config.console.print(f"[red][DB] Init Error: {e}[/red]")
            finally:
                # [수정] 예외 발생 시에도 연결을 확실히 닫아 ResourceWarning(unclosed database) 방지
                if conn is not None:
                    conn.close()

    def _add_missing_columns(self, cursor, table, columns):
        """table 에 없는 열만 더한다(멱등 — 매 기동 돈다). 더하지 못한 열을 'table.col' 목록으로 돌려준다.

        columns 는 (열, 정의) 쌍의 나열이나 {열: 정의}. 종전에는 테이블마다 같은 검사·추가·실패 기록을 손으로
        되풀이했고(일곱 곳), 그중 자산 이력·신호 원장 두 곳은 실패 기록 없이 예외로 뒤 테이블의 열 추가까지 멈췄다.
        """
        if isinstance(columns, dict):
            columns = columns.items()
        have = {info[1] for info in cursor.execute(f"PRAGMA table_info({table})").fetchall()}
        failed = []
        for col, ddl in columns:
            if col in have:
                continue
            try:
                cursor.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
            except Exception as e:
                #  화면에만 찍으면 헤드리스 운영(라즈베리파이)에서는 아무도 못 본다.
                #  컬럼이 없으면 그 컬럼을 읽는 조회가 **영영** 실패하므로 반드시 남긴다.
                logger.error(f"[DB] {table} 컬럼 추가 실패({col}): {e}")
                config.console.print(f"[red][DB] {table} 컬럼 추가 실패({col}): {e}[/red]")
                failed.append(f"{table}.{col}")
                continue
            logger.info(f"[DB] {table} 컬럼 추가: {col}")
            if self._is_screen_output_allowed() and config.SCREEN_DEBUG_LEVEL != "OFF":
                config.console.print(f"[dim green][DB] {table} 테이블에 {col} 컬럼 추가[/dim green]")
        return failed

    def _stamp_schema_version(self, cursor, failed):
        """기준 스키마를 다 갖춘 파일에 세대 번호(SCHEMA_VERSION)를 남긴다. 번호는 오르기만 한다.

        · 파일 번호가 코드보다 크면 더 새 코드가 쓰던 파일이다(코드를 되돌렸거나 다른 기기의 DB 를 옮겨 왔다).
          낮추지 않고 경고만 남긴다 — 옛 코드는 모르는 열을 읽지 않을 뿐 대개 그대로 돈다. 다만 그 사이 새 코드가
          테이블을 다시 만든 적이 있으면(예: 신호 원장 PK 변경) 옛 코드의 쓰기가 실패할 수 있다.
        · 열 추가가 하나라도 실패했으면 올리지 않는다 — 덜 갖춘 파일에 '갖췄다'는 번호를 붙이지 않는다. 실패는
          운용자에게 닿는 창구(_note_write_failure → 주 루프의 DB 쓰기 실패 알림)로 올린다. 다음 기동이 다시 메운다.
        """
        ver = cursor.execute("PRAGMA user_version").fetchone()[0]
        if ver > SCHEMA_VERSION:
            msg = (f"[DB] 이 DB 파일은 더 새 코드의 스키마입니다(파일 {ver} > 코드 {SCHEMA_VERSION}) — "
                   f"코드를 되돌렸거나 다른 기기의 DB 를 옮겨 왔습니다: {self.db_path}")
            logger.warning(msg)
            if self._is_screen_output_allowed() and config.SCREEN_DEBUG_LEVEL != "OFF":
                config.console.print(f"[yellow]{msg}[/yellow]")
        if failed:
            self._note_write_failure("DB 초기화", self.db_path, f"컬럼 추가 실패 {', '.join(failed)}")
            return
        if ver < SCHEMA_VERSION:
            cursor.execute(f"PRAGMA user_version = {int(SCHEMA_VERSION)}")
            logger.info(f"[DB] 스키마 번호 {ver} → {SCHEMA_VERSION}: {self.db_path}")

    def _enqueue_journal(self, cursor, trade):
        """매매일지 웹서버 전송 대기열에 적재 (호출자의 트랜잭션 안에서 실행).

        연동이 꺼져 있거나 어떤 이유로든 실패해도 **거래 기록 저장은 절대 방해하지 않는다.**
        일지 전송은 부가 기능이고 거래 기록이 본질이므로, 여기서 예외를 올리면 안 된다.
        """
        try:
            from modules import journal_sync
            journal_sync.enqueue(cursor, trade)
        except Exception as e:
            # 거래 기록은 그대로 저장되지만 이 체결은 일지로 나가지 않는다 —
            # 조용히 넘기면 나중에 누락 원인을 못 찾으므로 반드시 남긴다.
            logger.warning(f"[Journal] 전송 대기열 적재 실패 (거래 기록은 정상 저장됨): {e}")

    def _requeue_journal_after_update(self, cursor, odno, where_status, on_date=None):
        """정정된 체결 기록을 매매일지 대기열에 **다시 반영**한다.

        outbox 의 payload 는 적재 시점 스냅샷이다. 그래서 뒤늦은 정정 — 부분체결이
        여러 폴링 주기에 걸쳐 수량·평균단가가 확정되면서 실현손익이 다시 계산되는
        경우가 대표적이다 — 이 로컬 DB 에만 남고 웹 매매일지에는 옛 값이 그대로 있었다.
        (실측 2026-09-03: 로컬 681,999원 / 전송된 값 204,601원)

        웹 매매일지는 사람이 성과를 판단하는 화면이므로 로컬과 갈리면 안 된다.
        `resend=True` 는 큐에 있던 행의 payload 를 덮고 전송 대기로 되돌린다.
        **이미 보낸 건은 다시 POST 해도 갱신되지 않는다** — 서버는 같은
        brokerExecutionId 를 duplicate 로 건너뛰기만 하고 값을 덮지 않는다
        (stock-memo: trading_api/entries._insert_trade). 그래서 journal_sync 가
        remote_id 를 보고 PATCH 로 보낸다. 전송 포기(dead-letter)된 행은 건드리지 않는다.

        일지 전송은 부가 기능이다 — 어떤 이유로든 여기서 거래 기록 갱신을 막지 않는다.
        """
        try:
            from modules import journal_sync
            if not journal_sync.is_enabled():
                return
            q = "SELECT * FROM trades WHERE odno = ?"
            params = [odno]
            if on_date:
                q += " AND substr(time, 1, 10) = ?"
                params.append(on_date)
            if where_status is not None:
                q += " AND order_status = ?"
                params.append(where_status)
            for row in cursor.execute(q, params).fetchall():
                trade = dict(row)
                if trade.get('order_status') not in journal_sync._SYNCABLE_STATUS:
                    continue
                journal_sync.enqueue(cursor, trade, resend=True)
        except Exception as e:
            logger.warning(f"[Journal] 정정분 재적재 실패 (거래 기록은 정상 갱신됨): {e}")

    def insert_trade(self, type_str, code, name, qty, price, odno, org_odno=None, snapshot=None, profit_amt=0, profit_rate=0.0, reason=None, score=0, order_status="접수", custom_time=None, stop_loss_rate=0.0, buy_price=0.0, cost_amt=0.0):
        """거래 내역 및 스냅샷 저장"""
        # 쓰기 작업은 락으로 보호하여 순차 처리 (SQLite 특성상 안전)
        with self.lock:
            for attempt in range(5):
                try:
                    if self._is_screen_output_allowed() and config.SCREEN_DEBUG_LEVEL == "DEBUG":
                        config.console.print(f"[dim cyan][DB][{threading.get_ident()}] insert_trade 요청 ({attempt+1}/5): {type_str} {name}({code})[/dim cyan]")

                    conn = self._get_conn()
                    cursor = conn.cursor()
                    
                    now_str = custom_time if custom_time else datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    
                    acc_no = f"{config.session.cano}-{config.session.acnt_prdt_cd}"
                    if getattr(context.trade_context, 'use_auto_account', False) and config.session.auto_cano:
                        acc_no = f"{config.session.auto_cano}-{config.session.auto_acnt_prdt_cd}"
                    
                    is_sim = 0
                    snapshot_json = json.dumps(snapshot, ensure_ascii=False) if snapshot else "{}"
                    
                    cursor.execute('''
                        INSERT INTO trades (time, type, code, name, qty, price, odno, org_odno, account, is_sim, snapshot, profit_amt, profit_rate, reason, strategy_score, order_status, stop_loss_rate, buy_price, cost_amt)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ''', (now_str, type_str, code, name, str(qty), str(price), odno, org_odno, acc_no, is_sim, snapshot_json, profit_amt, profit_rate, reason, score, order_status, stop_loss_rate, buy_price, float(cost_amt or 0.0)))

                    # [추가] 매매일지 웹서버 전송 대기열 적재.
                    #  거래 기록과 같은 트랜잭션에서 처리해야 '기록은 남았는데 전송 큐엔 없는'
                    #  틈이 생기지 않는다. 전송 자체는 백그라운드 워커가 담당한다.
                    self._enqueue_journal(cursor, {
                        'time': now_str, 'type': type_str, 'code': code, 'name': name,
                        'qty': qty, 'price': price, 'odno': odno, 'org_odno': org_odno,
                        'account': acc_no, 'is_sim': is_sim, 'profit_amt': profit_amt,
                        'profit_rate': profit_rate, 'reason': reason,
                        'strategy_score': score, 'order_status': order_status,
                        'stop_loss_rate': stop_loss_rate, 'buy_price': buy_price,
                    })

                    conn.commit()
                    
                    if self._is_screen_output_allowed() and config.SCREEN_DEBUG_LEVEL == "DEBUG":
                        config.console.print(f"[dim green][DB][{threading.get_ident()}] 거래 내역 저장 완료 (ODNO: {odno})[/dim green]")
                    return True

                except sqlite3.OperationalError as e:
                    if "locked" in str(e) and attempt < 4:
                        time.sleep(0.5)
                        continue
                    if self._is_screen_output_allowed() and config.SCREEN_DEBUG_LEVEL != "OFF":
                        config.console.print(f"[red][DB] Insert Error: {e}[/red]")
                    self._note_write_failure("거래 기록", f"{type_str} {code} No.{odno}", e)
                    return False
                except Exception as e:
                    if self._is_screen_output_allowed() and config.SCREEN_DEBUG_LEVEL != "OFF":
                        config.console.print(f"[red][DB] Insert Error: {e}[/red]")
                    self._note_write_failure("거래 기록", f"{type_str} {code} No.{odno}", e)
                    return False
            return False

    def get_trades(self, limit=None, start_date=None, end_date=None, code=None, is_auto=False, is_sim=None, order_status=None, account=None, strict=False,
                   order_by_time=False):
        """거래 내역 조회

        order_by_time=True 면 **거래 시각** 최신순(같은 시각은 id 역순)으로 정렬·제한한다.
        기본(False)은 종전대로 기록 순서(id 역순)다 — 다른 호출부는 그 순서에 기대고 있다.
        [왜 · 2026-10-17] 보유분 복원은 과거 체결을 **지금** 적어 넣으므로 id 가 크다. id 순
         으로 보여 주면 4~5월 복원 기록이 10월 거래보다 위에 오고, LIMIT 50 이 진짜 최근
         거래를 밀어낸다(토스 모드 거래 히스토리 실측). 화면·엑셀은 시각 순이어야 한다.

        strict=True 면 조회 실패를 **올린다**. 기본값(False)은 종전대로 빈 목록이다 —
        화면·리포트는 빈 목록으로 흘러도 손해가 없지만, **게이트의 입력**으로 쓰는 곳은
        다르다. 빈 목록은 '오늘 판 종목이 없다'로 읽혀 재진입 방어가 통째로 열린다:
        체결강도 허들도, '손절가보다 비싸게 되사지 않는다'는 게이트도 함께 사라진다.
        그 게이트가 막으려던 것이 2026-08-05 실측의 손절·재매수 반복 루프
        (103.1% → 127.3% → 127.5% 로 스스로 세운 허들을 넘으며 왕복 스프레드만큼
        실현 손실이 누적)인데, 조회가 한 번 실패하면 정확히 그 상태로 돌아간다.
        """
        # 읽기 작업은 락 없이 수행 가능 (WAL 모드 덕분)
        try:
            conn = self._get_conn()
            cursor = conn.cursor()
            
            query = "SELECT * FROM trades WHERE 1=1"
            params = []
            
            if start_date:
                query += " AND time >= ?"
                params.append(f"{start_date} 00:00:00")
            if end_date:
                query += " AND time <= ?"
                params.append(f"{end_date} 23:59:59")
            if code:
                query += " AND (code LIKE ? OR name LIKE ?)"
                params.append(f"%{code}%")
                params.append(f"%{code}%")
            
            if is_auto:
                query += " AND type LIKE '%(AUTO)%'"
            
            if is_sim is not None:
                query += " AND is_sim = ?"
                params.append(1 if is_sim else 0)
            
            # [추가] 계좌 번호 필터링
            if account:
                query += " AND account = ?"
                params.append(account)
            
            # [추가] 주문 상태 필터링
            if order_status:
                query += " AND order_status = ?"
                params.append(order_status)
            
            query += " ORDER BY time DESC, id DESC" if order_by_time else " ORDER BY id DESC"
            
            if limit:
                query += " LIMIT ?"
                params.append(limit)
            
            cursor.execute(query, params)
            rows = cursor.fetchall()
            return [dict(row) for row in rows]
        except Exception as e:
            if self._is_screen_output_allowed() and config.SCREEN_DEBUG_LEVEL != "OFF":
                config.console.print(f"[red][DB] Select Error: {e}[/red]")
            _swallowed("get_trades", e)
            if strict:
                raise
            return []
            
    def delete_trade_by_id(self, trade_id):
        """특정 ID의 거래 내역을 삭제"""
        with self.lock:
            for attempt in range(5):
                try:
                    conn = self._get_conn()
                    cursor = conn.cursor()
                    cursor.execute("DELETE FROM trades WHERE id = ?", (trade_id,))
                    deleted = cursor.rowcount
                    conn.commit()
                    return deleted > 0
                except sqlite3.OperationalError as e:
                    if "locked" in str(e) and attempt < 4:
                        time.sleep(0.5)
                        continue
                    self._note_write_failure("거래내역 삭제", str(trade_id), e)
                    return False
                except Exception as e:
                    _swallowed("delete_trade_by_id", e)
                    return False
    
    def update_trade(self, odno, price=None, qty=None, profit_amt=None, profit_rate=None,
                     order_status=None, where_status=None, on_date=None, cost_amt=None):
        """주문번호(odno)를 기준으로 거래 내역 업데이트

        where_status: 지정하면 그 상태의 행만 갱신한다. 같은 odno로 '접수'와 '체결' 행이
          함께 존재하므로, 체결 수량 누적 갱신처럼 한쪽만 고쳐야 할 때 쓴다.
          (지정하지 않으면 종전대로 해당 odno의 모든 행을 갱신한다)

        [on_date · 2026-09-06] **주문번호는 당일 채번이라 그 값 하나로는 유일하지 않다**
         ([[odno-daily-reset]]). check_trade_exists 는 2026-09-04 에 날짜를 받았는데,
         같은 열쇠를 쓰는 이 **쓰기**는 그대로였다. 실측 — 두 달 전 '매도' 접수 행이 오늘
         체결 한 건에 통째로 덮였다:
             {'time': '2026-07-08 10:00:00', 'type': '매도', 'price': '99999',
              'qty': '3', 'profit_amt': 0, 'order_status': '체결'}
             → 그 날의 실현손익 -50,000 이 0 으로 사라진다.
         읽기의 오판은 다음 주기가 바로잡을 수 있지만 이 덮어쓰기는 **되돌릴 수 없고**,
         바로 아래 _requeue_journal_after_update 가 그 훼손된 과거 행을 웹 매매일지로
         다시 밀어 올린다. 그래서 이 쓰기는 **기본이 '오늘'이다** — 과거 날짜의 행을
         고치려는 호출만 그 날짜를 명시한다(해외 야간 체결은 ord_dt 가 어제일 수 있다).
        """
        #  None 은 '전체'가 아니라 '오늘'이다. 쓰기에서 범위를 넓히는 쪽으로 틀리면
        #  남의 날 기록이 사라지고, 좁히는 쪽으로 틀리면 갱신이 한 번 안 될 뿐이다.
        if on_date is None:
            on_date = datetime.now().strftime('%Y-%m-%d')
        with self.lock:
            for attempt in range(5):
                try:
                    conn = self._get_conn()
                    cursor = conn.cursor()
                    
                    updates = []
                    params = []
                    
                    if price is not None: updates.append("price = ?"); params.append(str(price))
                    if qty is not None: updates.append("qty = ?"); params.append(str(qty))
                    if profit_amt is not None: updates.append("profit_amt = ?"); params.append(profit_amt)
                    if cost_amt is not None: updates.append("cost_amt = ?"); params.append(float(cost_amt))
                    if profit_rate is not None: updates.append("profit_rate = ?"); params.append(profit_rate)
                    if order_status is not None: updates.append("order_status = ?"); params.append(order_status)
                    
                    if updates:
                        params.append(odno)
                        where = "odno = ?"
                        if on_date:
                            where += " AND substr(time, 1, 10) = ?"
                            params.append(on_date)
                        if where_status is not None:
                            where += " AND order_status = ?"
                            params.append(where_status)
                        cursor.execute(f"UPDATE trades SET {', '.join(updates)} WHERE {where}", params)

                        # 체결 내용이 바뀌었으면 매매일지 대기열의 스냅샷도 같이 고친다.
                        #  같은 트랜잭션에서 해야 '로컬은 고쳐졌는데 큐엔 옛 값'인 틈이 없다.
                        if any(v is not None for v in (price, qty, profit_amt, profit_rate)):
                            self._requeue_journal_after_update(cursor, odno, where_status, on_date)

                        conn.commit()
                    break
                except sqlite3.OperationalError as e:
                    if "locked" in str(e) and attempt < 4:
                        time.sleep(0.5)
                        continue
                    #  [Fix 2026-09-06] 종전에는 화면에 한 줄 찍는 것이 전부였다. 헤드리스
                    #   운영(라즈베리파이)에서는 보는 사람이 없고 로그 파일에도 남지 않아,
                    #   체결 수량·실현손익 갱신이 통째로 유실돼도 사후 추적이 불가능했다.
                    #   실제로 이 침묵이 개발 중 한 번 물었다 — 내부 호출이 TypeError 를
                    #   내는 바람에 UPDATE 가 커밋 전에 끊겼는데 아무 흔적도 없었다.
                    self._note_write_failure("거래내역 갱신", str(odno), e)
                    break
                except Exception as e:
                    self._note_write_failure("거래내역 갱신", str(odno), e)
                    break
    
    def check_trade_exists(self, odno, order_status, on_date=None):
        """특정 주문번호와 상태를 가진 거래 내역 존재 여부 확인.

        [on_date · 2026-09-04] 증권사 주문번호(odno)는 **당일 채번**이라 매일 0부터 다시
         올라간다(사용자 실거래 기록 실측: 날짜순으로 정렬해도 번호가 19번 중 7번 작아지고,
         하루 안에서는 단조 증가한다). 즉 odno 하나만으로는 유일하지 않다. 오늘 체결을
         '이미 있음'으로 오판하면 **그 체결이 DB에 영영 안 남는다** — 실현손익·보유일수·
         재진입 허들·매매일지가 전부 어긋난다.
         'YYYY-MM-DD' 를 주면 그날 것만 본다. None(기본)은 종전대로 전체 이력을 본다 —
         과거를 채워 넣는 경로(holdings_backfill)는 날짜를 좁히면 안 되기 때문이다.
        """
        try:
            conn = self._get_conn()
            cursor = conn.cursor()
            if on_date:
                cursor.execute(
                    "SELECT count(*) FROM trades WHERE odno = ? AND order_status = ? "
                    "AND substr(time, 1, 10) = ?", (odno, order_status, on_date))
            else:
                cursor.execute("SELECT count(*) FROM trades WHERE odno = ? AND order_status = ?", (odno, order_status))
            cnt = cursor.fetchone()[0]
            
            if self._is_screen_output_allowed() and config.SCREEN_DEBUG_LEVEL == "DEBUG" and cnt > 0:
                config.console.print(f"[dim yellow][DB] check_trade_exists: {odno} ({order_status}) -> 존재함[/dim yellow]")
            return cnt > 0
        except Exception as e:
            #  [Fix 2026-09-06] False 는 '없다'로 읽혀 같은 체결을 한 번 더 INSERT 한다
            #   — 실현손익 이중 계상·매매일지 중복 전송이고, 되돌릴 방법이 없다.
            #   호출부는 전부 주기적으로 같은 내역을 다시 훑으므로, 모르면 이번 주기를
            #   건너뛰고 다음에 다시 보는 편이 옳다([[unknown-vs-empty]]).
            _swallowed("check_trade_exists", e)
            raise
            
    def get_original_order_type(self, odno, on_date=None):
        """주문번호로 원 주문(접수 상태)의 유형 조회.

        [주의] 현재 **운영 코드에서 부르는 곳이 없다**(테스트만 쓴다). get_trade_by_odno
         가 같은 행을 통째로 돌려주므로 그쪽이 정본이다. 남겨 두되 날짜 범위는 같이
         받는다 — 당일 채번 문제를 모르는 채 되살아나면 그 순간 같은 사고가 난다.
        """
        try:
            conn = self._get_conn()
            cursor = conn.cursor()
            # [수정] 원본 주문 조회 시 '접수'뿐만 아니라 '정정', '취소' 상태도 조회 허용
            q = ("SELECT type FROM trades WHERE odno = ? "
                 "AND order_status IN ('접수', '정정', '취소')")
            params = [odno]
            if on_date:
                q += " AND substr(time, 1, 10) = ?"
                params.append(on_date)
            cursor.execute(q + " ORDER BY id DESC LIMIT 1", params)
            row = cursor.fetchone()
            return row[0] if row else None
        except Exception as e:
            _swallowed("get_original_order_type", e)
            return None

    def get_trade_by_odno(self, odno, on_date=None):
        """주문번호로 원 주문(접수) 내역 조회.

        [on_date · 2026-09-06] 주문번호는 **당일 채번**이라 이 값 하나로는 유일하지 않다
         ([[odno-daily-reset]]). 날짜를 주지 않으면 전체 이력에서 가장 최근 행을 집어
         오는데, 오늘 그 번호의 접수 행이 없는 경우(= 앱/HTS 외부 주문)에는 **몇 달 전
         같은 번호의 주문**이 잡힌다. 호출부는 그것을 '원 주문'으로 믿고 type·profit_amt·
         score·stop_loss_rate 를 물려주므로, 오늘 낸 매수가 두 달 전 매도의 손익을 달고
         원장에 남는다(실측: 2026-07-08 '매도' 행이 오늘 체결의 원 주문으로 잡혔다).

         체결 대사처럼 '오늘 것'을 찾는 경로는 반드시 날짜를 준다. 과거를 채워 넣는
         경로(holdings_backfill)도 그 체결 자신의 주문일(odno_scope_date)을 준다
         [2026-10-17]. None(전체 이력)은 주문번호가 전역 유일한 토스뿐이다.
        """
        try:
            conn = self._get_conn()
            cursor = conn.cursor()
            # [수정] 정정 주문에 의해 새로 생성된 odno도 찾을 수 있도록 상태 범위 확장
            q = ("SELECT * FROM trades WHERE odno = ? "
                 "AND order_status IN ('접수', '정정', '취소')")
            params = [odno]
            if on_date:
                q += " AND substr(time, 1, 10) = ?"
                params.append(on_date)
            cursor.execute(q + " ORDER BY id DESC LIMIT 1", params)
            row = cursor.fetchone()
            return dict(row) if row else None
        except Exception as e:
            _swallowed("get_trade_by_odno", e)
            return None

    def get_cancel_record_by_org_odno(self, odno, on_date=None):
        """원주문번호(org_odno)로 가장 최근 취소 이력 1건 조회 (외부/사후 취소 중복 판별용)

        [on_date · 2026-09-06] org_odno 도 당일 채번이다([[odno-daily-reset]]). 날짜가
        없으면 **몇 달 전 취소 이력**이 오늘 취소의 짝으로 잡히고, 호출부는 그것을
        "우리가 낸 취소"로 읽어 외부 취소 알림을 **삼킨다** — 누군가 휴대폰으로 우리
        주문을 취소해도 운영자가 끝내 모른다. 조회 실패(예외)와 방향이 반대인 오답이다.

        **조회 실패는 올린다.** 이력 없음(None)과 갈라야 한다 — 유일한 호출부
        (ConclusionMonitor)는 None 을 "우리가 낸 취소가 아니다"로 읽어 운영자에게
        '앱(MTS)/HTS 외부 취소' 알림을 보내고 매매 원장에 `취소(외부)` 행을 하나 더
        남긴다. 조회가 잠깐 실패했을 뿐인데 **사람이 하지 않은 일을 했다고 알리고**
        같은 취소가 원장에 두 번 남는다([[unknown-vs-empty]]).
        """
        try:
            conn = self._get_conn()
            cursor = conn.cursor()
            q = ("SELECT id, reason FROM trades WHERE org_odno = ? "
                 "AND order_status IN ('취소', '취소(추정)')")
            params = [odno]
            if on_date:
                q += " AND substr(time, 1, 10) = ?"
                params.append(on_date)
            cursor.execute(q + " ORDER BY id DESC LIMIT 1", params)
            row = cursor.fetchone()
            return dict(row) if row else None
        except Exception as e:
            _swallowed("get_cancel_record_by_org_odno", e)
            raise

    def get_reserved_order_by_odno(self, odno, on_date=None):
        """주문번호(odno)로 발동된 예약 주문 1건 조회.

        [on_date · 2026-09-06] 예약 주문 행은 발동한 **뒤에도 남는다**. 주문번호는 당일
         채번이므로([[odno-daily-reset]]) 날짜를 주지 않으면 몇 주 전 TRIGGERED 행이
         오늘 체결의 '예약 주문'으로 잡힌다 — 호출부는 그것으로 체결 사유·조건을
         라벨링하므로 원장에 남는 이유가 통째로 남의 것이 된다.
         발동일(triggered_at)로 가른다. created_at 으로는 가를 수 없다 — 지난주에 걸어
         둔 예약이 오늘 발동할 수 있다.

        [옛 행] triggered_at 이 비어 있는 행(이 컬럼이 생기기 전 발동분)은 날짜를
         물으면 걸리지 않는다. 그 편이 옳다 — 날짜를 모르는 행을 오늘 것으로 볼 근거가
         없고, 여기서 못 찾으면 호출부는 '예약 주문이 아니다'로 읽어 라벨만 덜 붙인다.
        """
        try:
            conn = self._get_conn()
            cursor = conn.cursor()
            q = "SELECT * FROM reserved_orders WHERE odno = ?"
            params = [str(odno)]
            if on_date:
                q += " AND substr(triggered_at, 1, 10) = ?"
                params.append(on_date)
            cursor.execute(q, params)
            row = cursor.fetchone()
            return dict(row) if row else None
        except Exception as e:
            _swallowed("get_reserved_order_by_odno", e)
            return None

    def get_buy_trades_for_current_holding(self, code):
        """
        현재 보유 수량에 해당하는 매수 거래 내역들을 조회합니다.
        (마지막 매도 이후의 모든 매수 내역)
        """
        try:
            conn = self._get_conn()
            cursor = conn.cursor()
            
            # 1. 해당 종목의 마지막 매도 시점 조회
            cursor.execute("SELECT time FROM trades WHERE code = ? AND (type LIKE '%sell%' OR type LIKE '%매도%') ORDER BY id DESC LIMIT 1", (code,))
            last_sell_time = cursor.fetchone()
            
            # 2. 마지막 매도 이후의 모든 매수 내역 조회
            query = "SELECT * FROM trades WHERE code = ? AND (type LIKE '%buy%' OR type LIKE '%매수%')"
            params = [code]
            
            if last_sell_time:
                query += " AND time > ?"
                params.append(last_sell_time['time'])
            
            cursor.execute(query, params)
            rows = cursor.fetchall()
            return [dict(row) for row in rows]
        except Exception as e:
            _swallowed("get_buy_trades_for_current_holding", e)
            return []

    @staticmethod
    def _account_clause(account):
        """계좌 필터 SQL 조각과 인자. account 가 없으면 무동작(전체 조회).

        [왜 필요한가] trades 는 모든 모드·계좌가 한 파일을 공유한다(토스·한투 실전이
        같은 테이블에 쌓인다). 계좌로 거르지 않으면 같은 종목을 두 계좌에서 들고 있을 때
        **남의 계좌 매수 기록**으로 손절선(수량가중평균)·오픈 리스크·진입일이 계산된다.
        """
        if not account:
            return "", []
        return " AND (account = ? OR account IS NULL OR account = '')", [account]

    def get_buy_trades_for_current_holdings(self, codes, account=None):
        """[배치] 여러 종목의 현재 보유분 매수 내역을 일괄 조회합니다. {code: [trades]}

        get_buy_trades_for_current_holding과 동일한 결과를 종목 수와 무관하게
        쿼리 2회로 반환한다 (자동매매 매도 분석 주기의 DB I/O 절감).

        account: 지정하면 그 계좌의 기록만 본다(계좌를 섞으면 손절선·진입일이 남의
                 포지션 기록으로 계산된다). 계좌가 비어 있는 옛 행은 함께 포함한다 —
                 이 컬럼이 생기기 전 기록을 잃지 않기 위해서다. None이면 전체(종전 동작).
        """
        codes = [c for c in dict.fromkeys(codes or []) if c]
        result = {c: [] for c in codes}
        if not codes: return result
        try:
            conn = self._get_conn()
            cursor = conn.cursor()
            ph = ",".join("?" * len(codes))
            acc_sql, acc_args = self._account_clause(account)

            # 1. 종목별 마지막 매도 시각 일괄 조회
            cursor.execute(f"""
                SELECT code, time FROM trades
                WHERE id IN (
                    SELECT MAX(id) FROM trades
                    WHERE code IN ({ph}) AND (type LIKE '%sell%' OR type LIKE '%매도%'){acc_sql}
                    GROUP BY code
                )""", codes + acc_args)
            last_sell = {row['code']: row['time'] for row in cursor.fetchall()}

            # 2. 매수 내역 일괄 조회 후 종목별 '마지막 매도 이후' 필터링
            cursor.execute(f"SELECT * FROM trades WHERE code IN ({ph}) AND (type LIKE '%buy%' OR type LIKE '%매수%'){acc_sql}", codes + acc_args)
            for row in cursor.fetchall():
                t = dict(row)
                ls = last_sell.get(t['code'])
                if ls is not None and not (t.get('time') and t['time'] > ls):
                    continue
                result[t['code']].append(t)
            return result
        except Exception as e:
            #  [Fix 2026-09-06] 종전에는 `{code: []}` 를 그대로 돌려줬다 — 호출부는 그것을
            #   "이 종목들은 **매수 기록이 전혀 없다**"로 읽는다. 그 기록이 손절선의
            #   근거이므로, 조회가 잠깐 실패한 것만으로 판정 기준이 통째로 바뀐다
            #   (실측: 진입 시 기록된 -3.2% → 전역 고정 -7.0%, 손절폭 2.19배).
            #   포지션 크기는 진입 시점 손절폭을 전제로 정해졌다 — 사후에 넓히면 실제
            #   손실이 사이징이 가정한 상한을 넘는다(build_sell_thresholds 독스트링).
            #   올리지는 않는다: 여기서 던지면 그 주기의 **매도 검사 전체**가 멈춰
            #   손절·트레일링이 무감시가 된다. 모른다고 답하고 흔적을 남긴다.
            _swallowed("get_buy_trades_for_current_holdings", e)
            return None

    def get_position_entry_dates(self, codes, account=None):
        """[배치] 현재 보유 포지션의 진입일을 일괄 조회합니다. {code: 'YYYY-MM-DD'}

        get_position_entry_info의 진입일만 추린 편의 함수.
        """
        return {c: v['date'] for c, v in self.get_position_entry_info(codes, account).items() if v.get('date')}

    def get_position_entry_info(self, codes, account=None):
        """[배치] 진입일과 재생 결과 수량을 함께 돌려줍니다.
        {code: {'date': 'YYYY-MM-DD'|None, 'qty': int}}

        진입일 = 누적 보유수량이 0에서 1 이상으로 바뀐 '마지막' 시점.
        부분 매도(반익절)는 포지션을 끊지 않으므로 '마지막 매도 이후 첫 매수'로는 진입일을
        구할 수 없고, 분할 매수·피라미딩의 '최근 매수'를 쓰면 1주만 더 담아도 보유일수가
        0으로 리셋된다. 그래서 체결 내역을 시간순으로 재생해 수량 흐름으로 판정한다.

        trades에는 접수·정정·취소 행이 섞여 있어 체결(order_status='체결') 행만 집계한다.

        [중요] qty(재생 수량)를 함께 주는 이유 — 이 DB는 증권사 이력의 부분 사본이다.
        시스템을 쓰기 전부터 들고 있던 포지션은 첫 기록이 '0 → 1 이상'처럼 보여 진입일이
        DB 최초 기록일로 굳는다(실측: 228주 보유인데 DB엔 2주만 기록 → 진입일 오판).
        호출부가 재생 수량과 실제 잔고 수량을 비교해 이력 절단을 판별할 수 있게 한다.
        """
        codes = [c for c in dict.fromkeys(codes or []) if c]
        if not codes:
            return {}

        result = {}
        try:
            conn = self._get_conn()
            cursor = conn.cursor()
            ph = ",".join("?" * len(codes))
            acc_sql, acc_args = self._account_clause(account)
            cursor.execute(f"""
                SELECT code, time, type, qty FROM trades
                WHERE code IN ({ph}) AND order_status = '체결'{acc_sql}
                ORDER BY code, time ASC""", codes + acc_args)

            running = {}
            for row in cursor.fetchall():
                t = dict(row)
                code = t['code']
                type_str = str(t.get('type') or '')
                # [Fix] 정정 주문의 '체결' 행은 진짜 체결이다(접수 → 정정 → 체결로 기록된다).
                #  종전에는 이 행까지 버려서 정정된 매도가 수량 흐름에서 빠졌고, 전량 청산한
                #  포지션이 계속 보유 중으로 남아 진입일이 옛 날짜로 굳었다.
                #  order_status='체결'로 이미 걸렀으므로 취소 행만 방어적으로 제외한다.
                if '취소' in type_str:
                    continue

                try:
                    qty = int(float(t.get('qty') or 0))
                except (TypeError, ValueError):
                    continue
                if qty <= 0:
                    continue

                is_buy = ('매수' in type_str) or ('buy' in type_str.lower())
                is_sell = ('매도' in type_str) or ('sell' in type_str.lower())
                if not (is_buy or is_sell):
                    continue

                prev = running.get(code, 0)
                if is_buy:
                    if prev <= 0:
                        # 수량이 0에서 양수로 바뀌는 순간 = 이번 포지션의 진입
                        result[code] = str(t.get('time') or '')[:10] or None
                    running[code] = prev + qty
                else:
                    running[code] = max(0, prev - qty)
                    if running[code] == 0:
                        result.pop(code, None)   # 전량 청산 — 다음 매수가 새 진입

            return {c: {'date': result.get(c), 'qty': q}
                    for c, q in running.items() if q > 0}
        except Exception as e:
            #  진입일은 시간청산(TIME_STOP_DAYS)과 TS 앵커 복원의 근거다. 빈 dict 는
            #  호출부에서 '보유일수 0일(오늘 매수)'이 되어 시간청산이 통째로 멈춘다.
            _swallowed("get_position_entry_info", e)
            return {}

    def get_latest_buy_trades(self, codes, account=None):
        """[배치] 여러 종목의 최근 매수 내역을 일괄 조회합니다. {code: trade|None 미포함}

        get_latest_buy_trade의 3단계 우선순위(ATR 손절률 보존 원본 → 접수 원본 → 체결확인 더미)를
        동일하게 적용하되 쿼리 1회로 처리한다.

        account: 지정하면 그 계좌의 기록만 본다(계좌를 섞으면 손절선·진입일이 남의
                 포지션 기록으로 계산된다). 계좌가 비어 있는 옛 행은 함께 포함한다 —
                 이 컬럼이 생기기 전 기록을 잃지 않기 위해서다. None이면 전체(종전 동작).
        """
        codes = [c for c in dict.fromkeys(codes or []) if c]
        result = {}
        if not codes: return result
        try:
            conn = self._get_conn()
            cursor = conn.cursor()
            ph = ",".join("?" * len(codes))
            acc_sql, acc_args = self._account_clause(account)
            cursor.execute(f"SELECT * FROM trades WHERE code IN ({ph}) AND (type LIKE '%buy%' OR type LIKE '%매수%'){acc_sql} ORDER BY id DESC", codes + acc_args)

            tiers = {}  # code -> [원본(ATR), 원본, 아무거나] 각 티어별 최신(id 최대) 1건
            for row in cursor.fetchall():
                t = dict(row)
                code = t['code']
                slot = tiers.setdefault(code, [None, None, None])
                if slot[0] is not None:
                    continue  # 최우선 티어가 찼으면 이후 행은 모두 더 오래된 것
                reason = t.get('reason')
                is_origin = (reason is None or not str(reason).startswith('체결 확인'))
                try:
                    has_sl = float(t.get('stop_loss_rate') or 0.0) != 0.0
                except (TypeError, ValueError):
                    has_sl = False
                if is_origin and has_sl and slot[0] is None: slot[0] = t
                if is_origin and slot[1] is None: slot[1] = t
                if slot[2] is None: slot[2] = t

            for code, slot in tiers.items():
                picked = slot[0] or slot[1] or slot[2]
                if picked: result[code] = picked
            return result
        except Exception as e:
            #  빈 dict 는 '최근 매수 기록 없음'으로 읽혀 진입일 복원(resolve_entry_date)과
            #  트레일링 앵커 복원의 근거가 사라진다. 흔적을 남긴다.
            _swallowed("get_latest_buy_trades", e)
            return None

    def get_latest_buy_trade(self, code):
        """특정 종목의 가장 최근 매수 내역 조회 (ATR 손절률 확인용)"""
        try:
            conn = self._get_conn()
            cursor = conn.cursor()
            # [수정] ATR 손절률이 누락되지 않은 원본 매수 내역을 우선 조회합니다. (체결 확인용 더미 레코드 제외)
            cursor.execute("SELECT * FROM trades WHERE code = ? AND (type LIKE '%buy%' OR type LIKE '%매수%') AND stop_loss_rate != 0.0 AND (reason IS NULL OR reason NOT LIKE '체결 확인%') ORDER BY id DESC LIMIT 1", (code,))
            row = cursor.fetchone()
            
            # 만약 0이 아닌 내역이 없다면(고정 손절 등), 기본 최신 매수 내역을 조회합니다.
            if not row:
                cursor.execute("SELECT * FROM trades WHERE code = ? AND (type LIKE '%buy%' OR type LIKE '%매수%') AND (reason IS NULL OR reason NOT LIKE '체결 확인%') ORDER BY id DESC LIMIT 1", (code,))
                row = cursor.fetchone()

            # [추가] 그래도 없으면, '접수' 원본 없이 '체결 확인' 레코드만 존재하는 경우
            #        (수동/외부 매수 등)이므로 체결 확인 더미라도 조회하여
            #        매수 시각(holding_days)·사유를 확보합니다. (시간청산 등 정상 동작 보장)
            if not row:
                cursor.execute("SELECT * FROM trades WHERE code = ? AND (type LIKE '%buy%' OR type LIKE '%매수%') ORDER BY id DESC LIMIT 1", (code,))
                row = cursor.fetchone()

            return dict(row) if row else None
        except Exception as e:
            _swallowed("get_latest_buy_trade", e)
            return None
            
    def update_highest_price(self, code, price):
        """트레일링 스탑용 최고가 갱신. 성공 여부를 돌려준다.

        [왜 반환값이 필요한가] 실패해도 호출부는 인메모리 캐시를 갱신하고 넘어간다.
        그래서 그 세션 동안은 정상으로 보이고, **재기동해야 소실이 드러난다** —
        그 시점엔 최고가가 옛 값이라 트레일링 청산선이 통째로 어긋나 있다.
        """
        with self.lock:
            for attempt in range(5):
                try:
                    if self._is_screen_output_allowed() and config.SCREEN_DEBUG_LEVEL == "DEBUG":
                        config.console.print(f"[dim cyan][DB][{threading.get_ident()}] update_highest_price 요청 ({attempt+1}/5): {code} {price}[/dim cyan]")

                    conn = self._get_conn()
                    cursor = conn.cursor()
                    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    
                    # UPSERT 구문 사용 (SQLite 3.24+)
                    cursor.execute('''
                        INSERT INTO trailing_stops (code, highest_price, update_time)
                        VALUES (?, ?, ?)
                        ON CONFLICT(code) DO UPDATE SET
                        highest_price = excluded.highest_price,
                        update_time = excluded.update_time
                        WHERE excluded.highest_price > trailing_stops.highest_price
                    ''', (code, price, now_str))
                    
                    conn.commit()
                    return True
                except sqlite3.OperationalError as e:
                    if "locked" in str(e) and attempt < 4:
                        time.sleep(0.5)
                        continue
                    if self._is_screen_output_allowed() and config.SCREEN_DEBUG_LEVEL != "OFF":
                        config.console.print(f"[red][DB] Trailing Stop Update Error: {e}[/red]")
                    self._note_write_failure("트레일링 최고가", f"{code} {price}", e)
                    return False
                except Exception as e:
                    if self._is_screen_output_allowed() and config.SCREEN_DEBUG_LEVEL != "OFF":
                        config.console.print(f"[red][DB] Trailing Stop Update Error: {e}[/red]")
                    self._note_write_failure("트레일링 최고가", f"{code} {price}", e)
                    return False
            return False

    def get_highest_price(self, code):
        """종목의 기록된 트레일링 앵커(최고가). 기록이 없으면 None.

        **조회 실패는 올린다.** 기록 없음(None)과 갈라야 한다 — 호출부는 None 을 0.0 으로
        접고, 앵커가 0 이면 트레일링 스탑 판정이 통째로 건너뛰어진다(주청산 수단이다).
        게다가 trader._cached_anchor 는 그 0.0 을 **세션 캐시에 굳혀** DB 가 회복돼도
        그대로 남았다([[unknown-vs-empty]] · '실패를 캐시에 굳힌다').
        """
        try:
            conn = self._get_conn()
            cursor = conn.cursor()
            cursor.execute("SELECT highest_price FROM trailing_stops WHERE code = ?", (code,))
            row = cursor.fetchone()
            return row[0] if row else None
        except Exception as e:
            _swallowed("get_highest_price", e)
            raise

    def get_position_ref(self, code):
        """코퍼레이트 액션 판정용 기준값 조회 → (평단, 매입금액). 기록이 없으면 (0.0, 0.0).

        **조회 실패는 올린다.** (0,0)은 detect_corporate_action 에서 "기준이 없다
        (최초 관측) — 이번 주기는 기록만 한다"로 읽히고, 그 '기록'이 기준값을 **조정 후
        값으로 덮는다**. 그 순간부터 다음 주기의 배율은 영원히 1.0 이라 분할을 다시는
        감지하지 못하고, 앵커는 분할 전 값으로 남아 트레일링이 즉시 발동해 시장가
        강제 청산이 난다 — 이 판정이 존재하는 이유가 바로 그 사고다.
        (같은 위험을 rescale 실패 쪽에서는 이미 막아 뒀다: `if rescale_failed: pass`.)
        """
        try:
            conn = self._get_conn()
            cursor = conn.cursor()
            cursor.execute("SELECT ref_avg_price, ref_pchs_amt FROM trailing_stops WHERE code = ?",
                           (code,))
            row = cursor.fetchone()
            return (float(row[0] or 0.0), float(row[1] or 0.0)) if row else (0.0, 0.0)
        except Exception as e:
            _swallowed("get_position_ref", e)
            raise

    def update_position_ref(self, code, avg_price, pchs_amt):
        """코퍼레이트 액션 판정용 기준값 갱신.

        최고가와 달리 **단조 조건이 없다** — 평단은 매수로 오르고 매도·분할로 내리므로
        직전 주기 값을 그대로 덮어써야 다음 주기의 비교 기준이 된다.
        """
        with self.lock:
            for attempt in range(5):
                try:
                    conn = self._get_conn()
                    cursor = conn.cursor()
                    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    cursor.execute('''
                        INSERT INTO trailing_stops (code, highest_price, update_time,
                                                    ref_avg_price, ref_pchs_amt)
                        VALUES (?, 0.0, ?, ?, ?)
                        ON CONFLICT(code) DO UPDATE SET
                        ref_avg_price = excluded.ref_avg_price,
                        ref_pchs_amt = excluded.ref_pchs_amt
                    ''', (code, now_str, float(avg_price), float(pchs_amt)))
                    conn.commit()
                    return True
                except sqlite3.OperationalError as e:
                    if "locked" in str(e) and attempt < 4:
                        time.sleep(0.5)
                        continue
                    self._note_write_failure("권리조정 기준값", f"{code} {avg_price}", e)
                    return False
                except Exception as e:
                    self._note_write_failure("권리조정 기준값", f"{code} {avg_price}", e)
                    return False
            return False

    def rescale_highest_price(self, code, ratio):
        """분할·무상증자 비율만큼 최고가를 재조정한다.

        update_highest_price는 '더 높을 때만' 반영하는 단조 갱신이라 하향이 불가능하다.
        분할은 정확히 그 하향이 필요한 유일한 경우이므로 별도 경로를 둔다.
        """
        if not ratio or ratio <= 0:
            return None
        with self.lock:
            for attempt in range(5):
                try:
                    conn = self._get_conn()
                    cursor = conn.cursor()
                    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    cursor.execute("SELECT highest_price FROM trailing_stops WHERE code = ?", (code,))
                    row = cursor.fetchone()
                    if not row or not row[0]:
                        return None
                    new_price = float(row[0]) * float(ratio)
                    cursor.execute(
                        "UPDATE trailing_stops SET highest_price = ?, update_time = ? WHERE code = ?",
                        (new_price, now_str, code))
                    conn.commit()
                    return new_price
                except sqlite3.OperationalError as e:
                    if "locked" in str(e) and attempt < 4:
                        time.sleep(0.5)
                        continue
                    #  [Fix 2026-09-05] 잠금 소진이 가장 흔한 실패인데 이 갈래만 조용했다.
                    #   이 값이 안 바뀌면 분할 전 최고가가 그대로 남아 트레일링이 즉시
                    #   발동한다 — 같은 표의 update_highest_price 와 같게 기록한다.
                    self._note_write_failure("권리조정 최고가 환산", f"{code} ×{ratio}", e)
                    return None
                except Exception as e:
                    self._note_write_failure("권리조정 최고가 환산", f"{code} ×{ratio}", e)
                    return None

    def get_all_trailing_stops(self, strict=False):
        """전 종목 트레일링 앵커. **strict=True 면 조회 실패를 올린다.**

        빈 dict 는 '앵커가 하나도 없다'로 읽혀 트레일링 스탑이 통째로 무장 해제된다 —
        고점을 모르면 발동할 수 없다. 이 파일 머리의 경고가 지목한 조합 중 하나다.
        """
        """모든 종목의 트레일링 스탑 기준가 조회 (시스템 시작 시 캐시 로드용)"""
        try:
            conn = self._get_conn()
            cursor = conn.cursor()
            cursor.execute("SELECT code, highest_price FROM trailing_stops")
            return {row[0]: row[1] for row in cursor.fetchall()}
        except Exception as e:
            _swallowed("get_all_trailing_stops", e)
            if strict:
                raise
            return {}

    def delete_trailing_stop(self, code):
        """매도 후 트레일링 스탑 정보 삭제. **성공 여부를 돌려준다.**

        [왜 반환값이 필요한가 · 2026-09-06] 같은 행을 **쓰는** update_highest_price 는
         처음부터 bool 을 돌려주고 그 사유까지 적어 뒀다 — "재기동해야 소실이 드러난다".
         지우는 이쪽은 그러지 않았는데, 실패의 대가는 오히려 더 크다.
         신규 매수 직전에 이것이 도는 이유는 **새 포지션이 이전 포지션의 고점을 물려받지
         않게** 하려는 것이다. 조용히 실패하면 그 세션은 멀쩡하고(메모리 캐시는 pop 된다)
         **재기동해야** 드러난다 — get_all_trailing_stops 가 옛 고점을 싣고 오고,
         update_highest_price 는 단조 증가라 그 값이 내려오지 않으며, 샹들리에 TS 가
         '고점 대비 폭락'으로 읽어 즉시 시장가 청산을 때린다.
         (행이 원래 없었으면 지울 것이 없는 것이지 실패가 아니다 — True 다.)
        """
        with self.lock:
            for attempt in range(5):
                try:
                    conn = self._get_conn()
                    cursor = conn.cursor()
                    cursor.execute("DELETE FROM trailing_stops WHERE code = ?", (code,))
                    conn.commit()
                    return True
                except sqlite3.OperationalError as e:
                    if "locked" in str(e) and attempt < 4:
                        time.sleep(0.5)
                        continue
                    logger.error(f"[DB] {code} 트레일링 앵커 삭제 실패 — 옛 고점이 남습니다"
                                 f"(재기동하면 새 포지션이 그 고점을 물려받아 즉시 청산될 수 "
                                 f"있습니다): {type(e).__name__}: {e}")
                    return False
                except Exception as e:
                    logger.error(f"[DB] {code} 트레일링 앵커 삭제 실패 — 옛 고점이 남습니다"
                                 f"(재기동하면 새 포지션이 그 고점을 물려받아 즉시 청산될 수 "
                                 f"있습니다): {type(e).__name__}: {e}")
                    return False
            return False

    def insert_half_tp(self, code):
        """반익절 상태 저장. **성공 여부를 돌려준다.**

        실패해도 그 세션은 메모리 캐시(half_tp_cache)로 정상 동작하므로 아무도 모른다 —
        **재기동해야 드러난다.** 그때는 '반익절한 적 없음'으로 읽혀 같은 포지션을 또
        반쪽 판다(update_highest_price 와 같은 사유·같은 규약).
        """
        with self.lock:
            for attempt in range(5):
                try:
                    conn = self._get_conn()
                    cursor = conn.cursor()
                    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    cursor.execute('''
                        INSERT OR REPLACE INTO half_tp_status (code, update_time)
                        VALUES (?, ?)
                    ''', (code, now_str))
                    conn.commit()
                    return True
                except sqlite3.OperationalError as e:
                    if attempt < 4:
                        time.sleep(0.5)
                        continue
                    logger.error(f"[DB] {code} 반익절 기록 저장 실패 — 재기동하면 "
                                 f"'반익절한 적 없음'으로 읽혀 같은 포지션을 또 반쪽 팝니다: {e}")
                    return False
                except Exception as e:
                    logger.error(f"[DB] {code} 반익절 기록 저장 실패 — 재기동하면 "
                                 f"'반익절한 적 없음'으로 읽혀 같은 포지션을 또 반쪽 팝니다: {e}")
                    return False
            return False

    def delete_half_tp(self, code):
        """반익절 상태 삭제. **성공 여부를 돌려준다.**

        실패하면 신규 진입한 포지션이 '이미 반익절함'으로 남아 반익절·익절 분기가
        통째로 건너뛰어진다(analyze_sell 의 already_half_sold 체인).
        (행이 원래 없었으면 실패가 아니다 — True 다.)
        """
        with self.lock:
            for attempt in range(5):
                try:
                    conn = self._get_conn()
                    cursor = conn.cursor()
                    cursor.execute("DELETE FROM half_tp_status WHERE code = ?", (code,))
                    conn.commit()
                    return True
                except sqlite3.OperationalError as e:
                    if attempt < 4:
                        time.sleep(0.5)
                        continue
                    logger.error(f"[DB] {code} 반익절 기록 삭제 실패: {e}")
                    return False
                except Exception as e:
                    logger.error(f"[DB] {code} 반익절 기록 삭제 실패: {e}")
                    return False
            return False

    def get_all_half_tp(self):
        """모든 반익절 상태 종목 조회 (시스템 시작 시 캐시 로드용)"""
        try:
            conn = self._get_conn()
            cursor = conn.cursor()
            cursor.execute("SELECT code FROM half_tp_status")
            return set(row[0] for row in cursor.fetchall())
        except Exception as e:
            #  빈 집합은 '아무도 반익절 안 했다'로 읽혀 이미 반익절한 종목을 또 판다.
            #  [Fix 2026-09-06] 그래서 실패를 올린다 — 호출부가 '못 읽음'을 알아야
            #  '없음'과 다르게 다룰 수 있다([[unknown-vs-empty]]).
            _swallowed("get_all_half_tp", e)
            raise

    def is_disclosure_notified(self, rcept_no):
        """공시 접수번호가 이미 알림 발송됐는지 확인"""
        try:
            conn = self._get_conn()
            cursor = conn.cursor()
            cursor.execute("SELECT 1 FROM notified_disclosures WHERE rcept_no = ?", (rcept_no,))
            return cursor.fetchone() is not None
        except Exception as e:
            _swallowed("is_disclosure_notified", e)
            return False

    def mark_disclosure_notified(self, rcept_no):
        """공시 접수번호를 알림 발송됨으로 기록"""
        with self.lock:
            for attempt in range(5):
                try:
                    conn = self._get_conn()
                    cursor = conn.cursor()
                    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    cursor.execute("INSERT OR REPLACE INTO notified_disclosures (rcept_no, notified_at) VALUES (?, ?)", (rcept_no, now_str))
                    conn.commit()
                    return True
                except sqlite3.OperationalError as e:
                    if attempt < 4:
                        time.sleep(0.5)
                        continue
                    logger.warning(f"[DB] 공시 {rcept_no} 발송 기록 실패 — 같은 공시가 "
                                   f"다시 알림될 수 있습니다: {e}")
                    return False
                except Exception as e:
                    logger.warning(f"[DB] 공시 {rcept_no} 발송 기록 실패 — 같은 공시가 "
                                   f"다시 알림될 수 있습니다: {e}")
                    return False
            return False

    def save_stock_strategy(self, code, name, strategy):
        """종목별 매매 전략 저장"""
        with self.lock:
            conn = self._get_conn()
            cursor = conn.cursor()
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            memo = strategy.get('memo', '')
            weights = strategy.get('weights')
            weights_json = json.dumps(weights) if weights else None
            buy_vol_strength = strategy.get('buy_vol_strength', 100.0)
            
            invest_ratio = strategy.get('invest_ratio')
            time_stop_days = strategy.get('time_stop_days')
            use_atr_stop = strategy.get('use_atr_stop')
            atr_stop_multiplier = strategy.get('atr_stop_multiplier')
            half_take_profit_use = strategy.get('half_take_profit_use', 1)
            #  [2026-10-24] 매도잔량비 두 값도 저장한다 — 종전엔 입력 화면이 받아 확인 표에 보여 주고
            #   "저장되었습니다"라고 한 뒤 버렸다. 토스는 체결강도가 없어 이 값이 유일한 수급 게이트다.
            #   없으면 NULL(= 전역값을 따른다).
            buy_ask_bid_ratio = strategy.get('buy_ask_bid_ratio')
            auto_adjust_ask_bid_ratio = strategy.get('auto_adjust_ask_bid_ratio')

            cursor.execute('''
                INSERT OR REPLACE INTO stock_strategies
                (code, name, buy_score, buy_rsi, buy_vol_strength, sell_score, stop_loss, take_profit, take_profit_rsi, ts_activation, ts_callback, updated_at, memo, weights, invest_ratio, time_stop_days, use_atr_stop, atr_stop_multiplier, half_take_profit_use, buy_ask_bid_ratio, auto_adjust_ask_bid_ratio)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (code, name,
                  strategy['buy_score'], strategy['buy_rsi'], buy_vol_strength,
                  strategy['sell_score'], strategy['stop_loss'],
                  strategy['take_profit'], strategy['take_profit_rsi'],
                  strategy['ts_activation'], strategy['ts_callback'],
                  now, memo, weights_json, invest_ratio, time_stop_days, use_atr_stop, atr_stop_multiplier, half_take_profit_use,
                  buy_ask_bid_ratio, auto_adjust_ask_bid_ratio))
            conn.commit()

    def get_stock_strategy(self, code):
        """특정 종목의 매매 전략 조회"""
        try:
            conn = self._get_conn()
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM stock_strategies WHERE code = ?", (code,))
            row = cursor.fetchone()
            return dict(row) if row else None
        except Exception as e:
            _swallowed("get_stock_strategy", e)
            return None

    def get_all_stock_strategies(self, strict=False):
        """종목별 개별 룰 전체. **strict=True 면 조회 실패를 올린다.**

        빈 목록은 '개별 룰이 없다'로 읽혀 모든 종목이 전역값으로 판정된다. 룰은
        **손절을 조이는 방향만** 허용되므로(build_sell_thresholds), 룰을 잃는 것은 곧
        손절이 넓어지는 것이다 — 운용자가 그 종목만 빨리 자르겠다고 못 박은 지시가
        조용히 사라진다. 이 파일 머리의 경고가 지목한 조합 중 하나다.
        """
        """모든 종목별 매매 전략 조회"""
        try:
            conn = self._get_conn()
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM stock_strategies ORDER BY updated_at DESC")
            rows = cursor.fetchall()
            return [dict(row) for row in rows]
        except Exception as e:
            _swallowed("get_all_stock_strategies", e)
            if strict:
                raise
            return []

    def delete_stock_strategy(self, code):
        """종목별 매매 전략 삭제"""
        with self.lock:
            conn = self._get_conn()
            cursor = conn.cursor()
            cursor.execute("DELETE FROM stock_strategies WHERE code = ?", (code,))
            conn.commit()

    # ------------------------------------------------------------------
    # 신호 원장 (signal_ledger)
    # ------------------------------------------------------------------
    #  결과 분류(outcome) → 컬럼. 로그 문자열을 파싱하지 않고 판정 지점이 직접 넘긴다.
    _LEDGER_COLS = {
        "passed": "passed",                 # 게이트를 모두 통과해 매수 후보가 됨
        "gate_vol": "blocked_vol",          # 체결강도 미달
        "gate_abr": "blocked_abr",          # 매도잔량비 미달
        "gate_hold": "blocked_hold",        # 체결강도 미확인(보류)
        "corr": "blocked_corr",             # 상관관계
        "rs": "blocked_rs",                 # 상대강도
        "tq": "blocked_tq",                 # 추세품질 상한
        "reentry": "blocked_reentry",       # 당일 재진입 차단
        "other": "blocked_other",
        #  [시장 필터] 다른 값들과 성격이 다르다 — 분석 자체를 못 한 주기다.
        #   판정 전에 잘렸으므로 score·state 가 없다(그래서 last_state 를 덮지 않는다).
        "market": "blocked_market",
    }
    #  [계좌 상태] 게이트 판정과 **직교**한다 — 신호는 섰는데 계좌가 못 사게 한 경우다.
    #   passed 와 동시에 오른다(둘의 합이 주기 수가 되지 않는다는 뜻).
    _LEDGER_ACCOUNT_COLS = {
        "slot": "blocked_slot",             # 보유 슬롯 만석
        "cash": "blocked_cash",             # 예수금 부족
        #  [주문 단계] 후보가 된 뒤 주문을 짜다가 접은 경우 — add_signal_ledger_account_blocks 가 더한다.
        "size": "blocked_size",             # 1주 가격이 배분액의 상한 배수 초과
        "heat": "blocked_heat",             # 포트폴리오 총 리스크 한도(히트 캡)
    }

    def record_signal_ledger(self, date_str, rows):
        """한 주기의 매수 신호 판정을 (일자, 종목) 단위로 누적한다.

        rows: [{'code','name','outcome','score','vol','abr','state'}, ...]
        outcome='market' 은 **판정 전에** 시장 필터가 잘랐다는 뜻이라 score·state 가 없다.
        주기마다 한 번 호출한다 — 종목마다 쓰면 파이3에서 쓰기가 주기당 수십 번이 된다.
        실패해도 매매에 영향을 주지 않는다(계측은 매매를 막지 않는다).
        """
        if not rows:
            return
        #  is_sim 은 **지금은 항상 0 이다.** KIS 모의 모드가 없어졌고([[mode1-retirement]]),
        #   가상투자·관찰 모드는 DB 파일 자체가 분리돼 있어(config.PAPER_DB_FILE_PATH)
        #   한 파일 안에서 두 계좌가 섞이는 상황이 남아 있지 않다. 칸과 PK는 그대로 둔다 —
        #   과거 행을 읽을 수 있어야 하고, 한 파일을 나눠 쓰는 모드가 다시 생기면 여기만
        #   고치면 된다. trades.insert_trade 도 같은 이유로 0 을 쓴다.
        is_sim = 0
        payload = []
        for r in rows:
            col = self._LEDGER_COLS.get(r.get("outcome"), "blocked_other")
            counts = {c: 0 for c in self._LEDGER_COLS.values()}
            counts.update({c: 0 for c in self._LEDGER_ACCOUNT_COLS.values()})
            counts[col] = 1
            # 계좌 상태는 게이트 결과를 덮지 않고 따로 센다 — '신호는 섰는데 계좌가 막았다'가
            # 한 행에서 같이 읽혀야 기회비용을 제대로 잰다.
            #  게이트가 이미 막은 신호는 계좌 탓이 아니다 — 둘 다 세면 '슬롯만 늘리면
            #  이만큼 더 샀을 것'이라는 틀린 기회비용이 나온다. 통과한 신호에만 붙인다.
            acc_col = self._LEDGER_ACCOUNT_COLS.get(r.get("blocked_by")) if col == "passed" else None
            if acc_col:
                counts[acc_col] = 1
            payload.append((
                date_str, r.get("code"), is_sim, r.get("name"),
                counts["passed"], counts["blocked_vol"], counts["blocked_abr"],
                counts["blocked_hold"], counts["blocked_corr"], counts["blocked_rs"],
                counts["blocked_tq"], counts["blocked_reentry"], counts["blocked_other"],
                counts["blocked_slot"], counts["blocked_cash"], counts["blocked_size"],
                counts["blocked_heat"], counts["blocked_market"],
                float(r.get("score") or 0.0), r.get("vol"), r.get("abr"), r.get("state"),
            ))
        sql = '''
            INSERT INTO signal_ledger
                (date, code, is_sim, name, cycles, passed, blocked_vol, blocked_abr, blocked_hold,
                 blocked_corr, blocked_rs, blocked_tq, blocked_reentry, blocked_other,
                 blocked_slot, blocked_cash, blocked_size, blocked_heat, blocked_market,
                 max_score, max_vol, min_abr, last_state, updated_at)
            VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(date, code, is_sim) DO UPDATE SET
                cycles          = cycles + 1,
                passed          = passed + excluded.passed,
                blocked_vol     = blocked_vol + excluded.blocked_vol,
                blocked_abr     = blocked_abr + excluded.blocked_abr,
                blocked_hold    = blocked_hold + excluded.blocked_hold,
                blocked_corr    = blocked_corr + excluded.blocked_corr,
                blocked_rs      = blocked_rs + excluded.blocked_rs,
                blocked_tq      = blocked_tq + excluded.blocked_tq,
                blocked_reentry = blocked_reentry + excluded.blocked_reentry,
                blocked_other   = blocked_other + excluded.blocked_other,
                blocked_slot    = blocked_slot + excluded.blocked_slot,
                blocked_cash    = blocked_cash + excluded.blocked_cash,
                blocked_size    = blocked_size + excluded.blocked_size,
                blocked_heat    = blocked_heat + excluded.blocked_heat,
                blocked_market  = blocked_market + excluded.blocked_market,
                max_score       = MAX(max_score, excluded.max_score),
                -- NULL은 '못 쟀다'이지 0이 아니다. 한쪽만 값이 있으면 그 값을 남긴다.
                max_vol = CASE WHEN excluded.max_vol IS NULL THEN max_vol
                               WHEN max_vol IS NULL THEN excluded.max_vol
                               ELSE MAX(max_vol, excluded.max_vol) END,
                min_abr = CASE WHEN excluded.min_abr IS NULL THEN min_abr
                               WHEN min_abr IS NULL THEN excluded.min_abr
                               ELSE MIN(min_abr, excluded.min_abr) END,
                -- 시장 필터에 잘린 주기는 상태를 재지 못한다(NULL). 그 NULL 이 직전에
                --  기록된 진짜 상태를 지우면, 필터가 켜진 하루의 끝에서 원장은 그 종목이
                --  어떤 상태였는지 통째로 잊는다. 값이 있을 때만 덮는다.
                last_state = CASE WHEN excluded.last_state IS NULL THEN last_state
                                  ELSE excluded.last_state END,
                updated_at = CURRENT_TIMESTAMP
        '''
        with self.lock:
            try:
                conn = self._get_conn()
                conn.executemany(sql, payload)   # 주기당 트랜잭션 1회
                conn.commit()
            except Exception as e:
                logger.warning(f"[Ledger] 신호 원장 기록 실패 (매매에는 영향 없음): {e}")

    def add_signal_ledger_account_blocks(self, date_str, blocks):
        """주문 단계에서 계좌 사정으로 접은 후보를 그날 행에 더한다. blocks: {code: 'size'|'heat'|'slot'|'cash'}

        [왜 따로 쓰나] record_signal_ledger 는 후보 분석이 끝난 자리에서 주기당 한 번 쓴다 — 그때는 아직
         주문을 짜기 전이라, 배분액·총 리스크 예산·같은 주기 앞 순위 후보가 쓴 슬롯을 알 수 없다. 그 뒤에
         갈린 결과만 이 함수가 같은 행에 얹는다(그런 후보가 있던 주기에만 쓰기 1회).
        [passed 와 함께] 대상은 그 주기에 게이트를 통과한 후보뿐이다 — 통과 기록이 없는 행은 건드리지 않는다
         (게이트가 막은 신호를 계좌 탓으로 세면 '시드·슬롯만 늘리면 이만큼 더 샀다'는 틀린 기회비용이 나온다).
        모르는 사유·실패는 삼킨다(계측은 매매를 막지 않는다).
        """
        payload = {}
        for code, why in (blocks or {}).items():
            col = self._LEDGER_ACCOUNT_COLS.get(why)
            if col and code:
                payload.setdefault(col, []).append((date_str, code))
        if not payload:
            return
        with self.lock:
            try:
                conn = self._get_conn()
                for col, keys in payload.items():       # col 은 위 표의 값(고정 이름)만 온다
                    conn.executemany(
                        f"UPDATE signal_ledger SET {col} = {col} + 1, updated_at = CURRENT_TIMESTAMP "
                        f"WHERE date = ? AND code = ? AND is_sim = 0 AND passed > 0", keys)
                conn.commit()
            except Exception as e:
                logger.warning(f"[Ledger] 주문 단계 보류 기록 실패 (매매에는 영향 없음): {e}")

    _BUYISH_STATES = ("매수", "강매수", "역매수")

    def record_score_boundary(self, date_str, rows):
        """한 주기의 채점 경계 관측(engine.analyze_buy 의 score_diag)을 (일자, 종목)으로 누적.

        rows: [{'code','name','diag','flip'}, ...] — 사건이 있던 종목만 넘긴다(호출자가 거른다).
        주기당 한 번 부른다. 실패해도 매매에 영향을 주지 않는다(계측은 매매를 막지 않는다).
        """
        if not rows:
            return
        payload = []
        for r in rows:
            d = r.get("diag") or {}
            st, cf = d.get("state"), d.get("cf_state")
            buyish = st in self._BUYISH_STATES
            cf_buyish = cf in self._BUYISH_STATES if cf is not None else None
            ratio = d.get("ratio")
            payload.append((
                date_str, r.get("code"), 0, r.get("name"),
                1 if d.get("near") else 0, 1 if r.get("flip") else 0,
                1 if d.get("cross") == "admitted" else 0, 1 if d.get("cross") == "excluded" else 0,
                1 if (cf_buyish is True and not buyish) else 0,
                1 if (cf_buyish is False and buyish) else 0,
                1 if d.get("fail_open") else 0, int(d.get("unknown_n") or 0),
                ratio, ratio, float(d.get("total") or 0.0), st, d.get("ver"),
            ))
        sql = '''
            INSERT INTO score_boundary_ledger
                (date, code, is_sim, name, cycles, near_cycles, flips, admitted_cycles, excluded_cycles,
                 cf_gained_buy, cf_lost_buy, fail_open_cycles, max_unknown, min_ratio, max_ratio,
                 max_score, last_state, rules_version, updated_at)
            VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(date, code, is_sim) DO UPDATE SET
                cycles           = cycles + 1,
                near_cycles      = near_cycles + excluded.near_cycles,
                flips            = flips + excluded.flips,
                admitted_cycles  = admitted_cycles + excluded.admitted_cycles,
                excluded_cycles  = excluded_cycles + excluded.excluded_cycles,
                cf_gained_buy    = cf_gained_buy + excluded.cf_gained_buy,
                cf_lost_buy      = cf_lost_buy + excluded.cf_lost_buy,
                fail_open_cycles = fail_open_cycles + excluded.fail_open_cycles,
                max_unknown      = MAX(max_unknown, excluded.max_unknown),
                min_ratio = CASE WHEN excluded.min_ratio IS NULL THEN min_ratio
                                 WHEN min_ratio IS NULL THEN excluded.min_ratio
                                 ELSE MIN(min_ratio, excluded.min_ratio) END,
                max_ratio = CASE WHEN excluded.max_ratio IS NULL THEN max_ratio
                                 WHEN max_ratio IS NULL THEN excluded.max_ratio
                                 ELSE MAX(max_ratio, excluded.max_ratio) END,
                max_score        = MAX(max_score, excluded.max_score),
                last_state       = COALESCE(excluded.last_state, last_state),
                rules_version    = COALESCE(excluded.rules_version, rules_version),
                updated_at       = CURRENT_TIMESTAMP
        '''
        with self.lock:
            try:
                conn = self._get_conn()
                conn.executemany(sql, payload)   # 주기당 트랜잭션 1회
                conn.commit()
            except Exception as e:
                logger.warning(f"[Ledger] 채점 경계 원장 기록 실패 (매매에는 영향 없음): {e}")

    def get_score_boundary(self, start_date=None, end_date=None, code=None):
        """채점 경계 원장 조회. 실패는 None(빈 목록 = '사건 없음'과 구분)."""
        sql = "SELECT * FROM score_boundary_ledger WHERE 1=1"
        params = []
        if start_date:
            sql += " AND date >= ?"; params.append(start_date)
        if end_date:
            sql += " AND date <= ?"; params.append(end_date)
        if code:
            sql += " AND code = ?"; params.append(code)
        sql += " ORDER BY date, code"
        try:
            cursor = self._get_conn().cursor()
            cursor.execute(sql, params)
            return [dict(r) for r in cursor.fetchall()]
        except Exception as e:
            logger.warning(f"[Ledger] 채점 경계 원장 조회 실패: {e}")
            return None

    def record_fill_latency(self, date_str, odno, broker, code, side,
                            ws_event_at, recognized_at, woke_by_ws, poll_interval):
        """체결 하나가 인지된 순간을 한 행으로 남긴다(같은 주문은 첫 인지만).

        실패해도 매매에 영향을 주지 않는다 — 계측은 매매를 막지 않는다.
        """
        sql = '''
            INSERT OR IGNORE INTO fill_latency
                (date, odno, broker, code, side, ws_event_at, recognized_at, woke_by_ws, poll_interval)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        '''
        with self.lock:
            try:
                conn = self._get_conn()
                conn.execute(sql, (date_str, str(odno), broker, code, side,
                                   ws_event_at, float(recognized_at), 1 if woke_by_ws else 0,
                                   poll_interval))
                conn.commit()
            except Exception as e:
                logger.warning(f"[Ledger] 체결 지연 기록 실패 (매매에는 영향 없음): {e}")

    def get_fill_latency(self, start_date=None, end_date=None, broker=None):
        """기록된 체결 인지 지연 행. 실패는 None(빈 목록과 구분)."""
        conds, params = [], []
        if start_date:
            conds.append("date >= ?"); params.append(start_date)
        if end_date:
            conds.append("date <= ?"); params.append(end_date)
        if broker:
            conds.append("broker = ?"); params.append(broker)
        where = (" WHERE " + " AND ".join(conds)) if conds else ""
        with self.lock:
            try:
                conn = self._get_conn()
                cur = conn.execute(f"SELECT * FROM fill_latency{where} ORDER BY recognized_at", params)
                cols = [d[0] for d in cur.description]
                return [dict(zip(cols, r)) for r in cur.fetchall()]
            except Exception as e:
                logger.warning(f"[Ledger] 체결 지연 조회 실패: {e}")
                return None

    def get_signal_ledger(self, start_date=None, end_date=None, code=None, is_sim=None):
        """신호 원장 조회. 감사 도구가 로그 파싱 대신 쓰는 경로.

        is_sim: None이면 실전·모의를 모두 준다(계좌별로 보고 싶으면 0/1을 준다).
         두 모드를 섞어 세면 재진입·상관 차단율이 무엇을 뜻하는지 알 수 없게 되므로,
         감사 도구는 기본적으로 실전(0)만 본다.
        """
        sql = "SELECT * FROM signal_ledger WHERE 1=1"
        params = []
        if is_sim is not None:
            sql += " AND is_sim = ?"; params.append(1 if is_sim else 0)
        if start_date:
            sql += " AND date >= ?"; params.append(start_date)
        if end_date:
            sql += " AND date <= ?"; params.append(end_date)
        if code:
            sql += " AND code = ?"; params.append(code)
        sql += " ORDER BY date, code"
        try:
            cursor = self._get_conn().cursor()
            cursor.execute(sql, params)
            return [dict(r) for r in cursor.fetchall()]
        except Exception as e:
            #  [Fix 2026-09-08] 종전에는 빈 목록이었다. 이 함수를 읽는 것은 감사 도구뿐인데,
            #   빈 목록은 '그 기간에 신호가 없었다'로 읽힌다 — 조회가 실패했다는 사실과
            #   글자 하나 다르지 않다. 원장을 만든 이유가 '로그를 되읽다 한 번 뒤집어
            #   읽었다'였으므로, 그 계측기가 스스로 조용해지는 것은 같은 실패다.
            #   못 읽었으면 None 이다([[unknown-vs-empty]]).
            logger.warning(f"[Ledger] 신호 원장 조회 실패: {e}")
            return None

    def cleanup_old_data(self, days_to_keep):
        """보존 기간이 지난 오래된 거래 내역 삭제"""
        if days_to_keep <= 0: return
        
        try:
            conn = self._get_conn()
            cursor = conn.cursor()
            
            # SQLite의 date 함수를 사용하여 기준일 계산
            cursor.execute("DELETE FROM trades WHERE time < date('now', ?)", (f"-{int(days_to_keep)} days",))
            deleted_count = cursor.rowcount
            conn.commit()
            
            if self._is_screen_output_allowed() and deleted_count > 0 and config.SCREEN_DEBUG_LEVEL != "OFF":
                config.console.print(f"[dim yellow][DB] 오래된 거래 내역 {deleted_count}건을 정리했습니다. ({days_to_keep}일 이전)[/dim yellow]")
        except Exception as e:
            #  화면 출력은 기록이 아니다 — 정리가 계속 실패하면 DB 가 무한히 커져
            #  1GB 파이에서 결국 쓰기가 막힌다. 조용히 커지는 것이 가장 나쁘다.
            logger.error(f"[DB] 오래된 데이터 정리 실패: {e}")
            if self._is_screen_output_allowed() and config.SCREEN_DEBUG_LEVEL != "OFF":
                config.console.print(f"[red][DB] Cleanup Error: {e}[/red]")

    def run_vacuum(self):
        """DB 최적화 (VACUUM) 실행 - 프로그램 종료 시 호출"""
        try:
            # 별도 연결 생성하여 실행 (스레드 로컬 연결 간섭 방지)
            # [수정] VACUUM은 트랜잭션 내에서 실행할 수 없으므로 isolation_level=None (Auto-commit) 설정
            conn = sqlite3.connect(self.db_path, timeout=60, isolation_level=None)
            if self._is_screen_output_allowed() and config.SCREEN_DEBUG_LEVEL != "OFF":
                config.console.print("[dim cyan][DB] 데이터베이스 정리 및 최적화(VACUUM) 수행 중...[/dim cyan]")
            
            # 1. 오래된 데이터 삭제 (설정된 기간 기준)
            retention_days = getattr(config, 'DB_DATA_RETENTION_DAYS', 365)
            if retention_days > 0:
                conn.execute("DELETE FROM trades WHERE time < date('now', ?)", (f"-{int(retention_days)} days",))

            # 신호 원장은 감사 증거라 거래 내역보다 훨씬 오래 남긴다(하루 최대 44행).
            ledger_days = getattr(config, 'SIGNAL_LEDGER_RETENTION_DAYS', 1095)
            if ledger_days > 0:
                conn.execute("DELETE FROM signal_ledger WHERE date < ?",
                             ((datetime.now() - timedelta(days=ledger_days)).strftime("%Y%m%d"),))
            # 채점 경계 원장은 관측용이라 1년이면 판정에 충분하다(사건 있는 종목만, 하루 수 행).
            boundary_days = getattr(config, 'SCORE_BOUNDARY_LEDGER_RETENTION_DAYS', 365)
            if boundary_days > 0:
                conn.execute("DELETE FROM score_boundary_ledger WHERE date < ?",
                             ((datetime.now() - timedelta(days=boundary_days)).strftime("%Y%m%d"),))
            
            # 2. VACUUM 실행 (공간 회수)
            conn.execute("VACUUM;")
            conn.close()
            
            if self._is_screen_output_allowed() and config.SCREEN_DEBUG_LEVEL != "OFF":
                config.console.print("[dim green][DB] 데이터베이스 최적화 완료[/dim green]")
        except Exception as e:
            if self._is_screen_output_allowed() and config.SCREEN_DEBUG_LEVEL != "OFF":
                config.console.print(f"[red][DB] VACUUM Error: {e}[/red]")

    def check_integrity(self):
        """(정상여부, 메시지). 자동매매 시작 전 DB가 성한지 확인한다.

        [왜] 이 파일에는 평단·트레일링 최고가·손절 기준이 들어 있다. 잔고는 증권사에
        있지만 '어디서 자를지'는 여기에만 있다 — 깨지면 보유 포지션의 청산 기준을 잃는다.
        운영이 라즈베리파이 SD카드라 전원 차단으로 인한 손상이 실제 위험이다.

        integrity_check는 전체 페이지를 훑으므로 시작 시 1회만 부른다.
        """
        try:
            conn = sqlite3.connect(self.db_path, timeout=60)
            try:
                row = conn.execute("PRAGMA integrity_check;").fetchone()
            finally:
                conn.close()
            result = (row[0] if row else "").strip()
            if result.lower() == "ok":
                return True, "ok"
            return False, result or "빈 응답"
        except Exception as e:
            # 열지도 못했다 = 파일이 없거나 손상됐다. 정상으로 볼 수 없다.
            return False, f"검사 실패: {e}"

    def backup(self, keep=7):
        """DB를 백업 디렉터리에 하루 1회 복제하고 오래된 것을 지운다. (백업 경로 또는 None)

        [왜 sqlite3 backup API인가] 파일 복사(cp)는 WAL 모드에서 안전하지 않다 —
        -wal 파일에만 있는 최신 커밋을 놓치거나, 복사 도중의 쓰기가 섞여 깨진 사본이
        나온다. conn.backup()은 SQLite가 페이지 단위로 일관된 스냅샷을 뜬다.

        [왜 임시 이름으로 뜨고 옮기는가 · 2026-09-08 감사] 종전에는 `dest` 로 바로 떴고,
         맨 앞에서 `os.path.exists(dest)` 를 '오늘 것은 이미 떴다'로 읽었다. 그런데
         `sqlite3.connect(dest)` 가 **파일을 먼저 만든다** — `src.backup(dst)` 이 도중에
         실패하면(디스크 가득·잠금·전원 차단) 비거나 반쪽인 파일이 그 이름으로 남고,
         같은 날 다시 부르면 그것을 **성공한 백업으로 읽고 되돌아간다.** 백업이 아닌 것이
         백업 자리를 차지한 채 회전까지 살아남는다. 완성된 것만 그 이름을 갖게 한다.

        [사이드카] WAL 모드 원본을 뜨면 사본도 WAL 이라 `-wal`·`-shm` 이 함께 생긴다.
         종전 회전은 `.db` 로 끝나는 것만 지워서 그 둘은 영영 남았다(실측: db/backups 에
         26일자 잔존). 라즈베리파이 SD 카드다 — 같이 지운다.
        """
        tmp = None
        try:
            src_dir = os.path.dirname(os.path.abspath(self.db_path))
            bdir = os.path.join(src_dir, "backups")
            os.makedirs(bdir, exist_ok=True)
            base = os.path.splitext(os.path.basename(self.db_path))[0]
            dest = os.path.join(bdir, f"{base}_{datetime.now().strftime('%Y%m%d')}.db")
            if os.path.exists(dest):
                return dest         # 오늘 것은 이미 떴다(이제 '완성된 것'만 여기 있다)

            tmp = dest + ".tmp"
            self._purge_db_file(tmp)        # 지난 실패의 잔해가 있으면 치우고 시작한다
            src = sqlite3.connect(self.db_path, timeout=60)
            dst = sqlite3.connect(tmp)
            try:
                src.backup(dst)
            finally:
                dst.close()                 # 정상 종료 시 SQLite 가 WAL 을 체크포인트한다
                src.close()
            os.replace(tmp, dest)           # 여기까지 왔을 때만 오늘의 백업이 된다
            for side in ("-wal", "-shm"):   # 체크포인트 후 남은 잔재(있으면) 정리
                self._purge_db_file(tmp + side, quiet=True)
            tmp = None

            # 회전: 최신 keep개만 남긴다(SD카드 용량이 넉넉하지 않다).
            olds = sorted(f for f in os.listdir(bdir)
                          if f.startswith(base + "_") and f.endswith(".db"))
            for f in olds[:-keep] if keep > 0 else []:
                self._purge_db_file(os.path.join(bdir, f))
            logger.info(f"[DB] 백업 완료: {dest}")
            return dest
        except Exception as e:
            logger.error(f"[DB] 백업 실패: {e}")
            return None
        finally:
            #  실패했으면 반쪽 파일을 남기지 않는다 — 남기면 다음 호출이 그것을
            #  '오늘의 백업'으로 읽는다(위 주석의 바로 그 함정).
            if tmp:
                self._purge_db_file(tmp, quiet=True)

    @staticmethod
    def _purge_db_file(path, quiet=False):
        """SQLite 파일 하나를 사이드카(-wal·-shm)까지 함께 지운다.

        `.db` 만 지우면 `-wal`·`-shm` 이 남는다. 용량 문제이기도 하지만 더 나쁜 것은,
        같은 이름의 파일이 다시 생겼을 때 SQLite 가 **낡은 WAL 을 새 DB 에 붙여** 복구를
        시도한다는 점이다. 짝을 지어 지운다.
        """
        for p in (path, path + "-wal", path + "-shm"):
            try:
                if os.path.exists(p):
                    os.remove(p)
            except OSError as e:
                if not quiet:
                    logger.warning(f"[DB] 백업 파일 정리 실패({p}): {e}")

    def save_daily_asset(self, date_str, account, asset_value, net_transfer=None, principal=None,
                         book_asof=None):
        """일일 총 자산 스냅샷 저장.

        net_transfer: 그날의 누적 순입출금(입금 +, 출금 −). None이면 기존 값을 보존한다 —
          자산만 갱신하는 호출이 입출금 기록을 지우면 드로다운 기준이 다시 어긋난다.
        principal: 그날의 기준 원금(현금+매입원가-실현손익). None이면 기존 값을 보존한다 —
          같은 이유다. 이 값이 지워지면 재기동 때 오프라인 입출금을 되찾을 대조점이 사라진다.
        book_asof: (입출금, 수익분) — principal 을 잰 **그 시각까지** 그날 결제된 증권사 거래내역 합.
          [왜 · 2026-11-14] 원금은 '그 시각'의 값이라 그날 0시~그 시각의 입출금을 이미 담고 있다.
           그런데 다음 대조의 거래내역 조회는 날짜 단위라 그날 0시부터 센다 — 이 몫을 빼지 않으면
           '입금하고 프로그램을 켠 날'이 대조점일 때 거래내역과 원금 변화가 그만큼 어긋나
           '모르는 매매'로 보류된다(재현: 기동 전 +100만·정지 중 −30만 → 장부 +70만 vs 원금 −30만).
          **원금과 한 몸이다**: principal 을 새로 적으면 이 값도 함께 바뀐다(None 이면 '모른다'로
           비운다 — 옛 시각의 값을 새 원금 옆에 남기면 틀린 몫을 뺀다). principal 이 None 이면 보존.

        **성공 여부를 돌려준다.**

        [왜 반환값이 필요한가 · 2026-09-06] 읽기 쌍둥이(get_max_daily_asset)는 조회 실패를
         '이력 없음'과 갈라 올리도록 이미 고쳐졌는데, 같은 값을 **쓰는** 이 자리는 예외를
         통째로 삼키고 아무것도 돌려주지 않았다. 파일 쪽 쌍둥이(common.save_daily_initial_asset)
         는 처음부터 bool 을 돌려주고 그 사유까지 적어 뒀다 — 둘은 같은 기준선을 담는다.
         net_transfer 가 유실되면 옛 자산이 오늘 자본으로 환산되지 않아 **가짜 드로다운**이
         남고, 그것이 DD_LOOKBACK_DAYS(기본 90일) 내내 리스크 한도를 묶는다
         ([[daily-asset-baseline-transfers]] · 실측: 300만 출금 기록 유실 → 드로다운
         0.0% 가 30.0% 로 계산돼 DD_LEVEL_2 를 넘는다).
        """
        with self.lock:
            for attempt in range(5):
                try:
                    conn = self._get_conn()
                    cursor = conn.cursor()
                    #  원금을 새로 적는 호출이면 장부 몫은 넘겨받은 값(없으면 '모른다')으로 함께 바뀐다.
                    _bt, _bi = ((float(book_asof[0]), float(book_asof[1]))
                                if principal is not None and book_asof is not None else (None, None))
                    if net_transfer is None or principal is None:
                        cursor.execute(
                            "SELECT net_transfer, principal, book_transfer_asof, book_income_asof "
                            "FROM daily_asset_history WHERE date = ? AND account = ?", (date_str, account))
                        _row = cursor.fetchone()
                        if net_transfer is None:
                            net_transfer = (_row[0] if _row and _row[0] is not None else 0)
                        if principal is None:
                            principal = (_row[1] if _row else None)
                            _bt, _bi = ((_row[2], _row[3]) if _row else (None, None))
                    cursor.execute('''
                        INSERT OR REPLACE INTO daily_asset_history
                            (date, account, asset, net_transfer, principal,
                             book_transfer_asof, book_income_asof)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                    ''', (date_str, account, asset_value, float(net_transfer or 0),
                          None if principal is None else float(principal), _bt, _bi))
                    conn.commit()
                    return True
                except sqlite3.OperationalError as e:
                    if "locked" in str(e) and attempt < 4:
                        time.sleep(0.5)
                        continue
                    _daily_asset_write_failed(date_str, account, e)
                    return False
                except Exception as e:
                    _daily_asset_write_failed(date_str, account, e)
                    return False
            return False

    def shift_daily_assets(self, account, amount):
        """계좌의 일일 자산 스냅샷 전체를 amount만큼 평행이동한다. (외부 입출금 보정)

        [폐기 2026-09-01 — 호출부 없음] 입출금 보정은 이제 원본을 두고 **읽을 때 환산**하는
        쪽(net_transfer + get_max_daily_asset)으로 통일됐다. 이동은 되돌릴 수 없고, 추정이
        틀리면 고점이 낮아져 드로다운을 과소평가한다(= 리스크 한도가 조용히 열린다).
        새 코드에서 부르지 말 것. 남겨 둔 이유는 테스트가 '정당한 입금으로 과거가 함께
        올라간 계열'을 만드는 데 쓰기 때문이다.

        [왜 필요한가] 이 표는 드로다운 기반 리스크 스케일링의 HWM 분모다. 입금으로
        자산이 뛴 날이 고점으로 박히면, 그 돈을 다시 빼도 고점은 남아 **매매와 무관한
        가짜 드로다운**이 룩백 기간(DD_LOOKBACK_DAYS) 내내 리스크 한도를 축소한다.
        실측 2026-08-23: 가상계좌에 1,000만원이 들어왔다 나간 흔적 한 줄(20,028,670원)이
        드로다운을 49.5%로 만들어 히트 캡을 10% → 8%로 묶었다.

        [왜 삭제가 아니라 이동인가] 지우면 드로다운 기준 자체가 사라져 한도가 조용히
        열린다(데이터가 없을수록 열리는 구조). 과거 곡선을 현재 자본 기준으로 옮기면
        곡선의 '모양'이 보존되고, 반대 방향 입출금이 오면 그대로 되돌아온다.

        반환: 이동한 행 수 (실패 시 0)
        """
        if not amount:
            return 0
        with self.lock:
            try:
                conn = self._get_conn()
                cursor = conn.cursor()
                # 자산이 음수가 되는 이동은 기록을 망가뜨린다 — 0에서 끊는다.
                cursor.execute("UPDATE daily_asset_history SET asset = MAX(0, asset + ?) "
                               "WHERE account = ?", (amount, account))
                conn.commit()
                return cursor.rowcount or 0
            except Exception as e:
                logger.warning(f"[DB] 일일 자산 스냅샷 이동 실패: {e}")
                return 0

    def get_daily_asset(self, start_date, account):
        """특정 날짜 이후의 가장 오래된 자산 스냅샷 조회 (기초 자산용)"""
        try:
            conn = self._get_conn()
            cursor = conn.cursor()
            cursor.execute("SELECT asset FROM daily_asset_history WHERE account = ? AND date >= ? ORDER BY date ASC LIMIT 1", (account, start_date))
            row = cursor.fetchone()
            return row[0] if row else None
        except Exception as e:
            _swallowed("get_daily_asset", e)
            return None

    def get_last_daily_asset(self, account, before_date):
        """before_date 이전의 가장 최근 일일 시작자산. 없으면 None.

        오늘 기준선이 그럴듯한 값인지 대조하는 데 쓴다 — 직전 영업일 대비 반토막 이하면
        시세 결손으로 예수금만 잡힌 응답을 의심한다.
        """
        try:
            cursor = self._get_conn().cursor()
            cursor.execute("SELECT asset FROM daily_asset_history WHERE account = ? AND date < ? "
                           "AND asset > 0 ORDER BY date DESC LIMIT 1", (account, before_date))
            row = cursor.fetchone()
            return row[0] if row else None
        except Exception as e:
            _swallowed("get_last_daily_asset", e)
            return None

    def get_last_principal_snapshot(self, account, on_or_before):
        """on_or_before 까지(포함) 마지막으로 남긴 (일자, 기준 원금). 없으면 None.

        오늘 것도 돌려준다 — 호출부가 '오늘 이미 대조를 끝냈다'를 알아야 같은 입출금을
        두 번 세지 않는다(같은 날 재기동).

        [무엇에 쓰는가] 프로그램이 꺼져 있던 사이의 입출금을 되찾는 대조점이다.
         원금(현금+매입원가-실현손익)은 입출금이 없으면 **매매·시세와 무관하게**
         그 사이의 실현손익만큼만 움직인다. 그래서
             (오늘 원금) - (그날 원금) - (그 사이 실현손익) = 그 사이의 순입출금
         이 성립한다(trader._reconcile_offline_transfer).
         asset > 0 인 행만 본다 — 자산이 0인 행에 순입출금을 적으면 get_max_daily_asset의
         환산에서 통째로 빠져(WHERE asset > 0) 보정이 사라진다.
        """
        try:
            cursor = self._get_conn().cursor()
            cursor.execute("SELECT date, principal FROM daily_asset_history "
                           "WHERE account = ? AND date <= ? AND asset > 0 "
                           "AND principal IS NOT NULL ORDER BY date DESC LIMIT 1",
                           (account, on_or_before))
            row = cursor.fetchone()
            if not row or row[1] is None:
                return None
            return row[0], float(row[1])
        except Exception as e:
            _swallowed("get_last_principal_snapshot", e)
            return None

    def get_book_asof(self, date_str, account):
        """그날 기준 원금을 잰 시각까지의 증권사 거래내역 (입출금, 수익분). 모르면 None.

        save_daily_asset(book_asof=) 가 원금과 함께 남긴 값이다. 다음 대조
        (trader._cash_flows_match_broker)가 날짜 단위 거래내역 합에서 이 몫을 뺀다 — 이미 그날
        원금에 들어 있는 돈이라, 빼지 않으면 원금 변화와 거래내역이 그만큼 어긋난다.
        None 은 '0'이 아니라 '모른다'다(한투·가상·조회 실패·이 열이 생기기 전의 행·읽기 실패) —
        호출부는 그때 종전처럼 빼지 않고 대조한다(어긋나면 보류되는 쪽이라 틀린 값을 적지 않는다).
        """
        try:
            cursor = self._get_conn().cursor()
            cursor.execute("SELECT book_transfer_asof, book_income_asof FROM daily_asset_history "
                           "WHERE date = ? AND account = ?", (date_str, account))
            row = cursor.fetchone()
            if not row or row[0] is None or row[1] is None:
                return None
            return float(row[0]), float(row[1])
        except Exception as e:
            _swallowed("get_book_asof", e)
            return None

    def add_net_transfer(self, date_str, account, amount):
        """이미 있는 자산 이력 행의 순입출금에 amount를 **더한다**(덮어쓰지 않는다).

        그날 장중에 감지된 입출금이 이미 적혀 있을 수 있고, 그 위에 오프라인 보정을
        덮어쓰면 먼저 잰 값이 사라진다. 행이 없으면 아무것도 하지 않는다 — 없는 날을
        새로 만들면 자산이 없는 행이 생겨 이력이 더 나빠진다.

        반환: 기록했으면 True.
        """
        if not amount:
            return False
        with self.lock:
            try:
                conn = self._get_conn()
                cursor = conn.cursor()
                cursor.execute("UPDATE daily_asset_history "
                               "SET net_transfer = COALESCE(net_transfer, 0) + ? "
                               "WHERE date = ? AND account = ?",
                               (float(amount), date_str, account))
                conn.commit()
                return bool(cursor.rowcount)
            except Exception as e:
                logger.warning(f"[DB] 순입출금 가산 실패({account} {date_str}): {e}")
                return False

    def get_net_transfer_between(self, start_date, end_date, account):
        """[start_date, end_date] 자산 이력 행에 **이미 적힌** 순입출금 합계를 (합계, ok)로 돌려준다.

        [무엇에 쓰는가] 오프라인 대조(trader._reconcile_offline_transfer)의 잔차
         (오늘 원금 − 대조점 원금 − 구간 실현손익)는 대조점 이후의 입출금 **전부**다. 그중
         프로그램이 돌던 날 장중 감지가 이미 그날 행에 적은 몫이 있다. 그것을 빼지 않으면
         같은 돈이 대조점 행에 한 번 더 더해진다(2026-11-08 재현: 장중 +100만 → 다음 날
         아침 +100만 가산 → 200만).
        get_max_daily_asset 의 환산과 같은 행(asset > 0)만 센다 — 환산에 실린 것만 '이미
        반영됐다'고 할 수 있다. 조회 실패는 (0, False) — 0과 '못 쟀다'를 가른다.
        """
        try:
            cursor = self._get_conn().cursor()
            cursor.execute("SELECT COALESCE(SUM(net_transfer), 0) FROM daily_asset_history "
                           "WHERE account = ? AND date >= ? AND date <= ? AND asset > 0",
                           (account, start_date, end_date))
            row = cursor.fetchone()
            return float((row[0] if row else 0) or 0), True
        except Exception as e:
            _swallowed("get_net_transfer_between", e)
            return 0.0, False

    def get_realized_profit_between(self, start_date, end_date, account, is_sim=False, detail=False):
        """[start_date, end_date] 구간의 실현손익 합계와 신뢰 여부를 (합계, ok)로 돌려준다.

        detail=True 면 (합계, ok, 사유) — 사유는 ''(성공)·'read'(조회 실패, 다시 해 보면 될 수 있다)·
        'external_sell'(손익을 모르는 외부 매도, 그 행이 채워지기 전에는 다시 해도 같다). 정지 중 입출금
        대조가 '오늘 대조점을 새로 남길지'를 이 구분으로 정한다(trader._reconcile_offline_transfer).

        조회가 실패하면 (0, False)다 — 0과 '못 쟀다'를 가르지 않으면 그 금액이 그대로
        가짜 입출금으로 둔갑한다(이 파일이 아니라 호출부의 실패 모드다. trader의
        '실현손익을 못 구했는데 0으로 두면' 주석과 같은 이유).

        [중복 제거] 한 주문(odno)은 접수·체결로 여러 행이 남고 그중 여럿이 손익을 들고
         있을 수 있다. trader._refine_trade_records 와 같은 규칙으로 (일자, odno)당
         **가장 나중 행의 0 아닌 손익** 하나만 센다. odno가 없으면 행마다 센다.
        """
        try:
            cursor = self._get_conn().cursor()
            cursor.execute(
                #  [2026-09-14] 실거래 profit_amt 는 총차익이라 cost_amt 를 빼야 원금 식과 맞는다
                #   (가상투자 행은 profit 이 이미 순손익이고 cost_amt=0 이라 같은 식이 그대로 맞는다).
                "SELECT id, substr(time, 1, 10), odno, type, "
                "profit_amt - COALESCE(cost_amt, 0) FROM trades "
                "WHERE account = ? AND is_sim = ? AND time >= ? AND time <= ? "
                "ORDER BY id ASC",
                (account, 1 if is_sim else 0, f"{start_date} 00:00:00", f"{end_date} 23:59:59"))
            rows = cursor.fetchall()
        except Exception as e:
            logger.warning(f"[DB] 구간 실현손익 조회 실패({account} {start_date}~{end_date}): {e}")
            return (0, False, 'read') if detail else (0, False)

        picked = {}
        loose = 0
        for _id, day, odno, type_str, profit in rows:
            type_str = str(type_str or "")
            if "매도" not in type_str and "sell" not in type_str.lower():
                continue
            profit = int(profit or 0)
            if not profit:
                # [외부 매도] 운용자가 HTS/MTS로 직접 판 체결은 우리 주문 기록이 없어
                #  실현손익이 0으로 남는다(conclusion._recalc_realized: origin_trade 없음).
                #  그 금액은 '0'이 아니라 '모른다'다. 0으로 세면 그만큼이 그대로 가짜
                #  입출금이 된다 — 100만원 이익 실현이 100만원 입금으로 둔갑한다.
                if "(외부)" in type_str:
                    logger.info(f"[DB] 실현손익을 모르는 외부 매도가 있다({account} {day}) "
                                f"— 구간 실현손익을 신뢰할 수 없다.")
                    return (0, False, 'external_sell') if detail else (0, False)
                continue
            if odno:
                picked[(day, odno)] = profit      # 나중 행이 앞 행을 덮는다(id 오름차순)
            else:
                loose += profit
        total = sum(picked.values()) + loose
        return (total, True, '') if detail else (total, True)

    #  [고립 고점] 이 배수를 넘고 **혼자만** 높은 행은 기록 오류로 보고 고점에서 뺀다.
    #   진짜 성장이면 그 수준의 행이 여러 날 남는다(아래 주석 참조).
    #   실사고의 오염 행은 중앙값의 1.997배였다 — 2.0으로 두면 그 사고를 못 잡는다.
    #   안전은 배수가 아니라 '고립' 조건이 맡는다(여럿이면 절대 빼지 않는다).
    HWM_OUTLIER_RATIO = 1.5
    #  고점 후보와 '같은 수준'으로 볼 하한 비율. 이 위에 자기 자신뿐이면 고립이다.
    HWM_PEER_RATIO = 0.8

    def get_max_daily_asset(self, start_date, account):
        """특정 날짜 이후의 자산 고점(HWM) 조회 (드로다운 기반 리스크 스케일링용)

        [고립 고점 방어] 종전에는 단순 MAX였다. 자산 스냅샷 한 행이 잘못 박히면 그 값이
         룩백(DD_LOOKBACK_DAYS, 기본 90일) 내내 고점 행세를 하고, 가짜 드로다운이 리스크
         한도를 석 달간 묶는다.
         [실사고 2026-08-23·가상투자] 일요일에 20,028,670원(직전 10,028,670 + 정확히
          1,000만) 한 행이 박혔다. 그 뒤 08-27·28 내내 드로다운이 50.0~50.3%로 계산돼
          (자산은 1,000만원 그대로였다) DD_SCALE_2 x0.8이 상시 걸렸고, 히트 캡이
          8.5% → 6.8%로 조여져 한국콜마 증액이 206주기 연속 차단됐다
          (필요 89,000원 > 남은 예산 35,000원). 로그의 세 드로다운 값이 이 한 행으로
          소수점까지 재현된다.

        [판정] '중앙값의 HWM_OUTLIER_RATIO 배를 넘으면서, 그 수준(HWM_PEER_RATIO 이상)의
         행이 자기 자신뿐인' 값만 뺀다. 진짜로 자산이 늘었다면 그 수준의 행이 여러 날
         남으므로 걸리지 않고, 정당한 입금은 shift_daily_assets가 과거 행을 함께 올려
         중앙값도 같이 오르므로 역시 걸리지 않는다.
         [방향] 고점을 깎는 것은 드로다운을 **과소**평가(한도가 열리는) 방향이라 위험하다.
          그래서 배수를 넉넉히 두고 '고립'까지 요구한다 — 애매하면 빼지 않는다.
        """
        try:
            conn = self._get_conn()
            cursor = conn.cursor()
            cursor.execute("SELECT date, asset, COALESCE(net_transfer, 0) "
                           "FROM daily_asset_history "
                           "WHERE account = ? AND date >= ? AND asset > 0 ORDER BY date",
                           (account, start_date))
            rows = cursor.fetchall()
        except Exception as e:
            #  [Fix 2026-09-06] 조회 실패를 **'이력 없음'과 같은 None 으로** 돌려주면
            #   호출부가 둘을 구분할 수 없다. 그 결과 실패한 날의 고점이 0 으로 잡혀
            #   드로다운이 과소 계산되고(=리스크 스케일링이 풀리고), 게다가 하루치
            #   캐시에 굳었다. 실패는 올린다 — 유일한 호출부(trader._get_account_drawdown_pct)가
            #   받아 '이번 주기만 보류'로 다룬다. '이력 없음'(rows 없음)은 그대로 None 이다.
            _swallowed("get_max_daily_asset", e)
            raise
        if not rows:
            return None

        # [입출금 보정] 옛 자산을 오늘의 자본으로 환산한다.
        #   환산자산(d) = 자산(d) + (d일 **이후에 일어난 모든 순입출금**, 그날 것 포함)
        #  자산 행은 그날 '시작' 스냅샷이고 입출금은 그날 장중에 나므로 자기 날 것도 더한다.
        #  예) 5일차 시작 1,000만 → 그날 300만 출금 → 오늘 700만.
        #      환산하지 않으면 1,000만이 고점으로 남아 30% 가짜 드로다운이 된다.
        #      환산하면 1,000만 + (-300만) = 700만 → 드로다운 0.
        #
        #  [왜 이력을 고치지 않는가] 종전에는 daily_asset_history 를 통째로 평행이동했다.
        #   그 방식은 되돌릴 수 없고, 입출금 추정이 틀리면 고점이 낮아져 드로다운을 **과소**
        #   평가한다 = 리스크 한도가 조용히 열린다. 원본을 두고 환산만 하면 잘못된 값이
        #   굳지 않고, 그날 항목만 다시 쓰면 저절로 복구된다.
        suffix = 0.0
        adjusted = []
        for _d, asset, net in reversed(rows):          # 최근 → 과거
            suffix += float(net or 0)
            adjusted.append(float(asset) + suffix)
        vals = adjusted
        if not vals:
            return None

        ordered = sorted(vals)
        mid = len(ordered) // 2
        median = ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2.0
        if median <= 0:
            return max(vals)

        kept, dropped = list(vals), []
        while kept:
            peak = max(kept)
            if peak <= median * self.HWM_OUTLIER_RATIO:
                break
            if sum(1 for v in kept if v >= peak * self.HWM_PEER_RATIO) > 1:
                break                      # 그 수준이 여럿이다 = 실제 자산 수준
            kept.remove(peak)
            dropped.append(peak)

        if dropped:
            bad = ", ".join(f"{d:,.0f}원" for d in dropped)
            logger.warning(f"[DB] 자산 고점에서 고립 이상치 제외(account={account}): {bad} "
                           f"(중앙값 {median:,.0f}원). daily_asset_history 를 확인하십시오.")
        return max(kept) if kept else median
            
    def insert_reserved_order(self, cano, acnt, market, order_type, code, name, qty, order_price, condition_type, target_price, target_time, expire_dt=None, composite_json=None):
        with self.lock:
            conn = self._get_conn()
            cursor = conn.cursor()
            cursor.execute('''
                INSERT INTO reserved_orders (cano, acnt, market, order_type, code, name, qty, order_price, condition_type, target_price, target_time, expire_dt, composite_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (cano, acnt, market, order_type, code, name, qty, order_price, condition_type, target_price, target_time, expire_dt, composite_json))
            conn.commit()

    def get_pending_reserved_orders(self, strict=False):
        """대기 중인 예약 주문 목록.

        [strict · 2026-09-06] 조회 실패도 빈 목록이라, 감시기는 그것을 "대기 중인 예약이
        없다"로 읽고 **그 주기를 통째로 건너뛴다** — 예약 손절·익절이 조용히 멈춘다.
        이 파일 머리의 경고가 이 조합을 지목해 두고 "동작은 그대로 두고 흔적만
        남긴다"고 미뤄 둔 자리다. 판정에 쓰는 호출부는 strict=True 로 갈라 받는다.
        """
        try:
            conn = self._get_conn()
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM reserved_orders WHERE status = 'PENDING'")
            return [dict(row) for row in cursor.fetchall()]
        except Exception as e:
            _swallowed("get_pending_reserved_orders", e)
            if strict:
                raise
            return []

    def get_completed_reserved_orders(self, start_date=None, keyword=None):
        """발동 완료되거나 취소된 예약 주문 내역 조회 (히스토리용)"""
        try:
            conn = self._get_conn()
            cursor = conn.cursor()
            q = "SELECT * FROM reserved_orders WHERE status != 'PENDING'"
            params = []
            
            if start_date:
                q += " AND created_at >= ?"
                params.append(start_date + " 00:00:00")
            if keyword:
                q += " AND (code LIKE ? OR name LIKE ?)"
                params.append(f"%{keyword}%")
                params.append(f"%{keyword}%")
                
            cursor.execute(q, params)
            return [dict(row) for row in cursor.fetchall()]
        except Exception as e:
            _swallowed("get_completed_reserved_orders", e)
            return []

    def update_reserved_order_status(self, order_id, status, odno=None, fail_reason=None):
        """예약 주문의 상태를 옮긴다. **성공 여부를 돌려준다.**

        [Fix 2026-09-06] 이 writer 만 잠금 재시도도 예외 처리도 없었다. 발주 **뒤에**
         'TRIGGERED' 를 적는 자리라, 여기서 던지면 감시 루프까지 예외가 올라가
           · 주문은 거래소에 살아 있는데
           · 상태는 PROCESSING 에 갇혀 다시는 조회되지 않고(감시는 PENDING 만 본다)
           · **주문번호(odno)가 어디에도 남지 않는다**
         는 상태가 된다([[order-id-invariant]] · 바로 위 '좀비 방지' 주석이 막으려던 것과
         같은 자리다). 다른 writer 와 같은 모양(5회 잠금 재시도 + bool)으로 맞춘다.
        """
        with self.lock:
            for attempt in range(5):
                try:
                    conn = self._get_conn()
                    cursor = conn.cursor()
                    if odno:
                        #  odno 와 발동 시각은 **함께** 적는다. 시각 없이 주문번호만 남으면
                        #  그 행은 날짜 없는 열쇠가 되어 다음 달 같은 번호의 체결에 잡힌다.
                        cursor.execute(
                            "UPDATE reserved_orders SET status=?, odno=?, triggered_at=? WHERE id=?",
                            (status, odno, datetime.now().strftime('%Y-%m-%d %H:%M:%S'), order_id))
                    elif fail_reason: cursor.execute("UPDATE reserved_orders SET status=?, fail_reason=? WHERE id=?", (status, fail_reason, order_id))
                    else: cursor.execute("UPDATE reserved_orders SET status=? WHERE id=?", (status, order_id))
                    conn.commit()
                    return True
                except sqlite3.OperationalError as e:
                    if "locked" in str(e) and attempt < 4:
                        time.sleep(0.5)
                        continue
                    logger.error(f"[DB] 예약 주문 {order_id} 상태 갱신 실패({status}): {e}")
                    return False
                except Exception as e:
                    logger.error(f"[DB] 예약 주문 {order_id} 상태 갱신 실패({status}): {e}")
                    return False
            return False
            
    def cancel_reserved_order(self, order_id, reason=None):
        """대기 중인 예약 주문 하나를 취소한다. 실제로 취소했으면 True.

        [왜 조건부인가 · 2026-09-04] 사용자 취소는 '목록을 뽑아 보여주고 → 사람이 고르고
        → 지운다'는 흐름이라 그 사이에 감시 스레드가 같은 주문을 발동시킬 수 있다.
        무조건 status='CANCELED' 로 덮으면 **거래소에는 주문이 나갔는데 기록은 취소**가 된다.
        그러면 감시자는 그 주문을 더 보지 않고(PENDING/PROCESSING 만 본다) 포지션이 관리
        밖으로 떨어진다 — 손절선이 붙을 자리를 잃는다.
        같은 사고를 권리락 일괄 취소에서 이미 겪어 그쪽은 status='PENDING' 조건을 달았다
        (test_corporate_action: '발동이 끝난 주문의 이력까지 덮어썼다'). 사용자 취소 경로
        두 곳(메뉴·텔레그램)만 남아 있었다.

        발동이 이미 시작된 주문은 건드리지 않고 False 를 돌려준다 — 호출부가 그 사실을
        사용자에게 알린다. 조용히 실패하면 '취소했다'고 믿은 채 주문이 살아 있다.
        """
        with self.lock:
            try:
                conn = self._get_conn()
                cursor = conn.cursor()
                if reason:
                    cursor.execute(
                        "UPDATE reserved_orders SET status='CANCELED', fail_reason=? "
                        "WHERE id=? AND status='PENDING'", (reason, order_id))
                else:
                    cursor.execute(
                        "UPDATE reserved_orders SET status='CANCELED' "
                        "WHERE id=? AND status='PENDING'", (order_id,))
                conn.commit()
                return cursor.rowcount > 0
            except Exception as e:
                _swallowed("cancel_reserved_order", e)
                return False

    def update_reserved_order_fields(self, order_id, **fields):
        """대기 중인 예약 주문의 편집 가능한 항목만 갱신한다 (PENDING 한정).

        [왜 화이트리스트인가] 조건 종류(condition_type)나 종목을 여기서 바꾸면
        누적 상태(lowest_price/highest_price)의 의미가 달라진다 — 트레일링 최저점을
        그대로 둔 채 조건만 바꾸면 등록한 적 없는 기준으로 발동한다.
        조건 자체를 바꾸려면 취소 후 재등록하는 것이 맞다.
        """
        allowed = {'qty', 'order_price', 'target_price', 'expire_dt'}
        sets, vals = [], []
        for k, v in fields.items():
            if k in allowed:
                sets.append(f"{k}=?")
                vals.append(v)
        if not sets:
            return False
        vals.append(order_id)
        with self.lock:
            conn = self._get_conn()
            cursor = conn.cursor()
            cursor.execute(
                f"UPDATE reserved_orders SET {', '.join(sets)} WHERE id=? AND status='PENDING'",
                tuple(vals))
            conn.commit()
            return cursor.rowcount > 0

    def update_reserved_order_lowest(self, order_id, price):
        """트레일링 매수용 최저점 추적 업데이트"""
        with self.lock:
            conn = self._get_conn()
            conn.cursor().execute("UPDATE reserved_orders SET lowest_price=? WHERE id=?", (price, order_id))
            conn.commit()
            
    def update_reserved_order_highest(self, order_id, price):
        """트레일링 매도용 최고점 추적 업데이트"""
        with self.lock:
            conn = self._get_conn()
            conn.cursor().execute("UPDATE reserved_orders SET highest_price=? WHERE id=?", (price, order_id))
            conn.commit()
            
    def cancel_reserved_orders_on_corp_action(self, code, reason):
        """권리 조정(액면분할·무상증자)이 감지된 종목의 대기 예약 주문을 전부 취소한다.

        예약 주문의 기준값은 전부 **조정 전 가격**이다 — 목표가(STOP·LIMIT·BREAKOUT)도,
        추적 극값(TRAILING_*의 highest/lowest)도 그렇다. 분할이 나면 목표가는 즉시
        도달한 것처럼 보이고 추적 극값은 폭락한 것처럼 보여, 어느 쪽이든 곧바로 오발동한다.
        보정할 방법이 없지는 않으나 **운영자가 의도한 가격 자체가 무의미해진 상황**이므로,
        시스템이 임의로 환산하지 않고 취소한 뒤 다시 걸도록 알린다.

        계좌로 좁히지 않는다 — 권리 조정은 계좌가 아니라 종목의 사건이다.
        반환: 취소된 주문 목록(알림 문구 구성용). 없으면 빈 리스트, **실패하면 None**.
         [Fix 2026-09-06] 빈 리스트는 '취소할 것이 없었다'로 읽힌다. 실패를 그렇게 읽으면
         조정 전 가격에 걸린 예약이 그대로 남아 곧바로 오발동한다 — 이 함수가 존재하는
         이유가 바로 그것을 막는 것이다.
        """
        with self.lock:
            for attempt in range(5):
                try:
                    conn = self._get_conn()
                    cursor = conn.cursor()
                    cursor.execute(
                        "SELECT id, name, order_type, qty, condition_type, target_price, "
                        "order_price FROM reserved_orders WHERE code=? AND status='PENDING'",
                        (code,))
                    rows = [dict(r) for r in cursor.fetchall()]
                    if not rows:
                        return []
                    cursor.execute(
                        "UPDATE reserved_orders SET status='CANCELED', fail_reason=? "
                        "WHERE code=? AND status='PENDING'", (reason, code))
                    conn.commit()
                    return rows
                except sqlite3.OperationalError as e:
                    if "locked" in str(e) and attempt < 4:
                        time.sleep(0.5)
                        continue
                    logger.error(f"[DB] {code} 권리 조정 예약 일괄 취소 실패: {e}")
                    return None
                except Exception as e:
                    logger.error(f"[DB] {code} 권리 조정 예약 일괄 취소 실패: {e}")
                    return None
            return None

    def get_pyramid_count(self, code):
        """증액(피라미딩) 횟수. 조회 실패는 -1 — '0회'와 구분해야 한다.

        [왜 구분하는가] 호출부는 횟수를 모를 때 증액을 **보류**해야 한다. 모르는 것을
        0으로 읽으면 상한을 넘겨 계속 증액되고, 한 종목이 계좌를 삼킨다.
        """
        try:
            cur = self._get_conn().cursor()
            cur.execute("SELECT pyramid_count FROM trailing_stops WHERE code=?", (code,))
            row = cur.fetchone()
            return int(row["pyramid_count"] or 0) if row else 0
        except Exception as e:
            logger.error(f"[DB] 증액 횟수 조회 실패({code}): {e}")
            return -1

    def bump_pyramid_count(self, code, expected):
        """증액 횟수를 expected+1로 올린다. 성공 여부를 돌려준다.

        주문을 내기 **전에** 호출한다 — 기록이 안 되면 주문도 내지 않는다. 반대 순서면
        '주문은 나갔는데 횟수는 그대로'가 되어 다음 주기에 같은 증액이 또 나간다.
        기록만 되고 주문이 실패하면 증액 기회를 하나 잃을 뿐이라, 이쪽이 안전한 방향이다.

        [단조 조건 · 2026-09-05] 종전 SQL 은 `pyramid_count = excluded.pyramid_count` 를
         **조건 없이** 썼다. expected 를 인자로 받으면서 아무 데도 쓰지 않아, 이름과 달리
         비교-교환이 아니었다. 호출부는 get_pyramid_count 로 읽고 → 여러 게이트를 지나 →
         여기서 쓴다. 그 사이에 값이 올라가 있으면 이 쓰기가 그것을 **덮어 내린다**
         (lost update). 횟수가 뒤로 가면 상한이 한 칸 늘어나고, 증액은 보유수량의 50%씩
         커지므로 그 한 칸이 그대로 노출로 남는다.

         엄격한 CAS(`= expected`)는 쓸 수 없다 — 구 버전 포지션은 사유 문자열에서 읽은
         legacy_count 로 0인 행을 3 으로 올리는 정당한 경로가 있다(trader.py). 대신 같은
         표의 최고가 갱신과 같은 **단조 조건**을 쓴다: 올라가는 쓰기만 받는다.
         조건에 걸려 아무 행도 안 바뀌면 False 다 — 호출부는 그때 증액을 보류한다.
        """
        with self.lock:
            for attempt in range(5):
                try:
                    conn = self._get_conn()
                    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    cur = conn.execute(
                        "INSERT INTO trailing_stops (code, highest_price, update_time, pyramid_count) "
                        "VALUES (?, 0.0, ?, ?) "
                        "ON CONFLICT(code) DO UPDATE SET pyramid_count=excluded.pyramid_count "
                        "WHERE COALESCE(trailing_stops.pyramid_count, 0) < excluded.pyramid_count",
                        (code, now_str, int(expected) + 1))
                    conn.commit()
                    if cur.rowcount == 0:
                        #  누군가 먼저 올렸다(또는 이미 더 크다). 덮어 내리지 않고 물러선다.
                        logger.warning(
                            f"[DB] 증액 횟수 기록 거부({code}): {int(expected) + 1}차로 쓰려 했으나 "
                            f"기록이 이미 그 이상입니다 — 다른 경로가 먼저 올렸을 수 있습니다.")
                        return False
                    return True
                except sqlite3.OperationalError as e:
                    if "locked" in str(e) and attempt < 4:
                        time.sleep(0.5)
                        continue
                    self._note_write_failure("증액 횟수", f"{code} → {int(expected) + 1}", e)
                    return False
                except Exception as e:
                    self._note_write_failure("증액 횟수", f"{code} → {int(expected) + 1}", e)
                    return False
            return False

    def get_corp_action_ref(self, code):
        """(기준일, 기준종가, 출처). 기록이 없으면 ("", 0.0, "")."""
        with self.lock:
            try:
                cur = self._get_conn().cursor()
                cur.execute("SELECT ref_date, ref_close, source FROM corp_action_refs WHERE code=?",
                            (code,))
                row = cur.fetchone()
                if not row:
                    return "", 0.0, ""
                return row['ref_date'] or "", float(row['ref_close'] or 0.0), row['source'] or ""
            except Exception:
                return "", 0.0, ""

    def save_corp_action_ref(self, code, ref_date, ref_close, source):
        """권리 조정 감시 기준점을 갱신한다(무조건 덮어쓴다)."""
        with self.lock:
            for attempt in range(5):
                try:
                    conn = self._get_conn()
                    conn.execute(
                        "INSERT INTO corp_action_refs (code, ref_date, ref_close, source, updated_at) "
                        "VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP) "
                        "ON CONFLICT(code) DO UPDATE SET ref_date=excluded.ref_date, "
                        "ref_close=excluded.ref_close, source=excluded.source, "
                        "updated_at=CURRENT_TIMESTAMP",
                        (code, ref_date, float(ref_close), source))
                    conn.commit()
                    return True
                except sqlite3.OperationalError as e:
                    if "locked" in str(e) and attempt < 4:
                        time.sleep(0.5)
                        continue
                    logger.warning(f"[DB] {code} 권리 조정 기준점 저장 실패 — 기준점이 "
                                   f"옛 날짜로 남습니다(다음 주기에 다시 시도): {e}")
                    return False
                except Exception as e:
                    logger.warning(f"[DB] {code} 권리 조정 기준점 저장 실패 — 기준점이 "
                                   f"옛 날짜로 남습니다(다음 주기에 다시 시도): {e}")
                    return False
            return False

    def cancel_reserved_sell_orders(self, cano, acnt, code):
        """특정 계좌/종목의 대기 중인 예약 매도 주문을 일괄 취소 처리 (전량 매도 시)"""
        with self.lock:
            for attempt in range(5):
                try:
                    conn = self._get_conn()
                    cursor = conn.cursor()
                    cursor.execute('''
                        UPDATE reserved_orders 
                        SET status='CANCELED', fail_reason='수동/자동 전량 매도로 인한 예약 자동 취소' 
                        WHERE cano=? AND acnt=? AND code=? AND order_type='sell' AND status='PENDING'
                    ''', (cano, acnt, code))
                    updated = cursor.rowcount
                    conn.commit()
                    return updated
                except sqlite3.OperationalError as e:
                    if "locked" in str(e) and attempt < 4:
                        time.sleep(0.5)
                        continue
                    logger.error(f"[DB] {code} 예약 매도 일괄 취소 실패: {e}")
                    return None
                except Exception as e:
                    logger.error(f"[DB] {code} 예약 매도 일괄 취소 실패: {e}")
                    return None
            return None
            
    def cancel_reserved_buy_orders(self, cano, acnt, code):
        """특정 계좌/종목의 대기 중인 예약 매수 주문을 일괄 취소 처리 (신규 매수 시 중복 방지)

        반환: 취소한 건수. **실패하면 None** — 0(취소할 것이 없었다)과 갈라야 한다.
         [Fix 2026-09-06] 종전에는 실패도 0 이었다. 이 함수의 존재 이유가 '중복 진입
         방지'인데, 실패가 '취소할 예약이 없었다'로 읽히면 남아 있는 예약 매수가 나중에
         그대로 발동해 **같은 종목에 두 번째 포지션**이 생긴다. 포지션이 두 배가 되면
         손절폭·변동성 한도·포트폴리오 히트 캡이 한꺼번에 무의미해진다.
        """
        with self.lock:
            for attempt in range(5):
                try:
                    conn = self._get_conn()
                    cursor = conn.cursor()
                    cursor.execute('''
                        UPDATE reserved_orders 
                        SET status='CANCELED', fail_reason='수동/자동 매수로 인한 예약 매수 자동 취소' 
                        WHERE cano=? AND acnt=? AND code=? AND order_type='buy' AND status='PENDING'
                    ''', (cano, acnt, code))
                    updated = cursor.rowcount
                    conn.commit()
                    return updated
                except sqlite3.OperationalError as e:
                    if attempt < 4:
                        time.sleep(0.5)
                        continue
                    logger.error(f"[DB] {code} 예약 매수 일괄 취소 실패: {e}")
                    return None
                except Exception as e:
                    logger.error(f"[DB] {code} 예약 매수 일괄 취소 실패: {e}")
                    return None
            return None

    def cancel_other_reserved_orders(self, triggered_id, cano, acnt, code,
                                     reason='동일 종목의 다른 예약 매매 발동으로 인한 자동 취소'):
        """특정 예약 주문이 발동되었을 때, 동일 계좌/종목의 나머지 대기 중인 예약 주문을 일괄 취소

        reason: 취소 사유. 발동 외의 일괄 취소(보유 소멸 등)에서 사유가 '다른 예약 발동'으로
                잘못 남으면 나중에 이력만 보고는 왜 취소됐는지 알 수 없다.
        """
        with self.lock:
            for attempt in range(5):
                try:
                    conn = self._get_conn()
                    cursor = conn.cursor()
                    cursor.execute('''
                        SELECT * FROM reserved_orders 
                        WHERE cano=? AND acnt=? AND code=? AND id != ? AND status='PENDING'
                    ''', (cano, acnt, code, triggered_id))
                    targets = [dict(row) for row in cursor.fetchall()]
                    
                    if targets:
                        cursor.execute('''
                            UPDATE reserved_orders 
                            SET status='CANCELED', fail_reason=? 
                            WHERE cano=? AND acnt=? AND code=? AND id != ? AND status='PENDING'
                        ''', (reason, cano, acnt, code, triggered_id))
                        conn.commit()
                    return targets
                except sqlite3.OperationalError as e:
                    if "locked" in str(e) and attempt < 4:
                        time.sleep(0.5)
                        continue
                    logger.error(f"[DB] {code} 형제 예약 일괄 취소 실패: {e}")
                    return None
                except Exception as e:
                    logger.error(f"[DB] {code} 형제 예약 일괄 취소 실패: {e}")
                    return None
            return None

# 전역 인스턴스
db = DBManager()

#  [Fix 2026-09-08] 종전에는 여기서 `atexit.register(db.run_vacuum)` 를 걸었다.
#   그 등록은 **본체에서는 한 번도 돌지 않고, 본체가 아닌 프로세스에서만 돌았다.**
#
#   · main.py 는 `os._exit(0)` 으로 끝난다 — atexit 를 통째로 건너뛴다(main.py 주석이
#     그 사실을 명시한다). 종료 시 정리는 이미 종료 절차 4/4 에서 run_vacuum() 을
#     직접 불러 한다. 즉 본체에는 이 등록이 필요 없었다.
#   · 반대로 이 모듈을 **import 하기만 한** 프로세스는 정상 종료하므로 atexit 가 돈다.
#     tools/audit_*.py 전부, 일회성 스크립트, `python -c` 한 줄이 여기에 해당한다.
#
#   run_vacuum 은 이름과 달리 읽기 작업이 아니다 — trades 와 signal_ledger 에서
#   보존기간 밖 행을 DELETE 하고 VACUUM 으로 파일을 통째로 다시 쓴다. 그래서 분석용
#   도구를 한 번 돌릴 때마다 운영 원장이 깎였고, 신호 원장([[signal-ledger-observability]])
#   은 감사 증거인데 그 보존 시계가 매매와 무관한 실행으로 전진했다. 운영기가 라즈베리
#   파이 SD 카드라 전체 재기록의 대가도 싸지 않다.
#
#   정리는 **의도한 종료 경로에서만** 한다. 지우는 일을 부수효과로 두지 않는다.
#   (모듈을 읽는 것과 원장을 고치는 것은 다른 일이다 — 부르지 않은 쓰기는 걸지 않는다.)
