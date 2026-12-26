"""Security regression tests for CI workflow, webchart hardening, and deep audit fixes."""
import http.client
import inspect
import logging
import os
import pathlib
import re
import sqlite3
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest.mock import MagicMock

import pytest

import config
from modules import db_manager, web_dashboard as wd

ROOT = pathlib.Path(__file__).resolve().parent.parent


# ─────────────────────────────────────────────
# 1. GitHub Actions workflow hardening
# ─────────────────────────────────────────────

def test_checks_workflow_supply_chain_hardening():
    wf = (ROOT / ".github" / "workflows" / "checks.yml").read_text(encoding="utf-8")
    assert re.search(r"^permissions:\s*\{\s*\}\s*$", wf, re.M), "top-level permissions must be {}"
    assert wf.count("contents: read") >= 2, "core and full jobs must declare contents: read"

    # Every uses: must be pinned to a 40-char commit SHA.
    uses = re.findall(r"^\s*-?\s*uses:\s*(\S+)", wf, re.M)
    assert len(uses) >= 4
    for ref in uses:
        assert re.match(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+@[0-9a-f]{40}$", ref), f"unpinned action: {ref}"

    assert wf.count("persist-credentials: false") == sum(1 for u in uses if u.startswith("actions/checkout@"))

    # No direct ${{ ... }} interpolation inside run: blocks.
    assert not re.search(r"run:\s*[^\n]*\$\{\{", wf), "expression interpolated directly in run:"
    assert "MATRIX_PINS: ${{ matrix.pins }}" in wf
    assert '"${extra_pins[@]}"' in wf
    assert wf.count("grep -vF -e 'git+https://github.com/rongardF/tvdatafeed.git' -e 'tradingview-screener>=2.5' requirements.txt") == 2


# ─────────────────────────────────────────────
# 2. Webchart safe defaults
# ─────────────────────────────────────────────

@pytest.mark.parametrize("env_overrides,expected_host,expected_del", [
    ({}, "127.0.0.1", False),
    ({"WEBCHART_HOST": "0.0.0.0", "WEBCHART_ALLOW_DELETE": "1"}, "0.0.0.0", True),
    ({"WEBCHART_ALLOW_DELETE": "true"}, "127.0.0.1", True),
    ({"WEBCHART_ALLOW_DELETE": "0"}, "127.0.0.1", False),
    ({"WEBCHART_ALLOW_DELETE": ""}, "127.0.0.1", False),
])
def test_webchart_defaults_and_opt_in(env_overrides, expected_host, expected_del):
    env = os.environ.copy()
    env.pop("WEBCHART_HOST", None)
    env.pop("WEBCHART_ALLOW_DELETE", None)
    env.update(env_overrides)
    code = (
        "import config, json; "
        "print(json.dumps({'host': config.WEBCHART_HOST, 'del': config.WEBCHART_ALLOW_DELETE}))"
    )
    res = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), env=env,
                         capture_output=True, text=True, check=True)
    import json
    got = json.loads(res.stdout.strip().splitlines()[-1])
    assert got == {"host": expected_host, "del": expected_del}


# ─────────────────────────────────────────────
# 3. Webchart CSRF, headers, symlinks, and XSS
# ─────────────────────────────────────────────

@pytest.fixture
def web_server(tmp_path, monkeypatch):
    d = tmp_path / "chart"
    (d / wd.THUMB_DIRNAME).mkdir(parents=True)
    (d / "analysis_005930_daily.png").write_bytes(b"png")
    (d / wd.THUMB_DIRNAME / "analysis_005930_daily.png").write_bytes(b"thumb")
    monkeypatch.setattr(config, "CHART_DIR", str(d), raising=False)
    monkeypatch.setattr(config, "WEBCHART_ALLOW_DELETE", True, raising=False)
    monkeypatch.setattr(wd, "resolve_stock_name", lambda code, ov: "삼성전자")
    wd.update_chart_index(str(d))

    class H(wd.ChartRequestHandler):
        def __init__(self, *a, **k):
            k["directory"] = str(d)
            super().__init__(*a, **k)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1], d
    srv.shutdown()
    srv.server_close()


def _raw_delete(port, path, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.putrequest("DELETE", path, skip_host=True)
        hdrs = {"Host": f"127.0.0.1:{port}"}
        if headers:
            hdrs.update(headers)
        for k, v in hdrs.items():
            if v is not None:
                conn.putheader(k, v)
        conn.endheaders()
        res = conn.getresponse()
        res.read()
        return res.status, dict(res.getheaders())
    finally:
        conn.close()


def test_security_headers_present_on_html_icon_and_errors(web_server):
    port, _ = web_server
    for path in ("/", "/favicon.svg", "/missing.png"):
        try:
            r = urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5)
            headers = r.headers
        except urllib.error.HTTPError as e:
            headers = e.headers
        assert headers["X-Content-Type-Options"] == "nosniff"
        assert headers["X-Frame-Options"] == "DENY"
        assert headers["Referrer-Policy"] == "no-referrer"
        csp = headers["Content-Security-Policy"]
        assert "frame-ancestors 'none'" in csp
        assert "object-src 'none'" in csp
        assert "base-uri 'none'" in csp


