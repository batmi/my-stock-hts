"""공개 저장소에 실제 키·계좌번호가 올라가지 않는가 — tools/check_secrets.py 의 계약과 현재 상태.

여기 쓰는 비밀값 모양은 전부 이어 붙여 만든다 — 그대로 적으면 이 파일이 검사에 걸린다.
"""
import os
import subprocess

import pytest

from tests import conftest as test_conftest
from tools import check_secrets as cs

BOT = "123456789" + ":" + "A" * 35


@pytest.fixture
def repo(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    return tmp_path


def _add(repo, name, text):
    (repo / name).write_text(text, encoding="utf-8")
    subprocess.run(["git", "add", "-f", name], cwd=repo, check=True)


def test_tracked_files_hold_no_secrets():
    """실패 문구에는 위치와 변수 이름만 나온다(값은 찍지 않는다)."""
    # tests/conftest.py 의 fake_session_env 픽스처가 os.environ 에 넣은 가짜 키/계좌값은
    # ~/.htsrc 가 없는 CI·클린 환경에서 load_secrets() 에 섞여 테스트 파일 자체를 오탐한다.
    fake_env = {**test_conftest._FAKE_SESSION_ENV, **test_conftest._FAKE_SERVICE_ENV_DEFAULTS}
    clean_env = {k: v for k, v in os.environ.items() if fake_env.get(k) != v}
    assert cs.check_tracked(cs.load_secrets(environ=clean_env)) == []


@pytest.mark.parametrize("text", [
    BOT, "PS" + "a1" * 17, "eyJ" + "a" * 20 + "." + "b" * 30 + "." + "c" * 20,
    "crtfc_key=" + "0a" * 20, "AIza" + "x" * 35,
])
def test_known_shapes_are_found_without_the_secret_file(text):
    assert cs.scan("a.py", f"첫 줄\nx = '{text}'\n".encode(), {}) != []


@pytest.mark.parametrize("name", ["logs/system.log", "db/trade.db", "json/token_cache.json", ".env"])
def test_forbidden_file_kinds(name):
    assert cs.scan(name, b"", {}) != []
    assert cs.scan(".env.example", b"REAL_APP_KEY=\n", {}) == []


def test_real_values_are_read_from_the_secret_file(tmp_path):
    rc = tmp_path / "htsrc"
    rc.write_text('export REAL_ACC_NUM="98761234-01"   # 주석\nexport NEW_API_KEY=abcdefgh\n'
                  "export GEMINI_MODEL=gemini-x\nexport TOSS_ACC_NUM='999-88-777666'\n", encoding="utf-8")
    sec = cs.load_secrets(str(rc), environ={"REAL_ACC_NUM": "11112222-01"})
    assert "GEMINI_MODEL" not in sec, "비밀이 아닌 설정까지 막으면 README 도 못 쓴다"
    for text in ("98761234", "98761234-01", "abcdefgh", "99988777666", "999-88-777666"):
        hits = cs.scan("a.py", f"\n{text}\n".encode(), sec)
        assert [w for w, _ in hits] == ["a.py:2"], text
        assert text not in str(hits), "찾은 값을 그대로 출력했다"


def test_missing_secret_file_still_checks_shapes(tmp_path):
    assert cs.load_secrets(str(tmp_path / "없음"), environ={}) == {}


def test_staged_content_is_checked_not_the_working_copy(repo):
    _add(repo, "a.py", BOT)
    (repo / "a.py").write_text("깨끗함", encoding="utf-8")       # 작업 폴더만 고치고 다시 add 하지 않았다
    assert [w for w, _ in cs.check_staged({}, root=str(repo))] == ["a.py:1"]


def test_hooks_install_and_never_replace_another_hook(repo):
    assert cs.install_hooks(root=str(repo)) is True
    assert cs.install_hooks(root=str(repo)) is True, "다시 설치할 수 있어야 한다"
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\necho 남의 훅\n", encoding="utf-8")
    assert cs.install_hooks(root=str(repo)) is False
    assert "남의 훅" in hook.read_text(encoding="utf-8")
