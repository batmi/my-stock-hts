import glob
import html
import ipaddress
import logging
import os
import re
import threading
import time
from datetime import datetime
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit

import config

logger = logging.getLogger(__name__)

# ==========================================================
# [웹서버] 차트 갤러리 — 같은 프로세스의 데몬 스레드로 돈다
# ==========================================================
#  [왜 subprocess 가 아닌가 · 2026-08-29]
#   ① 규약 — 실행 중 기능이 tools/ 스크립트를 subprocess 로 띄우면 안 된다. 로직은
#      modules/ 에 두고 CLI(tools/web_server.py)가 그것을 쓰는 얇은 껍데기여야 한다.
#   ② 메모리 — 파이썬 인터프리터를 하나 더 띄우면 1GB 라즈베리파이에서 RSS 15~30MB 를
#      더 먹는다. 스레드로 돌리면 서버 객체는 수 KB 다. 종전에 '차트 렌더링 중 웹서버를
#      죽여 메모리를 회수'하던 장치는 그 두 번째 인터프리터를 겨냥한 것이었는데, 회수
#      대상이 사라졌으므로 함께 걷어낸다(그 장치는 갤러리를 보는 중에 접속이 끊기는
#      부작용이 있었고, 스레드 간 락도 없었다).
#   ③ 종료 — daemon 스레드라 os._exit 로 끊어도 남지 않는다. terminate/kill 이 필요 없다.
#
#  [os.chdir 를 쓰지 않는다] SimpleHTTPRequestHandler 의 directory= 인자로 서빙 경로를
#   준다. 같은 프로세스에서 chdir 하면 상대경로를 쓰는 다른 모듈이 전부 흔들린다.
_server = None
_server_thread = None
_server_lock = threading.RLock()
_stopping = False          # stop_web_server 가 의도적으로 내리는 중인가
_restarts = 0              # 예기치 않은 종료 뒤 되살린 횟수(세션 누적)

# 서버 루프가 스스로 죽었을 때 되살리는 횟수 상한.
#  [왜 필요한가 · 2026-08-29] 실운영(라즈베리파이)에서 웹서버가 종료되는 일이 있었다.
#  원인은 300 DPI 차트 렌더링의 메모리 폭주로 리눅스 OOM Killer 가 **별도 프로세스였던**
#  웹서버를 죽인 것이었고, 당시엔 bash `while true` 래퍼로 되살렸다.
#  이제 웹서버는 같은 프로세스의 스레드라 OS 가 이것만 따로 죽일 수는 없다. 하지만
#  소켓 오류 등으로 루프가 빠져나올 수는 있고, 그때 조용히 사라지면 증상이 똑같다.
#  들키지 않는 죽음을 없애기 위해 경고를 남기고 되살린다. 무한 재시도는 하지 않는다 —
#  포트를 뺏겼거나 구조적 문제라면 로그만 시끄러워진다.
MAX_SERVER_RESTARTS = 5


_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_CSP_HEADER = (
    "default-src 'self'; "
    "img-src 'self' data:; "
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
    "font-src 'self' https://fonts.gstatic.com; "
    "script-src 'self' 'unsafe-inline'; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "frame-ancestors 'none'"
)


def _is_loopback_ip(addr):
    if not addr:
        return False
    s = str(addr).strip().strip("[]").split("%", 1)[0]
    if s.lower() == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(s)
    except ValueError:
        return False
    if ip.is_loopback:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        return ip.ipv4_mapped.is_loopback
    return False


def _parse_host_header(host_header):
    if not host_header:
        return None
    raw = host_header.strip()
    if not raw or any(ch in raw for ch in ("/", "\\", "@", " ", "\t", "\r", "\n")):
        return None
    try:
        parsed = urlsplit(f"//{raw}")
        if not parsed.hostname:
            return None
        return parsed.hostname.lower(), parsed.port
    except ValueError:
        return None


class ChartRequestHandler(SimpleHTTPRequestHandler):
    # 브라우저가 연결(Keep-Alive)만 맺어두고 요청을 보내지 않을 때 소켓을 회수한다.
    timeout = 5

    def __init__(self, *args, **kwargs):
        kwargs.setdefault('directory', config.CHART_DIR)
        super().__init__(*args, **kwargs)

    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", _CSP_HEADER)
        super().end_headers()

    def log_message(self, fmt, *args):
        # 기본 구현은 stderr 로 직접 찍어 rich 화면을 깨뜨린다. 로거로 돌린다.
        logger.debug("[webchart] " + (fmt % args))

    def _validate_delete_request(self):
        """CSRF/DNS rebinding 방지: 로컬 바인딩 시 루프백·Host·Origin·Sec-Fetch-Site 를 검증한다."""
        server_addr = getattr(self.server, "server_address", None)
        bound_host = str(server_addr[0]) if server_addr else ""
        bound_local = _is_loopback_ip(bound_host)
        client_ip = self.client_address[0] if self.client_address else ""

        if bound_local and not _is_loopback_ip(client_ip):
            return False, "forbidden client"

        host_header = self.headers.get("Host")
        host_info = _parse_host_header(host_header) if host_header else None
        if host_header is not None and host_info is None:
            return False, "invalid host"
        if bound_local:
            if host_info is None or host_info[0] not in _LOOPBACK_HOSTS:
                return False, "untrusted host"
        elif bound_host and bound_host not in ("0.0.0.0", "::"):
            if host_info is None or host_info[0] != bound_host.lower():
                return False, "untrusted host"

        sec_fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sec_fetch_site and sec_fetch_site not in ("same-origin", "none"):
            return False, "cross-site request"

        origin = self.headers.get("Origin")
        if origin is not None:
            origin_raw = origin.strip()
            if not origin_raw or origin_raw.lower() == "null":
                return False, "untrusted origin"
            parsed_origin = urlsplit(origin_raw)
            scheme = parsed_origin.scheme.lower()
            try:
                origin_port = parsed_origin.port
            except ValueError:
                return False, "untrusted origin"
            if scheme not in ("http", "https") or not parsed_origin.hostname or host_info is None:
                return False, "untrusted origin"
            default_port = 443 if scheme == "https" else 80
            orig_eff = origin_port if origin_port is not None else default_port
            host_eff = host_info[1] if host_info[1] is not None else default_port
            if parsed_origin.hostname.lower() != host_info[0] or orig_eff != host_eff:
                return False, "untrusted origin"

        return True, "ok"

    def do_DELETE(self):
        """갤러리 카드의 ✕ — chart/ 바로 아래 *.png 하나를 지운다(썸네일 포함) 뒤 인덱스를 다시 만든다.

        경로는 **파일명 하나**만 받는다(디렉터리 구분자·상위 참조·다른 확장자는 404). 실제로 지우기
        전에 심볼릭 링크를 거부하고 realpath 가 chart/ 안인지 다시 확인한다.
        """
        if not getattr(config, 'WEBCHART_ALLOW_DELETE', False):
            self.send_error(403, "delete disabled")
            return
        trusted, reason = self._validate_delete_request()
        if not trusted:
            self.send_error(403, reason)
            return
        name = _delete_target_name(self.path)
        if name is None:
            self.send_error(404)
            return
        ok, msg = delete_chart_file(self.directory, name)
        if not ok:
            self.send_error(404 if msg == "not found" else 500, msg)
            return
        self.send_response(204)
        self.end_headers()

    def do_GET(self):
        if not self._send_icon(head_only=False):
            super().do_GET()

    def do_HEAD(self):
        if not self._send_icon(head_only=True):
            super().do_HEAD()

    def _send_icon(self, head_only):
        """파비콘 경로면 응답하고 True. 아니면 False(일반 파일 서빙으로 넘긴다)."""
        route = _ICON_ROUTES.get(urlsplit(self.path).path)
        if route is None:
            return False
        ctype, make = route
        body = make()
        if body is None:
            self.send_error(404)
            return True
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=86400")
        self.end_headers()
        if not head_only:
            self.wfile.write(body)
        return True