@pytest.mark.parametrize("headers", [
    {"Host": "evil.example:9095"},
    {"Host": "127.0.0.1.evil.example"},
    {"Host": None},
    {"Origin": "http://evil.example"},
    {"Origin": "null"},
    {"Origin": "http://127.0.0.1:1"},
    {"Sec-Fetch-Site": "cross-site"},
    {"Sec-Fetch-Site": "same-site"},
])
def test_delete_rejects_untrusted_host_origin_and_fetch_site(web_server, headers):
    port, d = web_server
    status, _ = _raw_delete(port, "/analysis_005930_daily.png", headers=headers)
    assert status == 403
    assert (d / "analysis_005930_daily.png").exists()


def test_delete_rejects_non_loopback_client_when_bound_locally():
    handler = object.__new__(wd.ChartRequestHandler)
    handler.server = MagicMock(server_address=("127.0.0.1", 9095))
    handler.client_address = ("203.0.113.10", 54321)
    handler.headers = {"Host": "127.0.0.1:9095"}
    ok, reason = handler._validate_delete_request()
    assert ok is False and reason == "forbidden client"


def test_delete_accepts_same_origin_loopback_request(web_server):
    port, d = web_server
    status, _ = _raw_delete(
        port,
        "/analysis_005930_daily.png",
        headers={
            "Host": f"127.0.0.1:{port}",
            "Origin": f"http://127.0.0.1:{port}",
            "Sec-Fetch-Site": "same-origin",
        },
    )
    assert status == 204
    assert not (d / "analysis_005930_daily.png").exists()


def test_delete_chart_file_rejects_internal_symlink(tmp_path, monkeypatch):
    d = tmp_path / "sec_chart_internal"
    d.mkdir()
    real = d / "real.png"
    real.write_bytes(b"real")
    link = d / "link.png"
    try:
        os.symlink(str(real), str(link))
    except OSError as e:
        if getattr(e, "winerror", None) != 1314:
            raise
        # Windows without symlink privilege: still verify the islink guard path.
        link.write_bytes(b"fake-link")
        real_islink = os.path.islink
        monkeypatch.setattr(wd.os.path, "islink",
                            lambda p: True if os.path.basename(p) == "link.png" else real_islink(p))
    ok, msg = wd.delete_chart_file(str(d), "link.png")
    assert (ok, msg) == (False, "not found")
    assert real.exists() and link.exists()


def test_delete_chart_file_skips_symlinked_thumb(tmp_path, monkeypatch):
    d = tmp_path / "sec_chart_thumb"
    thumbs = d / wd.THUMB_DIRNAME
    thumbs.mkdir(parents=True)
    target = d / "a.png"
    target.write_bytes(b"a")
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"secret")
    thumb_link = thumbs / "a.png"
    try:
        os.symlink(str(outside), str(thumb_link))
    except OSError as e:
        if getattr(e, "winerror", None) != 1314:
            raise
        # Windows without symlink privilege: verify symlinked thumb is skipped.
        thumb_link.write_bytes(b"fake-thumb-link")
        real_islink = os.path.islink
        monkeypatch.setattr(
            wd.os.path, "islink",
            lambda p: True if os.path.normcase(str(p)) == os.path.normcase(str(thumb_link)) else real_islink(p),
        )
    ok, msg = wd.delete_chart_file(str(d), "a.png")
    assert (ok, msg) == (True, "ok")
    assert not target.exists()
    assert outside.exists(), "must not follow symlinked thumbnail"
    assert thumb_link.exists(), "must not remove symlinked thumbnail"


def test_delete_chart_file_rejects_traversal_name(tmp_path):
    d = tmp_path / "sec_chart_trav"
    d.mkdir()
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"secret")
    assert wd.delete_chart_file(str(d), "../outside.png") == (False, "not found")
    assert outside.exists()


def test_webchart_html_removes_innerhtml_and_inline_cardclick(tmp_path, monkeypatch):
    d = tmp_path / "sec_chart_html"
    d.mkdir()
    (d / "analysis_005930_daily.png").write_bytes(b"png")
    monkeypatch.setattr(wd, "resolve_stock_name", lambda code, ov: '<b>"test\'</b>')
    wd.update_chart_index(str(d))
    html_txt = (d / "index.html").read_text(encoding="utf-8")
    assert "innerHTML" not in html_txt
    assert "cardClick(" not in html_txt
    assert 'data-src="analysis_005930_daily.png?v=' in html_txt
    assert "&lt;b&gt;" in html_txt


# ─────────────────────────────────────────────
# 4. Log/header masking and account redaction
# ─────────────────────────────────────────────

