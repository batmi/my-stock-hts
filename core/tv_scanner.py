# tv_scanner.py
"""트레이딩뷰 스캐너(scanner.tradingview.com) 호출을 한 곳으로 모은다.

[왜 · 2026-12-22] 트레이딩뷰가 프로그램의 스캐너 요청을 한동안 403 으로 거부했다(21:07~21:24 관측,
 21:31 에는 정상). 종전에는 자리마다 따로 물어 '전체 스캔' 한 번에 10번, 미국 종목 시세는 종목마다
 한 번씩 거부당할 요청을 보냈다. 한 번 거부되면 BLOCK_SEC 동안 네트워크에 나가지 않고 바로
 ScannerBlocked 를 낸다 — 시세·종목명 호출부는 그대로 다음 원천(yfinance)으로 넘어간다.
 운용자가 직접 고른 검색(메뉴 6-2·/scan)은 거부된 기억과 상관없이 묻는다(asked_by_user). 언제 풀릴지
 모르는데 막아 두면, 풀린 뒤에도 검색을 못 쓴다.
"""
import time

BLOCK_SEC = 600
_blocked_until = 0.0        # time.time() 기준. 0 이면 거부된 적 없음


class ScannerBlocked(Exception):
    """트레이딩뷰가 요청을 거부했다(403). '조건에 맞는 종목이 없다'도 일시 오류도 아니다."""

    def __init__(self):
        super().__init__("트레이딩뷰가 프로그램의 종목 검색 요청을 거부했습니다(403). "
                         "일시적일 수 있으니 잠시 뒤 다시 검색해 주세요.")


def fetch(call, asked_by_user=False):
    """스캐너를 부르는 함수(call)를 실행해 그 결과를 돌려준다.

    403 이면 ScannerBlocked. 그 밖의 예외(타임아웃 등)는 그대로 올린다.
    asked_by_user: 거부된 지 얼마 안 됐어도 묻는다. 성공하면 다른 자리의 멈춤도 풀린다.
    """
    global _blocked_until
    if not asked_by_user and time.time() < _blocked_until:
        raise ScannerBlocked()
    try:
        result = call()
    except Exception as e:
        if getattr(getattr(e, 'response', None), 'status_code', None) != 403:
            raise
        _blocked_until = time.time() + BLOCK_SEC
        raise ScannerBlocked() from None
    _blocked_until = 0.0
    return result