# ==========================================================
# [파비콘 · 2026-12-06] 대시보드 배경 위에 오르는 꺾은선과 그 아래 영역(가로 격자 세 줄, 끝점 강조)
# ==========================================================
#  종전에는 📈 이모지를 SVG 글자로 넣은 data: URI 하나였다. Safari 는 SVG 파비콘을 쓰지 않고
#  /favicon.ico 를 찾는데 서버가 404 를 냈고, 이모지 글꼴이 없는 환경에서는 빈 칸이 됐다.
#  모양은 아래 도형 목록 한 곳에서 정하고 SVG·PNG·ICO 를 모두 여기서 만든다. 파일로 chart/ 에 쓰지
#  않는다 — 갤러리가 chart/*.png 를 차트로 올리기 때문이다. 래스터는 처음 요청 때 한 번 그려 메모리에 둔다.
#  캔들·이평선·거래량을 담은 후보는 16px(탭 크기)에서 뭉개져 고르지 않았다(사용자 선택).
_ICON_BG = "#0f172a"                 # 대시보드 --bg-color
_ICON_ACCENT = "#38bdf8"             # 대시보드 --accent
_ICON_AREA = "#1b4968"               # 강조색 30% 를 배경 위에 미리 섞은 색(SVG·PIL 이 같은 색을 내도록 불투명)
_ICON_GRID = "#1e293b"
_ICON_LINE = ((4, 23), (10, 17), (15, 20), (21, 11), (27.5, 6))
#  32칸 격자의 도형 목록 — 배경은 그리는 쪽이 따로 깐다(iOS 홈 화면용은 둥글리지 않는다).
_ICON_SHAPES = (
    *(("line", ((4, y), (28, y)), 0.7, _ICON_GRID) for y in (9, 16, 23)),
    ("poly", _ICON_LINE + ((27.5, 27), (4, 27)), _ICON_AREA),
    ("line", _ICON_LINE, 2.2, _ICON_ACCENT),
    ("dot", (27.5, 6), 2.4, _ICON_ACCENT),
)


def _pts(points):
    return " ".join(f"{x},{y}" for x, y in points)


def favicon_svg():
    parts = ['<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">',
             f'<rect width="32" height="32" rx="7" fill="{_ICON_BG}"/>']
    for kind, geo, *rest in _ICON_SHAPES:
        if kind == "line":
            width, color = rest
            parts.append(f'<polyline points="{_pts(geo)}" fill="none" stroke="{color}" stroke-width="{width}" '
                         f'stroke-linecap="round" stroke-linejoin="round"/>')
        elif kind == "poly":
            parts.append(f'<polygon points="{_pts(geo)}" fill="{rest[0]}"/>')
        elif kind == "dot":
            r, color = rest
            parts.append(f'<circle cx="{geo[0]}" cy="{geo[1]}" r="{r}" fill="{color}"/>')
    parts.append('</svg>')
    return "".join(parts).encode("utf-8")


