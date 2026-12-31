"""modules/telegram_notify.py 보안 테스트: 봇 토큰 마스킹 및 마크다운 링크 URL 검증."""
import logging
from types import SimpleNamespace

import pytest

import config
from modules import telegram_notify

TOKEN = "123456789:AAFakeSecretToken_XYZ987"
CHAT_ID = "999888777"


@pytest.fixture(autouse=True)
def _telegram_security_env(monkeypatch):
    telegram_notify.reset_delivery_health()
    monkeypatch.setattr(config, "TELEGRAM_BOT_TOKEN", TOKEN, raising=False)
    monkeypatch.setattr(config, "TELEGRAM_CHAT_ID", CHAT_ID, raising=False)
    monkeypatch.setattr(telegram_notify, "_get_telegram_footer", lambda: "[HTS | 테스트]")
    monkeypatch.setattr(telegram_notify.time, "sleep", lambda *_: None)
    monkeypatch.setattr(telegram_notify.context, "is_screen_output_allowed", lambda: True)
    yield
    telegram_notify.reset_delivery_health()


@pytest.mark.parametrize("debug_level", ["TRACE", "DEBUG"])
def test_trace_and_debug_console_output_redacts_bot_token(monkeypatch, caplog, debug_level):
    monkeypatch.setattr(config, "SCREEN_DEBUG_LEVEL", debug_level, raising=False)
    printed = []
    monkeypatch.setattr(config.console, "print", lambda *args, **kwargs: printed.append(" ".join(map(str, args))))

    seen_urls = []

    def fake_post(url, data=None, timeout=None):
        seen_urls.append(url)
        return SimpleNamespace(status_code=200, text="ok")

    monkeypatch.setattr(telegram_notify.requests, "post", fake_post)

    with caplog.at_level(logging.INFO, logger=telegram_notify.__name__):
        ok = telegram_notify.send_telegram_message(
            f"alert with token {TOKEN} and /bot{TOKEN}/sendMessage",
            sync=True,
        )

    assert ok is True
    assert seen_urls == [f"https://api.telegram.org/bot{TOKEN}/sendMessage"]

    console_out = "\n".join(printed)
    assert TOKEN not in console_out
    assert f"/bot{TOKEN}" not in console_out
    assert "/bot[REDACTED]/sendMessage" in console_out
    if debug_level == "DEBUG":
        assert "[REDACTED]" in console_out

    assert TOKEN not in caplog.text
    assert f"/bot{TOKEN}" not in caplog.text


def test_send_message_exception_redacts_token_in_console_logger_and_last_error(monkeypatch, caplog):
    monkeypatch.setattr(config, "SCREEN_DEBUG_LEVEL", "TRACE", raising=False)
    printed = []
    monkeypatch.setattr(config.console, "print", lambda *args, **kwargs: printed.append(" ".join(map(str, args))))

    def fake_post(url, data=None, timeout=None):
        raise RuntimeError(
            f"Read timed out for https://api.telegram.org/bot{TOKEN}/sendMessage token={TOKEN}"
        )

    monkeypatch.setattr(telegram_notify.requests, "post", fake_post)

    with caplog.at_level(logging.ERROR, logger=telegram_notify.__name__):
        ok = telegram_notify.send_telegram_message("hello", sync=True)

    assert ok is False

    console_out = "\n".join(printed)
    last_error = telegram_notify.get_delivery_health()["last_error"]
    for sink in (console_out, caplog.text, last_error):
        assert TOKEN not in sink
        assert f"/bot{TOKEN}" not in sink
        assert "/bot[REDACTED]/sendMessage" in sink
        assert "[REDACTED]" in sink


@pytest.mark.parametrize(
    "response_body",
    [
        f"Unauthorized /bot{TOKEN}/sendMessage ({TOKEN})",
        ("x" * 95) + TOKEN,
    ],
)
def test_send_message_non_200_response_redacts_token(monkeypatch, caplog, response_body):
    monkeypatch.setattr(config, "SCREEN_DEBUG_LEVEL", "DEBUG", raising=False)
    printed = []
    monkeypatch.setattr(config.console, "print", lambda *args, **kwargs: printed.append(" ".join(map(str, args))))

    monkeypatch.setattr(
        telegram_notify.requests,
        "post",
        lambda url, data=None, timeout=None: SimpleNamespace(status_code=401, text=response_body),
    )

    with caplog.at_level(logging.ERROR, logger=telegram_notify.__name__):
        ok = telegram_notify.send_telegram_message("hello", sync=True)

    assert ok is False

    console_out = "\n".join(printed)
    last_error = telegram_notify.get_delivery_health()["last_error"]
    for sink in (console_out, caplog.text, last_error):
        assert TOKEN not in sink
        assert TOKEN[:10] not in sink
        assert f"/bot{TOKEN}" not in sink
    assert "[REDACTED]" in console_out
    assert "[REDACTED]" in caplog.text
    if len(response_body) <= 100:
        assert "[REDACTED]" in last_error
    else:
        assert "[REDA" in last_error


