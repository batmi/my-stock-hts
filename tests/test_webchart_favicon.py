"""웹 차트 갤러리 파비콘 — 대시보드 배경 위의 오르는 캔들 세 개(2026-12-06).

종전에는 📈 이모지를 SVG 글자로 넣은 data: URI 하나라 Safari(SVG 파비콘 미사용 → /favicon.ico 404)와
이모지 글꼴이 없는 환경에서 보이지 않았다. 서버가 SVG·ICO·iOS 홈 화면 PNG 를 직접 돌려준다.
계약:
 ① 페이지는 /favicon.ico · /favicon.svg · /apple-touch-icon.png 를 가리키고, 이모지 data: URI 는 없다.
 ② 세 경로가 올바른 형식·크기로 응답한다(HEAD·쿼리 문자열 포함).
 ③ 아이콘을 chart/ 에 파일로 쓰지 않는다 — 갤러리는 chart/*.png 를 차트로 올린다.
 ④ Pillow 가 없으면 래스터만 404 이고 SVG·일반 파일 서빙은 그대로다.
"""
import io
import threading
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from http.server import ThreadingHTTPServer

import pytest
from PIL import Image

from modules import web_dashboard as wd


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setattr(wd, "_icon_cache", {})
    root = tmp_path / "served"          # tmp_path 바로 아래에는 conftest 격리 파일(DB 등)이 생긴다
    root.mkdir()
    (root / "index.html").write_text("<html>gallery</html>", encoding="utf-8")

    class H(wd.ChartRequestHandler):
        def __init__(self, *a, **k):
            k["directory"] = str(root)
            super().__init__(*a, **k)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1], root
    srv.shutdown()
    srv.server_close()


def _get(port, path, method="GET"):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method)
    try:
        r = urllib.request.urlopen(req, timeout=5)
        return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, b""


def test_페이지는_세_아이콘을_가리키고_이모지_data_URI_는_없다():
    head = wd.HTML_TEMPLATE.split("</head>")[0]
    assert '<link rel="icon" href="/favicon.ico" sizes="32x32">' in head
    assert '<link rel="icon" href="/favicon.svg" type="image/svg+xml">' in head
    # iOS 홈 화면 아이콘은 버전 쿼리를 붙인다 — 배포 전 404 를 기억한 기기도 새 주소로 다시 받는다
    assert '<link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png?v=2">' in head
    assert "data:image/svg+xml" not in head


def test_svg_는_배경_격자_영역_꺾은선_끝점이다(server):
    port, _ = server
    status, headers, body = _get(port, "/favicon.svg")
    assert status == 200 and headers["Content-Type"] == "image/svg+xml"
    ns = "{http://www.w3.org/2000/svg}"
    root = ET.fromstring(body)
    assert [r.get("fill") for r in root.findall(f"{ns}rect")] == ["#0f172a"], "배경은 대시보드 바탕색"
    lines = root.findall(f"{ns}polyline")
    assert [ln.get("stroke") for ln in lines] == [wd._ICON_GRID] * 3 + [wd._ICON_ACCENT], "격자 세 줄 + 꺾은선"
    pts = [tuple(map(float, p.split(","))) for p in lines[-1].get("points").split()]
    assert pts[-1][1] < pts[0][1], "꺾은선은 오른쪽으로 오른다(y 가 작을수록 위)"
    assert len(root.findall(f"{ns}polygon")) == 1 and len(root.findall(f"{ns}circle")) == 1


def test_래스터와_svg_는_같은_도형에서_나온다():
    img = wd._icon_image(64, rounded=True).convert("RGB")
    k = 64 / 32
    x, y = wd._ICON_LINE[-1]
    assert img.getpixel((round(x * k), round(y * k))) == (0x38, 0xbd, 0xf8), "끝점은 강조색"
    assert img.getpixel((round(8 * k), round(25 * k))) == (0x1b, 0x49, 0x68), "꺾은선 아래는 영역색"


def test_ico_는_16_32_48_을_담는다(server):
    port, _ = server
    status, headers, body = _get(port, "/favicon.ico?v=2")
    assert status == 200 and headers["Content-Type"] == "image/x-icon"
    assert headers["Cache-Control"] == "public, max-age=86400"
    assert {(16, 16), (32, 32), (48, 48)} <= Image.open(io.BytesIO(body)).info["sizes"]


def test_iOS_홈_화면_아이콘은_180_꽉_찬_PNG(server):
    port, _ = server
    for path in ("/apple-touch-icon.png", "/apple-touch-icon-precomposed.png"):
        status, headers, body = _get(port, path)
        assert status == 200 and headers["Content-Type"] == "image/png"
        img = Image.open(io.BytesIO(body)).convert("RGBA")
        assert img.size == (180, 180)
        assert img.getpixel((0, 0)) == (15, 23, 42, 255), "기기가 모서리를 깎으므로 둥글리지 않는다"


def test_HEAD_는_본문_없이_길이만_알린다(server):
    port, _ = server
    status, headers, body = _get(port, "/favicon.ico", method="HEAD")
    assert status == 200 and int(headers["Content-Length"]) > 0 and body == b""


def test_일반_파일_서빙은_그대로고_chart_에_파일을_쓰지_않는다(server):
    port, root = server
    for p in ("/favicon.svg", "/favicon.ico", "/apple-touch-icon.png"):
        _get(port, p)
    status, _, body = _get(port, "/")
    assert status == 200 and b"gallery" in body
    assert sorted(f.name for f in root.iterdir()) == ["index.html"]


def test_Pillow_가_없으면_래스터만_404(server, monkeypatch):
    port, _ = server
    monkeypatch.setattr(wd, "_icon_image", lambda size, rounded: None)
    assert _get(port, "/favicon.ico")[0] == 404
    assert _get(port, "/apple-touch-icon.png")[0] == 404
    assert _get(port, "/favicon.svg")[0] == 200