def _icon_image(size, rounded):
    """size px 래스터(PIL Image). 4배로 그려 줄여 가장자리를 부드럽게 한다. Pillow 가 없으면 None."""
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return None
    k = size * 4 / 32
    img = Image.new("RGBA", (size * 4, size * 4), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((0, 0, size * 4 - 1, size * 4 - 1), radius=int(7 * k) if rounded else 0, fill=_ICON_BG)
    for kind, geo, *rest in _ICON_SHAPES:
        if kind == "line":
            width, color = rest
            pts = [(x * k, y * k) for x, y in geo]
            d.line(pts, fill=color, width=max(1, round(width * k)), joint="curve")
            for x, y in (pts[0], pts[-1]):          # 둥근 끝(SVG stroke-linecap="round")
                r = width * k / 2
                d.ellipse((x - r, y - r, x + r, y + r), fill=color)
        elif kind == "poly":
            d.polygon([(x * k, y * k) for x, y in geo], fill=rest[0])
        elif kind == "dot":
            r, color = rest
            d.ellipse(((geo[0] - r) * k, (geo[1] - r) * k, (geo[0] + r) * k, (geo[1] + r) * k), fill=color)
    return img.resize((size, size), Image.LANCZOS)


_icon_cache = {}
_icon_cache_lock = threading.Lock()


def _cached_icon(key, build):
    with _icon_cache_lock:
        if key not in _icon_cache:
            try:
                _icon_cache[key] = build()
            except Exception as e:      # noqa: BLE001 - 아이콘 실패는 404 로 끝낸다(페이지는 산다)
                logger.debug(f"[webchart] 파비콘 생성 실패({key}): {e}")
                _icon_cache[key] = None
        return _icon_cache[key]


def _png_bytes(size, rounded):
    import io
    img = _icon_image(size, rounded)
    if img is None:
        return None
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _ico_bytes():
    import io
    img = _icon_image(64, rounded=True)
    if img is None:
        return None
    buf = io.BytesIO()
    img.save(buf, format="ICO", sizes=[(16, 16), (32, 32), (48, 48)])
    return buf.getvalue()


#  홈 화면 아이콘(iOS)은 기기가 모서리를 깎으므로 둥글리지 않고 꽉 채운다.
_ICON_ROUTES = {
    "/favicon.svg": ("image/svg+xml", lambda: _cached_icon("svg", favicon_svg)),
    "/favicon.ico": ("image/x-icon", lambda: _cached_icon("ico", _ico_bytes)),
    "/apple-touch-icon.png": ("image/png", lambda: _cached_icon("apple", lambda: _png_bytes(180, False))),
    "/apple-touch-icon-precomposed.png": ("image/png", lambda: _cached_icon("apple", lambda: _png_bytes(180, False))),
}


def _delete_target_name(raw_path):
    """'/<name>.png' → 'name.png'. 규약 밖이면 None. URL 인코딩을 풀고 파일명 하나만 남긴다."""
    name = unquote(urlsplit(raw_path).path.lstrip("/"))
    if not name or name != os.path.basename(name) or "/" in name or "\\" in name:
        return None
    if name in (".", "..") or not name.lower().endswith(".png"):
        return None
    return name


def delete_chart_file(chart_dir, name):
    """chart_dir 바로 아래의 name(.png) 과 그 썸네일을 지우고 index.html 을 다시 만든다.

    (성공, 메시지). 원본이 없거나 심볼릭 링크면 (False, 'not found'). 썸네일 삭제 실패는 성공을 막지
    않는다(다음 인덱스 생성이 고아 썸네일을 걷어낸다).
    """
    if not name or name != os.path.basename(name) or "/" in name or "\\" in name:
        return False, "not found"
    if name in (".", "..") or not name.lower().endswith(".png"):
        return False, "not found"
    root = os.path.realpath(chart_dir)
    candidate = os.path.join(root, name)
    if os.path.islink(candidate):
        return False, "not found"
    target = os.path.realpath(candidate)
    try:
        if os.path.commonpath([root, target]) != root or os.path.dirname(target) != root:
            return False, "not found"
    except ValueError:
        return False, "not found"
    try:
        os.remove(target)
    except FileNotFoundError:
        return False, "not found"
    except OSError as e:
        logger.warning(f"[webchart] 차트 삭제 실패({name}): {e}")
        return False, "remove failed"
    thumb_dir = os.path.join(root, THUMB_DIRNAME)
    thumb_candidate = os.path.join(thumb_dir, name)
    if not os.path.islink(thumb_dir) and not os.path.islink(thumb_candidate):
        thumb_root = os.path.realpath(thumb_dir)
        thumb_target = os.path.realpath(thumb_candidate)
        try:
            if (os.path.commonpath([thumb_root, thumb_target]) == thumb_root
                    and os.path.dirname(thumb_target) == thumb_root):
                os.remove(thumb_target)
        except (OSError, ValueError):
            pass
    logger.info(f"[webchart] 갤러리에서 차트 삭제: {name}")
    try:
        update_chart_index(root)
    except Exception as e:      # noqa: BLE001 - 지우기는 끝났다. 인덱스는 다음 렌더가 다시 만든다.
        logger.warning(f"[webchart] 삭제 뒤 인덱스 재생성 실패: {e}")
    return True, "ok"


def _serve_forever(httpd, started):
    """서버 루프. 예외를 삼켜 처리되지 않은 스레드 예외를 만들지 않는다.

    stop 이 소켓을 먼저 닫으면 여기서 OSError 가 나는데, 그건 정상 종료 경로다.
    의도한 종료가 아니면 **경고를 남기고 되살린다** — 조용히 사라지면 사용자에게는
    '웹서버가 또 죽었다'로만 보이고 원인이 어디에도 남지 않는다.
    """
    global _restarts
    crashed = None
    try:
        started.set()
        # poll_interval 은 shutdown() 요청을 알아채는 주기다 — 종료 지연의 상한이 된다.
        #  0.5s 면 종료 때마다 0.5s 를 기다린다. 0.2s 로 줄여도 깨어나는 횟수는 초당 5회라
        #  라즈베리파이에서도 무시할 수 있다.
        httpd.serve_forever(poll_interval=0.2)
    except Exception as e:
        crashed = e

    with _server_lock:
        # 의도적 종료(stop_web_server)면 여기서 끝이다.
        if _stopping or _server is not httpd:
            if crashed:
                logger.debug(f"[webchart] 서버 루프 종료(정상 경로): {crashed}")
            return
        if _restarts >= MAX_SERVER_RESTARTS:
            logger.error(f"[webchart] 서버가 {_restarts}회 되살아난 뒤 또 멈췄습니다 — 재시작을 중단합니다: {crashed}")
            return
        _restarts += 1

    logger.warning(f"[webchart] 서버 루프가 예기치 않게 멈춰 되살립니다 "
                   f"({_restarts}/{MAX_SERVER_RESTARTS}): {crashed}")
    _restart_after_crash(httpd)


def _restart_after_crash(dead):
    """죽은 서버를 정리하고 같은 주소로 다시 띄운다."""
    global _server, _server_thread
    with _server_lock:
        if _server is not dead:
            return
        addr = dead.server_address
        _server = _server_thread = None
    try:
        dead.server_close()
    except Exception:
        pass
    start_web_server(port=addr[1], host=addr[0])


def _safe_shutdown(httpd):
    try:
        httpd.shutdown()
    except Exception as e:
        logger.debug(f"[webchart] shutdown 실패: {e}")


def start_web_server(port=None, host=None):
    """차트 갤러리 웹서버를 백그라운드 스레드로 띄운다. 이미 떠 있으면 아무것도 하지 않는다.

    성공 여부를 돌려준다 — 포트 충돌(EADDRINUSE)이면 False 이고, 호출부는 안내를 바꾼다.
    """
    global _server, _server_thread
    with _server_lock:
        if _server is not None:
            return True

        port = int(config.WEBCHART_PORT if port is None else port)
        host = config.WEBCHART_HOST if host is None else host
        try:
            httpd = ThreadingHTTPServer((host, port), ChartRequestHandler)
        except OSError as e:
            config.console.print(
                f"\n[red]차트 웹서버 구동 실패 ({host}:{port}) — {e}[/red]\n"
                f"[dim]   다른 포트를 쓰려면 WEBCHART_PORT 환경변수를 지정하세요.[/dim]")
            return False
        except Exception as e:
            config.console.print(f"\n[red]차트 웹서버 구동 실패: {e}[/red]")
            return False

        httpd.daemon_threads = True
        started = threading.Event()
        thread = threading.Thread(target=_serve_forever, args=(httpd, started),
                                  name="webchart-server", daemon=True)
        thread.start()
        # [중요] serve_forever 가 실제로 루프에 들어갈 때까지 기다린다.
        #  CPython 문서: "shutdown() must be called while serve_forever() is running in a
        #  different thread otherwise it will deadlock." 루프 진입 전에 stop 이 들어오면
        #  shutdown() 이 영영 셋되지 않는 이벤트를 기다린다 — 실측으로 재현된다
        #  (start 직후 stop 을 반복하면 수십 회 안에 걸린다). 종료 경로(atexit)가 멈추면
        #  프로그램이 안 죽으므로 여기서 막는다.
        started.wait(timeout=5)
        _server, _server_thread = httpd, thread
        logger.info(f"[webchart] 차트 웹서버 시작: http://{host}:{port}/ ({config.CHART_DIR})")
        return True


def stop_web_server():
    """웹서버를 멈춘다. 핸들러 스레드 안에서 부르면 안 된다(shutdown 이 자기 자신을 기다린다).

    **어떤 경우에도 막히지 않는다.** shutdown() 은 serve_forever 가 루프에 들어가 있어야만
    돌아오므로(위 start 주석 참조), 별도 스레드에서 부르고 시간을 묶는다. 그 뒤 소켓을
    닫으면 아직 루프에 못 들어간 serve_forever 도 곧바로 빠져나오며 대기가 풀린다.
    종료 경로(atexit·os._exit 직전)가 여기서 멈추면 프로그램이 죽지 않는다.
    """
    global _server, _server_thread, _stopping
    with _server_lock:
        if _server is None:
            return
        srv, thread = _server, _server_thread
        _server = _server_thread = None
        _stopping = True

    stopper = threading.Thread(target=_safe_shutdown, args=(srv,),
                               name="webchart-stop", daemon=True)
    stopper.start()
    stopper.join(timeout=3)

    try:
        srv.server_close()
    except Exception as e:
        logger.debug(f"[webchart] server_close 실패: {e}")
    if thread is not None:
        thread.join(timeout=3)

    with _server_lock:
        _stopping = False


def is_web_server_running():
    with _server_lock:
        return _server is not None


def web_server_url():
    """안내 문구용 접속 주소. 0.0.0.0 바인딩은 그대로 보여주면 붙을 수 없으므로 바꿔 적는다."""
    host = config.WEBCHART_HOST
    if host in ("0.0.0.0", "::", ""):
        host = "<이 서버의 IP>"
    return f"http://{host}:{config.WEBCHART_PORT}/"


# ==========================================================
# [종목명] 갤러리 카드 제목 — 코드당 1회만 외부를 조회한다
# ==========================================================
#  [왜 캐시가 필요한가 · 2026-08-29] api.get_stock_name_by_code 는 캐시가 없어
#   국내는 네이버 금융에 HTTP GET, 해외는 TradingView Screener 질의를 매번 날린다.
#   인덱스는 차트를 한 장 그릴 때마다 다시 쓰이므로, 캐시가 없으면 chart/ 안의
#   **PNG 개수만큼** 외부 요청이 나간다. 텔레그램 /chart 는 폴링 스레드에서 이 경로를
#   타므로 봇이 그 시간만큼 멈춘다(라즈베리파이).
#  순서: ① 관심종목(stock.json) — 네트워크 0회 → ② KIS 마스터 — 네트워크 0회
#        → ③ 외부 조회 1회 → ④ 결과를 코드에 못박음.
#
#  [실패는 잠깐만 캐시한다 · 2026-09-13] 종전에는 실패(None)도 영구 캐시했다. 그런데
#   기동 직후 첫 인덱스는 관심종목이 아직 로드되기 **전**에 만들어지고(main.py 의
#   --webchart 초기 빌드가 preflight 보다 앞), 그 순간 외부 조회까지 실패하면 None 이
#   프로세스가 사는 동안 굳는다 — 갤러리 네 장이 전부 코드만 보이던 사고다. 실패는
#   짧은 TTL 로만 기억한다. 성공은 그대로 영구다(이름은 바뀌지 않는다).
_NAME_CACHE = {}
_NAME_CACHE_LOCK = threading.Lock()
_NAME_FAIL_TTL_SEC = 300      # 실패 재시도 간격 — 매 빌드마다 3초 타임아웃을 태우진 않는다


def _name_from_universe(code):
    """관심종목 목록에서 종목명을 찾는다(네트워크 없음). 없으면 None."""
    try:
        data = getattr(config.session, 'stock_data', None) or {}
        for key in ("stocks_kr", "etfs_kr", "stocks_us", "etfs_us"):
            for item in data.get(key) or []:
                if item.get('code') == code:
                    return item.get('name') or None
    except Exception as e:
        logger.debug(f"[webchart] 관심종목 조회 실패: {e}")
    return None


def _name_from_master(code):
    """KIS 마스터(로컬 파일)의 한글 종목명. 해외·미적재면 None."""
    try:
        from modules import analysis
        return analysis.get_stock_name_from_master(code)
    except Exception as e:
        logger.debug(f"[webchart] 마스터 종목명 조회 실패({code}): {e}")
        return None


def resolve_stock_name(code, is_overseas):
    """종목명을 돌려준다. 성공은 영구 캐시, 실패는 잠깐(_NAME_FAIL_TTL_SEC)만 기억한다."""
    key = (code, bool(is_overseas))
    now = time.time()
    with _NAME_CACHE_LOCK:
        hit = _NAME_CACHE.get(key)
        if hit is not None:
            name, failed_at = hit
            if name is not None:
                return name
            if now - failed_at < _NAME_FAIL_TTL_SEC:
                return None

    name = _name_from_universe(code)
    if not name and not is_overseas:
        name = _name_from_master(code)
    if not name:
        try:
            import api
            name = api.get_stock_name_by_code(code, is_overseas)
        except Exception as e:
            logger.debug(f"[webchart] 종목명 조회 실패({code}): {e}")
            name = None
        # 조회 실패 시 이 함수는 코드 자체를 돌려주기도 한다 — 이름이 아니므로 버린다.
        if name == code:
            name = None

    with _NAME_CACHE_LOCK:
        _NAME_CACHE[key] = (name, now)
    return name


def clear_name_cache():
    """관심종목이 바뀌었을 때 등 캐시를 비운다(테스트·설정 변경 경로)."""
    with _NAME_CACHE_LOCK:
        _NAME_CACHE.clear()


# ==========================================================
# [파일명] 차트 PNG 이름 → (종목코드, 부제)
# ==========================================================
#  [왜 split('_') 로는 안 되나 · 2026-08-29] 몬테카를로 결과는 한때
#   `mc_dist_{code}_{YYYYMMDD}_{HHMMSS}.png` 였고, split('_') 하면 parts[1] 이 'dist' 가
#   된다. 'dist'.isdigit() 가 False → 해외로 판정 → **문자열 'dist' 로 TradingView 질의**가
#   파일 수만큼 나가고, 제목에는 종목코드가 기간인 양 찍혔다.
#   이름 규약을 아는 파일만 해석하고, 모르는 파일은 조회 없이 파일명 그대로 보여준다.
#
#  [규약] 차트는 **종목·기간당 한 장**이고 다시 그리면 덮어쓴다.
#   · analysis_{code}_{period}.png — 분석 차트
#   · mc_dist_{code}.png           — 몬테카를로 분포
#   타임스탬프가 붙은 옛 몬테카를로 파일도 계속 읽는다 — 정리되기 전까지 갤러리에서
#   깨져 보이면 안 되기 때문이다(새로 그릴 때 chart._purge_legacy_mc_charts 가 지운다).
_ANALYSIS_RE = re.compile(r'^analysis_(?P<code>[A-Za-z0-9]+)_(?P<period>[A-Za-z]+)$')
_MC_RE = re.compile(r'^mc_dist_(?P<code>[A-Za-z0-9]+)$')
_MC_LEGACY_RE = re.compile(r'^mc_dist_(?P<code>[A-Za-z0-9]+)_(?P<stamp>\d{8}_\d{6})$')

_PERIOD_LABEL = {'daily': '일봉', 'weekly': '주봉', 'monthly': '월봉',
                 'hourly': '시간봉', 'intraday': '분봉'}


def parse_chart_filename(filename):
    """`(code, subtitle)`. 규약을 모르는 파일이면 `(None, None)`."""
    stem = filename[:-4] if filename.lower().endswith('.png') else filename

    m = _ANALYSIS_RE.match(stem)
    if m:
        period = m.group('period')
        return m.group('code'), _PERIOD_LABEL.get(period.lower(), period.upper())

    m = _MC_RE.match(stem)
    if m:
        return m.group('code'), "몬테카를로"

    m = _MC_LEGACY_RE.match(stem)
    if m:
        stamp = m.group('stamp')
        return m.group('code'), f"몬테카를로 {stamp[4:6]}/{stamp[6:8]} {stamp[9:11]}:{stamp[11:13]}"

    return None, None


# ==========================================================
# [썸네일] 갤러리 첫 화면은 원본 PNG 를 내려받지 않는다
# ==========================================================
#  [왜 필요한가 · 2026-09-03] 분석 차트는 20x28인치를 300DPI 로 그려 6000x8400px,
#   장당 2.5MB 다. 갤러리 카드는 그것을 180x130px 로 줄여 보여줄 뿐인데, 종전에는
#   원본을 그대로 <img src> 로 걸었다. 차트가 30장이면 첫 접속에 75MB 를 받는다.
#   그래서 차트를 그리는 김에(= 원본을 다시 디코드하지 않고, 살아 있는 Figure 에서)
#   낮은 DPI 로 한 장 더 저장해 두고, 카드는 그 썸네일을 건다. 라이트박스를 열면
#   그때 원본을 받는다.
#  [왜 PNG 를 다시 읽어 줄이지 않나] 6000x8400 RGBA 를 PIL 로 열면 그것만 200MB 다.
#   1GB 라즈베리파이에서 OOM Killer 를 부르는 크기라, 디코드 경로는 쓰지 않는다.
#   그래서 **썸네일이 없으면 원본을 건다** — 종전 동작 그대로다(다시 그리면 생긴다).
THUMB_DIRNAME = 'thumbs'
THUMB_WIDTH_PX = 400          # 카드 표시 폭(180px)의 2배 남짓 — 고DPI 화면까지 감당


def thumbnail_path(png_path):
    """원본 차트 PNG 경로 → 썸네일 PNG 경로."""
    directory, filename = os.path.split(png_path)
    return os.path.join(directory, THUMB_DIRNAME, filename)


def _thumb_src(chart_dir, filename, mtime):
    """카드에 걸 이미지의 (상대경로, 원본여부). 썸네일이 낡았으면 원본을 쓴다."""
    thumb = os.path.join(chart_dir, THUMB_DIRNAME, filename)
    try:
        if os.path.getmtime(thumb) >= mtime:
            return f"{THUMB_DIRNAME}/{filename}"
    except OSError:
        pass
    return filename


def _purge_orphan_thumbs(chart_dir, live_names):
    """원본이 사라진 썸네일을 지운다. 실패해도 인덱스 생성은 계속한다."""
    thumb_dir = os.path.join(chart_dir, THUMB_DIRNAME)
    if os.path.islink(thumb_dir):
        return
    try:
        names = os.listdir(thumb_dir)
    except OSError:
        return
    thumb_root = os.path.realpath(thumb_dir)
    for name in names:
        if name in live_names:
            continue
        candidate = os.path.join(thumb_dir, name)
        if os.path.islink(candidate):
            continue
        target = os.path.realpath(candidate)
        try:
            if os.path.commonpath([thumb_root, target]) != thumb_root or os.path.dirname(target) != thumb_root:
                continue
            os.remove(target)
        except (OSError, ValueError) as e:
            logger.debug(f"[webchart] 고아 썸네일 삭제 실패({name}): {e}")


HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="ko">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Chart Dashboard</title>
    <link rel="icon" href="/favicon.ico" sizes="32x32">
    <link rel="icon" href="/favicon.svg" type="image/svg+xml">
    <!-- ?v= 는 캐시 무효화용(2026-12-06). 아이콘 배포 전에 받은 404 를 Cloudflare 가 4시간짜리로
         내려 주어, 아이폰이 그 404 를 기억하고 홈 화면에 제목 첫 글자만 그렸다. 그림을 바꾸면 v 를 올린다. -->
    <link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png?v=2">
    <link rel="preconnect" href="https://fonts.googleapis.com">
    <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
    <link href="https://fonts.googleapis.com/css2?family=Outfit:wght@300;400;600&display=swap" rel="stylesheet">
    <style>
        :root {
            --bg-color: #0f172a;
            --card-bg: rgba(30, 41, 59, 0.7);
            --text-main: #f8fafc;
            --text-muted: #94a3b8;
            --accent: #38bdf8;
            --border: rgba(255, 255, 255, 0.1);
        }
        body {
            font-family: 'Outfit', sans-serif;
            background: var(--bg-color);
            background-image: 
                radial-gradient(circle at 15% 50%, rgba(56, 189, 248, 0.05), transparent 25%),
                radial-gradient(circle at 85% 30%, rgba(139, 92, 246, 0.05), transparent 25%);
            color: var(--text-main);
            margin: 0;
            padding: 2rem;
            min-height: 100vh;
        }
        header {
            text-align: center;
            margin-bottom: 3rem;
            animation: fadeInDown 0.8s ease;
        }
        h1 {
            font-size: 2.5rem;
            font-weight: 600;
            margin: 0;
            background: linear-gradient(to right, #38bdf8, #818cf8);
            -webkit-background-clip: text;
            -webkit-text-fill-color: transparent;
        }
        p.subtitle {
            color: var(--text-muted);
            margin-top: 0.5rem;
        }
        .gallery {
            display: grid;
            grid-template-columns: repeat(auto-fill, minmax(180px, 1fr));
            gap: 1.5rem;
            max-width: 1400px;
            margin: 0 auto;
        }
        .card {
            background: var(--card-bg);
            border: 1px solid var(--border);
            border-radius: 16px;
            overflow: hidden;
            backdrop-filter: blur(10px);
            transition: all 0.4s cubic-bezier(0.175, 0.885, 0.32, 1.275);
            cursor: pointer;
            animation: fadeIn 1s ease both;
        }
        .card:hover {
            transform: translateY(-8px) scale(1.02);
            box-shadow: 0 15px 30px rgba(0, 0, 0, 0.3);
            border-color: rgba(56, 189, 248, 0.3);
        }
        .card img {
            width: 100%;
            height: 130px;
            object-fit: cover;
            border-bottom: 1px solid var(--border);
            transition: filter 0.3s;
        }
        .card:hover img {
            filter: brightness(1.1);
        }
        .card-info {
            padding: 0.8rem;
        }
        .card-title {
            font-weight: 600;
            font-size: 0.95rem;
            margin: 0 0 0.4rem 0;
            color: var(--text-main);
            word-break: break-all;
        }
        .card-meta {
            font-size: 0.75rem;
            color: var(--text-muted);
            display: flex;
            justify-content: space-between;
        }
        
        /* Lightbox Modal */
        #lightbox {
            display: none;
            position: fixed;
            top: 0; left: 0; width: 100%; height: 100%;
            background: rgba(15, 23, 42, 0.95);
            backdrop-filter: blur(8px);
            z-index: 1000;
            opacity: 0;
            transition: opacity 0.3s ease;
            justify-content: center;
            align-items: center;
            overflow: hidden;
        }
        #lightbox.active {
            display: flex;
            opacity: 1;
        }
        #lightbox.active.zoomed {
            display: block;
            overflow-y: auto;
            overflow-x: hidden;
            /*  [Fix 2026-09-09] 아래쪽 여백을 컨테이너 padding 으로 주면 **스크롤 끝에서
                사라진다** — 스크롤 컨테이너의 padding-bottom 은 엔진에 따라 스크롤
                가능 영역에 안 들어간다. 차트 PNG 는 4800x6720 (세로 1.4배)이라 폭에
                맞추면 화면보다 훨씬 길어지고, 맨 아래 x축 날짜 라벨이 뷰포트 경계에
                딱 걸려 반쯤 잘렸다. 아래 ::after 스페이서로 바꾼다(실제 콘텐츠라
                어느 엔진에서나 스크롤 높이에 포함된다). */
            padding: 20px 0 0;
            -webkit-overflow-scrolling: touch;
            overscroll-behavior: contain;
        }
        #lightbox.active.zoomed::after {
            content: '';
            display: block;
            /*  마지막 축 라벨이 경계에 닿지 않게 한 화면치의 여유를 둔다.
                iOS 홈 인디케이터 영역(safe-area)까지 더한다. */
            height: calc(48px + env(safe-area-inset-bottom, 0px));
        }
        #lightbox img {
            max-width: 95%;
            max-height: 95vh;
            border-radius: 8px;
            box-shadow: 0 20px 50px rgba(0,0,0,0.5);
            transform: scale(0.95);
            transition: transform 0.3s cubic-bezier(0.175, 0.885, 0.32, 1.275);
            cursor: zoom-in;
            display: block;
            margin: 0 auto;
        }
        #lightbox.active img {
            transform: scale(1);
        }
        #lightbox.active.zoomed img {
            max-width: none;
            max-height: none;
            width: 100%;
            height: auto;
            border-radius: 0;
            cursor: zoom-out;
        }
        .close-btn {
            /*  확대 모드에서는 컨테이너가 스크롤된다 — absolute 면 닫기 버튼이 위로
                흘러가 버려, 길게 스크롤한 뒤에는 닫을 방법이 사라진다. fixed 로 둔다. */
            position: fixed;
            top: 20px; right: 30px;
            font-size: 2.5rem;
            color: white;
            cursor: pointer;
            transition: color 0.2s;
            z-index: 1001;
        }
        .close-btn:hover { color: var(--accent); }

        /* [드래그 정렬 · 2026-09-17] 기본은 최신순. 운용자가 카드를 끌어 놓으면 그 자리를
           이 브라우저(localStorage)가 기억한다 — 서버는 관여하지 않는다(정적 갤러리 그대로). */
        .card[draggable] { cursor: grab; }
        .card.dragging { opacity: 0.4; transform: scale(0.97); }
        .card.drop-before { box-shadow: -4px 0 0 0 var(--accent); }
        .card.drop-after  { box-shadow:  4px 0 0 0 var(--accent); }
        .toolbar {
            max-width: 1400px; margin: -2rem auto 1rem; display: flex; justify-content: flex-end;
            gap: 0.5rem; font-size: 0.8rem; color: var(--text-muted);
        }
        .toolbar button {
            background: transparent; color: var(--text-muted); border: 1px solid var(--border);
            border-radius: 8px; padding: 0.3rem 0.7rem; cursor: pointer; font: inherit;
        }
        .toolbar button:hover { color: var(--text-main); border-color: var(--accent); }
        .toolbar button[hidden] { display: none; }
        .card { position: relative; }
        .card .del {
            position: absolute; top: 6px; right: 6px; width: 26px; height: 26px; line-height: 24px;
            border-radius: 50%; border: 1px solid var(--border); background: rgba(15, 23, 42, 0.75);
            color: var(--text-main); text-align: center; font-size: 1.05rem; cursor: pointer;
            z-index: 2; transition: color 0.2s, border-color 0.2s, background 0.2s;
        }
        .card .del:hover { color: #fff; background: #ef4444; border-color: #ef4444; }
        body.no-delete .card .del { display: none; }
        /* 확인 창 — 브라우저 confirm() 은 'http://…/ 페이지의 메시지:' 머리말을 강제로 붙인다. 페이지 안의 창으로 대체. */
        #confirm {
            display: none; position: fixed; inset: 0; z-index: 1100; align-items: center; justify-content: center;
            background: rgba(15, 23, 42, 0.7); backdrop-filter: blur(6px);
        }
        #confirm.active { display: flex; }
        #confirm .box {
            background: #1e293b; border: 1px solid var(--border); border-radius: 14px; padding: 1.4rem 1.6rem;
            max-width: 380px; width: calc(100% - 3rem); box-shadow: 0 20px 50px rgba(0,0,0,0.5);
        }
        #confirm .msg { margin: 0 0 1.2rem; line-height: 1.5; white-space: pre-line; }
        #confirm .msg b { color: var(--text-main); }
        #confirm .btns { display: flex; justify-content: flex-end; gap: 0.6rem; }
        #confirm button {
            font: inherit; border-radius: 10px; padding: 0.5rem 1.1rem; cursor: pointer; border: 1px solid var(--border);
            background: transparent; color: var(--text-main);
        }
        #confirm button.danger { background: #ef4444; border-color: #ef4444; color: #fff; }
        #confirm button:hover { filter: brightness(1.15); }
        /* 당겨서 새로고침 안내 — 평소에는 화면 위로 숨어 있다가 끄는 만큼 내려온다(installPullToRefresh). */
        #ptr {
            position: fixed; top: 0; left: 50%; transform: translate(-50%, -48px); z-index: 900;
            padding: 0.4rem 0.9rem; border-radius: 999px; background: #1e293b; border: 1px solid var(--border);
            color: var(--text-muted); font-size: 0.85rem; pointer-events: none; opacity: 0; transition: opacity 0.15s;
        }
        #ptr.shown { opacity: 1; }
        #ptr.ready { color: var(--accent); border-color: var(--accent); }

        @keyframes fadeInDown {
            from { opacity: 0; transform: translateY(-20px); }
            to { opacity: 1; transform: translateY(0); }
        }
        @keyframes fadeIn {
            from { opacity: 0; transform: scale(0.95); }
            to { opacity: 1; transform: scale(1); }
        }
    </style>