def test_send_photo_exception_and_non_200_redact_token(monkeypatch, caplog, tmp_path):
    monkeypatch.setattr(config, "SCREEN_DEBUG_LEVEL", "TRACE", raising=False)
    printed = []
    monkeypatch.setattr(config.console, "print", lambda *args, **kwargs: printed.append(" ".join(map(str, args))))

    img_file = tmp_path / "chart.png"
    img_file.write_bytes(b"png")

    def fake_post_exc(url, data=None, files=None, timeout=None):
        raise RuntimeError(f"Failed POST https://api.telegram.org/bot{TOKEN}/sendPhoto ({TOKEN})")

    monkeypatch.setattr(telegram_notify.requests, "post", fake_post_exc)

    with caplog.at_level(logging.ERROR, logger=telegram_notify.__name__):
        ok = telegram_notify.send_telegram_photo(str(img_file), caption="chart")

    assert ok is False
    console_out = "\n".join(printed)
    for sink in (console_out, caplog.text):
        assert TOKEN not in sink
        assert f"/bot{TOKEN}" not in sink
        assert "/bot[REDACTED]/sendPhoto" in sink

    caplog.clear()
    monkeypatch.setattr(
        telegram_notify.requests,
        "post",
        lambda url, data=None, files=None, timeout=None: SimpleNamespace(
            status_code=401,
            text=f"Forbidden /bot{TOKEN}/sendPhoto {TOKEN}",
        ),
    )

    with caplog.at_level(logging.ERROR, logger=telegram_notify.__name__):
        ok = telegram_notify.send_telegram_photo(str(img_file), caption="chart")

    assert ok is False
    assert TOKEN not in caplog.text
    assert f"/bot{TOKEN}" not in caplog.text
    assert "/bot[REDACTED]/sendPhoto" in caplog.text


@pytest.mark.parametrize("scheme", ["https", "http", "HTTPS"])
def test_markdown_link_http_https_escapes_url_and_text(monkeypatch, scheme):
    payloads = []

    def fake_post(url, data=None, timeout=None):
        payloads.append(data["text"])
        return SimpleNamespace(status_code=200, text="ok")

    monkeypatch.setattr(telegram_notify.requests, "post", fake_post)

    raw_url = f'{scheme}://example.com/q?a=1&b=2<c>"d"\'e\''
    raw_text = "A & <B> C"
    ok = telegram_notify.send_telegram_message(f"[{raw_text}]({raw_url})", sync=True)

    assert ok is True
    expected_url = (
        f"{scheme}://example.com/q?a=1&amp;b=2&lt;c&gt;&quot;d&quot;&#x27;e&#x27;"
    )
    expected_text = "A &amp; &lt;B&gt; C"
    assert f'<a href="{expected_url}">{expected_text}</a>' in payloads[0]


@pytest.mark.parametrize(
    "bad_url",
    [
        "javascript:alert(1)",
        "JavaScript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "tg://user?id=12345",
        "https:///no-host",
        "https://example.com/a\r\nb",
        "https://example.com/a\nb",
        "https://example.com/a\x00b",
    ],
)
def test_markdown_link_disallowed_schemes_and_control_chars_do_not_emit_anchor(monkeypatch, bad_url):
    payloads = []

    def fake_post(url, data=None, timeout=None):
        payloads.append(data["text"])
        return SimpleNamespace(status_code=200, text="ok")

    monkeypatch.setattr(telegram_notify.requests, "post", fake_post)

    ok = telegram_notify.send_telegram_message(f"[Click <here>]({bad_url})", sync=True)

    assert ok is True
    body = payloads[0]
    assert "<a " not in body
    assert "href=" not in body
    assert "Click &lt;here&gt;" in body