@pytest.mark.parametrize("sample,secret", [
    ("Headers: {'appKey': 'MYREALAPPKEY', 'appSecret': 'MYREALAPPSECRET'}", "MYREALAPPKEY"),
    ("Headers: {'appKey': 'MYREALAPPKEY', 'appSecret': 'MYREALAPPSECRET'}", "MYREALAPPSECRET"),
    ('{"client_secret": "TOSS_SECRET_XYZ", "access_token": "TOK_123"}', "TOSS_SECRET_XYZ"),
    ('{"client_secret": "TOSS_SECRET_XYZ", "access_token": "TOK_123"}', "TOK_123"),
    ('{"secret": "PLAIN_JSON_SECRET_42"}', "PLAIN_JSON_SECRET_42"),
    ("{'Secret': 'MIXED_CASE_DICT_SECRET_42'}", "MIXED_CASE_DICT_SECRET_42"),
    ("{'X-API-KEY': 'skm_secret_value'}", "skm_secret_value"),
    ('{"accountNo": "1234567890"}', "1234567890"),
    ("url?client_secret=QS_SECRET_99&ok=1", "QS_SECRET_99"),
    ("url?access_token=QS_TOK_99&ok=1", "QS_TOK_99"),
])
def test_mask_sensitive_handles_case_and_json_dicts(sample, secret):
    out = config.mask_sensitive(sample)
    assert secret not in out
    assert ("***MASKED***" in out) or ("****" in out)


def test_toss_resolve_account_seq_masks_account_in_log(caplog, monkeypatch):
    from brokers import toss_api
    monkeypatch.setattr(config.session, "toss_account_seq", None, raising=False)
    monkeypatch.setattr(config.session, "toss_acc_num", "", raising=False)
    monkeypatch.setattr(config.session, "cano", "", raising=False)
    monkeypatch.setattr(toss_api, "get_accounts", lambda: [
        {"accountNo": "12345678901", "accountSeq": 42, "accountType": "GENERAL"}
    ])
    with caplog.at_level(logging.INFO):
        seq = toss_api.resolve_account_seq(force=True)
    assert seq == 42
    joined = "\n".join(r.getMessage() for r in caplog.records)
    assert "12345678901" not in joined
    assert "8901" in joined


def test_api_auth_debug_headers_mask_token_and_appkey():
    src = (ROOT / "api" / "auth.py").read_text(encoding="utf-8")
    assert "[:20]" not in src, "must not expose first 20 chars of authorization header"
    assert "'appKey'" in src and "masked_headers['appKey'] = \"********\"" in src
    assert 'masked_headers[\'authorization\'] = "Bearer ***MASKED***"' in src


def test_api_http_debug_prints_are_masked():
    from api import http as api_http
    src = inspect.getsource(api_http.ThrottledSession.request)
    for label in ("Params:", "Body Data:", "JSON Data:", "Response Data:"):
        line = next(ln for ln in src.splitlines() if label in ln)
        assert "config.mask_sensitive(" in line, f"unmasked debug print: {line}"


def test_account_and_reserve_warning_logs_mask_cano():
    from modules import account, reserved_order_monitor
    acc_src = inspect.getsource(account.sync_today_trades)
    assert "당일 체결 동기화 실패({_mask_account(cano)}-" in acc_src
    res_src = inspect.getsource(reserved_order_monitor)
    assert "보유분석 실패({_mask_account(cano)})" in res_src


# ─────────────────────────────────────────────
# 5. SQL parameterization & .gitignore
# ─────────────────────────────────────────────

def test_db_cleanup_queries_are_parameterized():
    src = inspect.getsource(db_manager.DBManager.cleanup_old_data)
    assert "date('now', ?)" in src and "-{days_to_keep}" not in src
    vac_src = inspect.getsource(db_manager.DBManager.run_vacuum)
    assert "date('now', ?)" in vac_src and "-{retention_days}" not in src

    mgr = db_manager.db
    conn = sqlite3.connect(mgr.db_path)
    conn.execute("DELETE FROM trades")
    conn.execute(
        "INSERT INTO trades (time, code, name, type, price, qty, order_status) "
        "VALUES ('2000-01-01 09:00:00', '005930', '삼성전자', '매수', '100', '1', '체결')"
    )
    conn.execute(
        "INSERT INTO trades (time, code, name, type, price, qty, order_status) "
        "VALUES (datetime('now'), '000660', 'SK하이닉스', '매수', '100', '1', '체결')"
    )
    conn.commit()
    conn.close()
    mgr.cleanup_old_data(30)
    conn = sqlite3.connect(mgr.db_path)
    codes = [r[0] for r in conn.execute("SELECT code FROM trades").fetchall()]
    conn.close()
    assert codes == ["000660"]


def test_gitignore_excludes_credentials_and_keys():
    lines = {ln.strip() for ln in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
             if ln.strip() and not ln.strip().startswith("#")}
    for pat in (".env", ".htsrc", "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "*.keystore",
                "id_rsa*", "id_ed25519*"):
        assert pat in lines, f"missing .gitignore entry: {pat}"