</head>
<body>
    <div id="ptr" aria-hidden="true"></div>
    <header>
        <h1>Chart Dashboard</h1>
    </header>
    <div class="toolbar">
        <button id="order-reset" hidden onclick="resetOrder()">최신순으로 되돌리기</button>
    </div>
    <div class="gallery" id="gallery">
        <!-- INJECT_CARDS -->
    </div>

    <div id="confirm" onclick="if (event.target === this) confirmClose(false)">
        <div class="box" role="dialog" aria-modal="true">
            <p class="msg" id="confirm-msg"></p>
            <div class="btns">
                <button type="button" id="confirm-no" onclick="confirmClose(false)">취소</button>
                <button type="button" id="confirm-yes" class="danger" onclick="confirmClose(true)">삭제</button>
            </div>
        </div>
    </div>

    <div id="lightbox" onclick="closeLightbox()">
        <span class="close-btn" onclick="closeLightbox()">&times;</span>
        <img id="lightbox-img" src="" alt="Full Chart" onclick="toggleZoom(event)">
    </div>

    <script>
        function toggleZoom(event) {
            event.stopPropagation();
            const lightbox = document.getElementById('lightbox');
            lightbox.classList.toggle('zoomed');
        }
        function openLightbox(src) {
            const lightbox = document.getElementById('lightbox');
            lightbox.classList.remove('zoomed');
            document.getElementById('lightbox-img').src = src;
            lightbox.classList.add('active');
            document.body.style.overflow = 'hidden';
        }
        function closeLightbox() {
            const lightbox = document.getElementById('lightbox');
            lightbox.classList.remove('active');
            lightbox.classList.remove('zoomed');
            setTimeout(() => { document.getElementById('lightbox-img').src = ''; }, 300);
            document.body.style.overflow = 'auto';
        }
        document.addEventListener('keydown', (e) => {
            if (e.key === 'Escape') {
                if (document.getElementById('confirm').classList.contains('active')) { confirmClose(false); return; }
                closeLightbox();
            }
        });

        /* ---------------- 드래그 정렬 ----------------
           서버는 카드를 최신순으로 내보낸다(기본). 운용자가 끌어 놓은 순서는 파일명 배열로
           localStorage 에 남고, 페이지가 다시 만들어져도 그 순서로 다시 세운다.
           저장된 목록에 없는 카드(새로 그린 차트)는 맨 앞에 최신순으로 둔다 — '기본은 시간순'.
           저장된 목록에만 있고 지금은 없는 파일은 무시한다(지워진 차트). */
        const ORDER_KEY = 'chartOrder.v1';
        let suppressClick = false;

        function loadOrder() {
            try { const v = JSON.parse(localStorage.getItem(ORDER_KEY) || '[]'); return Array.isArray(v) ? v : []; }
            catch (e) { return []; }
        }
        function saveOrder(keys) {
            try { localStorage.setItem(ORDER_KEY, JSON.stringify(keys)); } catch (e) {}
        }
        function currentKeys() {
            return [...document.querySelectorAll('#gallery .card[data-key]')].map(c => c.dataset.key);
        }
        function applySavedOrder() {
            const saved = loadOrder();
            const gallery = document.getElementById('gallery');
            const cards = [...gallery.querySelectorAll('.card[data-key]')];
            if (!saved.length || !cards.length) { updateToolbar(false); return; }
            const byKey = new Map(cards.map(c => [c.dataset.key, c]));
            const fresh = cards.filter(c => !saved.includes(c.dataset.key));   // 새 차트: 최신순 그대로, 맨 앞
            const kept = saved.map(k => byKey.get(k)).filter(Boolean);
            [...fresh, ...kept].forEach(c => gallery.appendChild(c));
            updateToolbar(true);
        }
        function updateToolbar(active) {
            document.getElementById('order-reset').hidden = !active;
        }
        function resetOrder() {
            try { localStorage.removeItem(ORDER_KEY); } catch (e) {}
            location.reload();
        }
        let _confirmResolve = null;
        function askConfirm(parts, yesLabel) {
            return new Promise((resolve) => {
                _confirmResolve = resolve;
                const msg = document.getElementById('confirm-msg');
                msg.textContent = '';
                if (Array.isArray(parts)) {
                    for (const part of parts) {
                        if (part && typeof part === 'object' && 'bold' in part) {
                            const b = document.createElement('b');
                            b.textContent = String(part.bold);
                            msg.appendChild(b);
                        } else {
                            msg.appendChild(document.createTextNode(String(part)));
                        }
                    }
                } else {
                    msg.textContent = String(parts);
                }
                const yes = document.getElementById('confirm-yes');
                const no = document.getElementById('confirm-no');
                yes.textContent = yesLabel || '삭제';
                if (yesLabel === '확인') { no.hidden = true; yes.classList.remove('danger'); }   // 알림용(단추 하나)
                else { no.hidden = false; yes.classList.add('danger'); }
                document.getElementById('confirm').classList.add('active');
                yes.focus();
            });
        }
        function confirmClose(answer) {
            document.getElementById('confirm').classList.remove('active');
            const r = _confirmResolve; _confirmResolve = null;
            if (r) r(answer);
        }
        async function deleteCard(event, btn) {
            event.stopPropagation();
            const card = btn.closest('.card[data-key]');
            if (!card) return;
            const key = card.dataset.key;
            const title = (card.querySelector('.card-title')?.innerText || key).replace(/\\s+/g, ' ').trim();
            const ok = await askConfirm([
                { bold: title },
                ' 차트를 서버에서 삭제합니다.\n다시 그리면 다시 생깁니다.',
            ], '삭제');
            if (!ok) return;
            try {
                const res = await fetch('/' + encodeURIComponent(key), { method: 'DELETE' });
                if (!res.ok) throw new Error(res.status + ' ' + res.statusText);
            } catch (e) {
                await askConfirm('삭제하지 못했습니다: ' + e.message, '확인');
                return;
            }
            card.remove();
            const saved = loadOrder();
            if (saved.length) saveOrder(saved.filter(k => k !== key));
            if (!document.querySelector('#gallery .card[data-key]')) location.reload();
        }
        document.getElementById('gallery').addEventListener('click', (e) => {
            if (e.target.closest('.del')) return;
            const card = e.target.closest('.card[data-src]');
            if (!card) return;
            if (suppressClick) { suppressClick = false; return; }
            openLightbox(card.dataset.src);
        });
        (function installDnD() {
            const gallery = document.getElementById('gallery');
            let dragged = null;
            gallery.addEventListener('dragstart', (e) => {
                const card = e.target.closest('.card[data-key]');
                if (!card) return;
                dragged = card;
                card.classList.add('dragging');
                e.dataTransfer.effectAllowed = 'move';
                try { e.dataTransfer.setData('text/plain', card.dataset.key); } catch (_) {}
            });
            gallery.addEventListener('dragover', (e) => {
                if (!dragged) return;
                e.preventDefault();
                const over = e.target.closest('.card[data-key]');
                gallery.querySelectorAll('.drop-before,.drop-after').forEach(c => c.classList.remove('drop-before', 'drop-after'));
                if (!over || over === dragged) return;
                const r = over.getBoundingClientRect();
                const before = (e.clientX - r.left) < r.width / 2;
                over.classList.add(before ? 'drop-before' : 'drop-after');
            });
            gallery.addEventListener('drop', (e) => {
                if (!dragged) return;
                e.preventDefault();
                const over = e.target.closest('.card[data-key]');
                if (over && over !== dragged) {
                    const r = over.getBoundingClientRect();
                    const before = (e.clientX - r.left) < r.width / 2;
                    gallery.insertBefore(dragged, before ? over : over.nextSibling);
                    saveOrder(currentKeys());
                    updateToolbar(true);
                }
            });
            gallery.addEventListener('dragend', () => {
                if (dragged) dragged.classList.remove('dragging');
                gallery.querySelectorAll('.drop-before,.drop-after').forEach(c => c.classList.remove('drop-before', 'drop-after'));
                dragged = null;
                suppressClick = true;              // 드롭 직후의 click 이 라이트박스를 열지 않게
                setTimeout(() => { suppressClick = false; }, 0);
            });
        })();
        // [2026-12-06] 당겨서 새로고침 — 아이폰 홈 화면에서 연 웹 앱(standalone)에는 Safari 의 새로고침 손짓이
        //  없다. 맨 위에서 한 손가락으로 PTR_PX 넘게 아래로 끌었다 놓으면 다시 읽는다. 브라우저 탭에서는 Safari
        //  자체 손짓과 겹치지 않게 켜지 않는다. 확대 창·확인 창이 떠 있거나 카드를 끄는 중이면 무시한다.
        //  리스너는 passive 라 스크롤·고무줄 효과는 건드리지 않는다.
        //  [순서 유지] 다시 읽어도 끌어 놓은 순서는 localStorage(ORDER_KEY)에서 applySavedOrder 가 되살린다.
        //  맨 위 카드를 길게 눌러 아래로 끄는 손짓이 새로고침으로 읽히면 놓기(drop → saveOrder) 전에 페이지가
        //  바뀌어 옮기던 순서가 날아가므로, dragstart 가 나면 그 손짓을 버리고 끄는 동안·놓을 때도 다시 본다.
        (function installPullToRefresh() {
            const standalone = window.navigator.standalone === true ||
                (!!window.matchMedia && window.matchMedia('(display-mode: standalone)').matches);
            if (!standalone) return;
            const PTR_PX = 70;
            const ptr = document.getElementById('ptr');
            let startX = 0, startY = null, dist = 0;
            const blocked = () => document.querySelector('#lightbox.active, #confirm.active, .card.dragging');
            function reset() {
                startY = null; dist = 0;
                ptr.classList.remove('shown', 'ready');
                ptr.style.transform = '';
            }
            function show(d) {
                dist = d;
                ptr.style.transform = `translate(-50%, ${-48 + Math.min(d, PTR_PX * 1.5) * 0.8}px)`;
                ptr.textContent = d >= PTR_PX ? '↻ 놓으면 새로고침' : '↓ 당겨서 새로고침';
                ptr.classList.toggle('shown', d > 10);
                ptr.classList.toggle('ready', d >= PTR_PX);
            }
            document.addEventListener('touchstart', (e) => {
                if (e.touches.length !== 1 || window.scrollY > 0 || blocked()) { reset(); return; }
                startX = e.touches[0].clientX;
                startY = e.touches[0].clientY;
            }, { passive: true });
            document.addEventListener('touchmove', (e) => {
                if (startY === null) return;
                if (e.touches.length !== 1 || window.scrollY > 0 || blocked()) { reset(); return; }   // 두 손가락·내려 읽기·카드 끌기
                const dy = e.touches[0].clientY - startY;
                const dx = Math.abs(e.touches[0].clientX - startX);
                show(dy > dx ? dy : 0);                                                // 옆으로 미는 손짓은 무시
            }, { passive: true });
            document.addEventListener('touchend', () => {
                if (startY !== null && dist >= PTR_PX && !blocked()) {
                    ptr.textContent = '새로고침 중…';
                    location.reload();
                    return;
                }
                reset();
            });
            document.addEventListener('touchcancel', reset);
            document.addEventListener('dragstart', reset);          // 길게 눌러 카드 끌기가 시작됐다
        })();
        applySavedOrder();
    </script>
