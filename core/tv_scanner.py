# tv_scanner.py
"""트레이딩뷰 스캐너(scanner.tradingview.com) 호출을 한 곳으로 모은다.

[왜 · 2026-12-22] 트레이딩뷰가 프로그램의 스캐너 요청을 403 으로 거부하기 시작했다(웹 화면은 정상).
 거부는 다시 물어도 풀리지 않는데, 종전에는 자리마다 따로 물어 '전체 스캔' 한 번에 10번, 미국 종목
 시세는 종목마다 한 번씩 거부당할 요청을 보냈다. 한 번 거부되면 BLOCK_SEC 동안 네트워크에 나가지 않고
 바로 ScannerBlocked 를 낸다 — 시세·종목명 호출부는 그대로 다음 원천(yfinance)으로 넘어간다.
"""
import time

BLOCK_SEC = 3600
_blocked_until = 0.0        # time.time() 기준. 0 이면 거부된 적 없음


class ScannerBlocked(Exception):
    """트레이딩뷰가 요청을 거부했다(403). '조건에 맞는 종목이 없다'도 일시 오류도 아니다."""

    def __init__(self):
        retry_at = time.strftime('%H:%M', time.localtime(_blocked_until))
        super().__init__("트레이딩뷰가 프로그램의 종목 검색 요청을 거부했습니다(403). "
                         f"{retry_at} 이후에 다시 시도합니다. 웹 스크리너는 그대로 쓸 수 있습니다.")


def fetch(call):
    """스캐너를 부르는 함수(call)를 실행해 그 결과를 돌려준다.

    403 이면 ScannerBlocked. 그 밖의 예외(타임아웃 등)는 그대로 올린다.
    """
    global _blocked_until
    if time.time() < _blocked_until:
        raise ScannerBlocked()
    try:
        return call()
    except Exception as e:
        if getattr(getattr(e, 'response', None), 'status_code', None) != 403:
            raise
        _blocked_until = time.time() + BLOCK_SEC
        raise ScannerBlocked() from None
