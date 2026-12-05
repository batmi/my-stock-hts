"""기동 때 설정 확인 줄의 계좌번호는 뒤 4자리만 보인다 · 토큰 캐시는 소유자만 읽는다.

[왜] 기동 화면은 진단용으로 캡처해 공유하는 일이 잦다(2026-12-05 파이 측정 도구 출력에
 토스 계좌번호 전체가 그대로 실려 나갔다). 로그는 config.mask_sensitive 가 계좌번호를 뒤
 4자리만 남기는데, 화면 출력(console.print)은 로깅 계층을 지나지 않아 평문이었다.
 같은 규약(뒤 4자리)을 화면에도 쓴다 — 어느 계좌로 떴는지는 알아볼 수 있어야 한다.
"""
import os
from unittest.mock import patch

import pytest

import config
from core.session import SessionManager, _mask_account

# 실제 계좌가 아닌 가짜 번호만 쓴다.
_TOSS = "123-45-678901"


def test_뒤_4자리만_남기고_구분자는_그대로():
    assert _mask_account(_TOSS) == "***-**-**8901"
    assert _mask_account("12345678") == "****5678"
    assert _mask_account("") == "" and _mask_account(None) == ""
    assert _mask_account("1234") == "1234", "4자리 이하면 가릴 것이 없다"


def test_토스_모드_기동_화면에_계좌번호_전체가_없다(monkeypatch, capsys):
    monkeypatch.setenv("TOSS_APP_KEY", "T")
    monkeypatch.setenv("TOSS_APP_SECRET", "S")
    monkeypatch.setenv("TOSS_ACC_NUM", _TOSS)
    s = SessionManager()
    s.initialize(mode="3")
    out = capsys.readouterr().out
    assert _TOSS not in out and "678901" not in out
    assert "***-**-**8901" in out
    assert s.toss_acc_num == _TOSS, "가리는 것은 화면뿐 — 계좌 선택에 쓰는 값은 그대로다"


def test_한투_모드_기동_화면에_수동_자동_계좌번호_전체가_없다(monkeypatch, capsys):
    monkeypatch.setenv("REAL_APP_KEY", "K")
    monkeypatch.setenv("REAL_APP_SECRET", "S")
    monkeypatch.setenv("REAL_ACC_NUM", "12345678-01")
    monkeypatch.setenv("AUTO_ACC_NUM", "87654321-22")
    s = SessionManager()
    s.initialize(mode="2")
    out = capsys.readouterr().out
    assert "12345678" not in out and "87654321" not in out
    assert "****5678-01" in out and "****4321-22" in out
    assert s.cano == "12345678" and s.auto_cano == "87654321"


def test_가상투자_표시용_계좌번호도_가린다(monkeypatch, capsys):
    monkeypatch.setenv("VIRT_APP_KEY", "V")
    monkeypatch.setenv("VIRT_APP_SECRET", "S")
    monkeypatch.setenv("VIRT_ACC_NUM", "11112222-01")
    s = SessionManager()
    with patch.object(s, "_activate_paper_mode"):
        s.initialize(mode="1")
    out = capsys.readouterr().out
    assert "11112222" not in out
    assert "****2222-01" in out


@pytest.mark.skipif(os.name == "nt", reason="POSIX 권한 비트")
def test_토큰_캐시는_소유자만_읽는다(monkeypatch, tmp_path):
    path = tmp_path / "token_cache.json"
    monkeypatch.setattr(config, "TOKEN_CACHE_FILE", str(path))
    old = os.umask(0o022)
    try:
        SessionManager()._save_token_cache({"TOSS": {"access_token": "x", "token_expired": "2099-01-01 00:00:00"}})
    finally:
        os.umask(old)
    assert os.stat(path).st_mode & 0o777 == 0o600