</body>
</html>
"""

def update_chart_index(chart_dir):
    """차트 디렉토리의 png 를 읽어 index.html 갤러리를 생성한다."""
    # 수정 시간은 **한 번만** 읽고 그 결과로 정렬한다.
    #  glob 과 getmtime 사이에 파일이 사라지면 정렬 키 계산에서 FileNotFoundError 가 나고
    #  갤러리 생성이 통째로 중단된다 — index.html 이 옛 내용 그대로 남아 방금 그린 차트가
    #  안 보인다. 차트를 그리는 쪽은 렌더 락으로 직렬화되지만 이 함수는 메뉴(main.py)에서도
    #  불리므로, 다른 스레드의 렌더가 옛 몬테카를로 파일을 걷어내는 순간과 겹칠 수 있다.
    entries = []
    for f in glob.glob(os.path.join(chart_dir, '*.png')):
        try:
            entries.append((f, os.path.getmtime(f)))
        except OSError:
            continue          # 그 사이 지워진 파일 — 갤러리에서 빠지면 그만이다
    entries.sort(key=lambda kv: kv[1], reverse=True)
    png_files = [f for f, _ in entries]

    cards_html = ""
    for idx, (f, mtime) in enumerate(entries):
        filename = os.path.basename(f)
        date_str = datetime.fromtimestamp(mtime).strftime('%Y-%m-%d %H:%M')

        code, subtitle = parse_chart_filename(filename)
        if code:
            # [2026-09-13] 종전 `not code.isdigit()` 은 0080G0 같은 문자 포함 국내 코드를
            #  해외로 보내 이름 조회가 전부 빗나갔다. 국내 판정은 한 곳(krx_daily)만 쓴다.
            from modules import krx_daily
            stock_name = resolve_stock_name(code, not krx_daily.is_domestic_code(code))
            head = f"{stock_name} {code}" if stock_name else code
            alt_text = f"{head} ({subtitle})"
            title_html = (f"{html.escape(head)}<br>"
                          f"<span style='font-size: 0.85em; color: var(--text-muted);'>"
                          f"({html.escape(subtitle)})</span>")
        else:
            # 규약 밖 파일 — 외부 조회 없이 파일명 그대로 보여준다.
            alt_text = filename
            title_html = html.escape(filename)

        anim_delay = (idx % 10) * 0.1
        # 파일명·종목명은 전부 이스케이프한다(따옴표 하나에 카드가 깨지지 않도록).
        src = f"{html.escape(filename, quote=True)}?v={int(mtime)}"
        # 카드에는 썸네일을, 라이트박스에는 원본을 건다.
        thumb_src = (f"{html.escape(_thumb_src(chart_dir, filename, mtime), quote=True)}"
                     f"?v={int(mtime)}")

        cards_html += f'''
        <div class="card" data-key="{html.escape(filename, quote=True)}" data-src="{src}" draggable="true"
             style="animation-delay: {anim_delay}s">
            <span class="del" title="이 차트 삭제" onclick="deleteCard(event, this)">&times;</span>
            <img src="{thumb_src}" alt="{html.escape(alt_text, quote=True)}"
                 loading="lazy" decoding="async">
            <div class="card-info">
                <h3 class="card-title">{title_html}</h3>
                <div class="card-meta">
                    <span>{date_str}</span>
                </div>
            </div>
        </div>
        '''

    if not cards_html:
        cards_html = ('<p style="grid-column: 1 / -1; text-align: center; color: var(--text-muted);">'
                      '아직 생성된 차트가 없습니다. 메뉴에서 차트를 만들면 여기에 쌓입니다.</p>')

    _purge_orphan_thumbs(chart_dir, {os.path.basename(f) for f in png_files})

    html_content = HTML_TEMPLATE.replace('<!-- INJECT_CARDS -->', cards_html)
    if not getattr(config, 'WEBCHART_ALLOW_DELETE', False):
        html_content = html_content.replace('<body>', '<body class="no-delete">', 1)

    _write_index_atomic(os.path.join(chart_dir, 'index.html'), html_content)


def _write_index_atomic(index_path, html_content):
    """index.html 을 통째로 갈아끼운다 — 반쯤 쓰인 갤러리를 남기지 않는다.

    [왜 · 2026-09-05] 종전에는 `open(...,'w')` 로 곧바로 썼다. 그것은 **먼저 잘라내고**
     30KB 를 흘려보내는 동작이라, 그 사이에 두 가지가 깨진다.
     ① 동시 호출 — 이 함수는 렌더 락 안(chart.create_analysis_chart)에서도 불리고
        락 **밖**(main.py 메뉴)에서도 불린다. 두 스레드가 겹치면 서로의 출력이 섞인다.
     ② 중간에 죽음 — 1GB 라즈베리파이에서 300DPI 렌더가 OOM Killer 를 부른 전례가
        이 저장소에 실측으로 적혀 있다(chart._release_render_memory 주석). 그 순간이
        쓰기 중이면 잘린 HTML 이 **다음 렌더까지** 남는다. 갤러리는 그때 하얗게 뜬다.
    같은 디렉터리에 임시 파일로 쓰고 os.replace 로 바꾼다(같은 파일시스템 = 원자적).
    실패해도 갤러리 한 장 못 만든 것뿐이므로 예외를 올리지 않고 경고만 남긴다 —
    이 함수를 부르는 쪽은 '차트를 다 그린 뒤'라 여기서 예외가 오르면 차트 생성이
    실패한 것처럼 보인다.
    """
    tmp = f"{index_path}.tmp"
    try:
        with open(tmp, 'w', encoding='utf-8') as fp:
            fp.write(html_content)
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(tmp, index_path)
    except OSError as e:
        logger.warning(f"[webchart] 갤러리 인덱스 저장 실패({index_path}): {e}")
        try:
            os.remove(tmp)
        except OSError:
            pass


if __name__ == "__main__":
    # 독립적으로 실행할 때를 대비한 처리
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    chart_dir = os.path.join(base_dir, 'chart')
    update_chart_index(chart_dir)
    print(f"Chart index generated at: {os.path.join(chart_dir, 'index.html')}")
