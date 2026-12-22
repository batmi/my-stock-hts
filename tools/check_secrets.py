"""공개 저장소로 나가면 안 되는 값이 추적 파일·커밋에 들어 있는지 검사한다.

[왜 · 2026-12-22] 이 저장소는 공개다. 키·계좌번호는 로그 파일, 실측값을 옮겨 적은 테스트, 사고 경위를 적은
 주석·커밋 메시지로 섞여 들어가기 쉽고, 한 번 올라가면 지워도 이력에 남는다. 그래서 커밋 전에 기계가 막는다.

[두 가지로 본다]
 ① 모양 — 봇 토큰·KIS 앱키·JWT 처럼 생김새로 알 수 있는 것과, 올리면 안 되는 파일(로그·DB·토큰 캐시).
 ② 실제 값 — ~/.htsrc 와 환경변수에 있는 키·비밀번호·계좌번호. 계좌번호는 8자리 숫자라 모양만으로는
    날짜·종목 수량과 가릴 수 없다. 비밀 파일이 없는 기기에서는 ①만 본다.
 찾은 값은 출력하지 않는다 — 어느 파일 몇 번째 줄에 무엇(변수 이름)이 있는지만 적는다.

[실행]
  python tools/check_secrets.py                  # 추적 파일 전체
  python tools/check_secrets.py --install        # 이 기기의 git 커밋 훅으로 설치(기기마다 한 번)
  (훅이 부르는 형태) --staged · --message <파일>
 종료 코드: 0 없음, 1 발견. git 을 부르지 못하면 예외로 끝난다(훅에서는 커밋이 막힌다).
"""
import argparse
import os
import re
import shlex
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HTSRC = os.path.expanduser("~/.htsrc")

_SECRET_NAME = re.compile(r"KEY|SECRET|TOKEN|PASSWORD|_PW$|ACC_NUM$|CHAT_ID$|HTS_ID$")
_MIN_LEN = 6      # 이보다 짧은 값은 평범한 글자와 우연히 겹친다

PATTERNS = (
    ("텔레그램 봇 토큰", re.compile(rb"(?<!\d)\d{8,10}:[A-Za-z0-9_-]{35}(?![A-Za-z0-9_-])")),
    ("KIS 앱키", re.compile(rb"\bPS[A-Za-z0-9]{34}\b")),
    ("JWT 접근 토큰", re.compile(rb"eyJ[\w-]{10,}\.[\w-]{20,}\.[\w-]{10,}")),
    ("DART 인증키", re.compile(rb"crtfc_key=[0-9a-f]{40}")),
    ("구글 API 키", re.compile(rb"AIza[\w-]{35}")),
    ("GitHub 토큰", re.compile(rb"\bgh[pousr]_[A-Za-z0-9]{30,}")),
    ("개인키", re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
)
FORBIDDEN_FILE = re.compile(r"\.(log|db|db-wal|db-shm|pem)$|(^|/)(\.env|\.htsrc|token_cache[^/]*\.json)$")


def _read_htsrc(path):
    """`export 이름=값` 줄을 읽는다. 파일이 없으면 빈 dict."""
    out = {}
    if not os.path.exists(path):
        return out
    with open(path, encoding="utf-8") as f:
        for line in f:
            m = re.match(r"\s*(?:export\s+)?([A-Z][A-Z0-9_]*)=(.*)", line)
            if m:
                out[m[1]] = "".join(shlex.split(m[2], comments=True)[:1])
    return out


def load_secrets(htsrc=HTSRC, environ=None):
    """{이름: 바이트 값}. 계좌번호는 대시를 뗀 형태와 KIS 계좌의 앞 8자리도 함께 넣는다."""
    out = {}
    #  환경변수도 보되 비밀 파일이 이긴다 — pytest 는 계좌 환경변수를 가짜로 바꿔 놓는다(tests/conftest.py).
    for name, value in {**(os.environ if environ is None else environ), **_read_htsrc(htsrc)}.items():
        if not _SECRET_NAME.search(name) or len(value) < _MIN_LEN:
            continue
        out[name] = value.encode()
        if name.endswith("ACC_NUM"):
            digits = value.replace("-", "")
            out[f"{name}(대시 없음)"] = digits.encode()
            if len(digits) == 10:
                out[f"{name}(앞 8자리)"] = digits[:8].encode()
    return out


def scan(name, data, secrets):
    """[(위치, 무엇)] — 값은 담지 않는다."""
    found = []
    if FORBIDDEN_FILE.search(name):
        found.append((name, "올리면 안 되는 종류의 파일"))
    spots = [(m.start(), label) for label, p in PATTERNS for m in p.finditer(data)]
    for label, value in secrets.items():
        spots += [(m.start(), f"실제 값 {label}") for m in re.finditer(re.escape(value), data)]
    lines = {}
    for pos, label in spots:
        lines.setdefault(data.count(b"\n", 0, pos) + 1, set()).add(label)
    return found + [(f"{name}:{n}", ", ".join(sorted(labels))) for n, labels in sorted(lines.items())]


def _git(*args, root=ROOT):
    return subprocess.run(("git", *args), cwd=root, capture_output=True, check=True).stdout


def _names(raw):
    return [os.fsdecode(n) for n in raw.split(b"\0") if n]


def check_tracked(secrets, root=ROOT):
    found = []
    for name in _names(_git("ls-files", "-z", root=root)):
        path = os.path.join(root, name)
        if os.path.isfile(path):          # 지웠지만 아직 스테이징하지 않은 파일은 건너뛴다
            with open(path, "rb") as f:
                found += scan(name, f.read(), secrets)
    return found


def check_staged(secrets, root=ROOT):
    """커밋될 내용(작업 폴더가 아니라 스테이징된 내용)을 본다."""
    names = _names(_git("diff", "--cached", "--name-only", "--diff-filter=ACMRT", "-z", root=root))
    return [hit for n in names for hit in scan(n, _git("show", f":{n}", root=root), secrets)]


_HOOK_MARK = "# my-stock-hts check_secrets"
_HOOK = f"""#!/bin/sh
{_HOOK_MARK}
PY=.venv/bin/python
[ -x "$PY" ] || PY=python3
exec "$PY" tools/check_secrets.py %s
"""


def install_hooks(root=ROOT):
    """pre-commit(내용)·commit-msg(메시지) 훅을 쓴다. 남이 만든 훅이 있으면 건드리지 않고 False."""
    hooks = os.path.join(root, os.fsdecode(_git("rev-parse", "--git-path", "hooks", root=root)).strip())
    targets = {"pre-commit": "--staged", "commit-msg": '--message "$1"'}
    for name in targets:
        path = os.path.join(hooks, name)
        if os.path.exists(path):
            with open(path, encoding="utf-8", errors="replace") as f:
                if _HOOK_MARK not in f.read():
                    print(f"[비밀값 검사] 이미 다른 훅이 있어 설치하지 않았습니다: {path}")
                    return False
    os.makedirs(hooks, exist_ok=True)
    for name, args in targets.items():
        path = os.path.join(hooks, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(_HOOK % args)
        os.chmod(path, 0o755)
    print(f"[비밀값 검사] 커밋 훅을 설치했습니다: {hooks}")
    return True


def main(argv=None):
    ap = argparse.ArgumentParser(description="공개 저장소로 나가면 안 되는 값 검사")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--staged", action="store_true", help="스테이징된 내용만")
    g.add_argument("--message", metavar="파일", help="커밋 메시지 파일")
    g.add_argument("--install", action="store_true", help="git 커밋 훅으로 설치")
    a = ap.parse_args(argv)
    if a.install:
        return 0 if install_hooks() else 1

    secrets = load_secrets()
    if a.message:
        with open(a.message, "rb") as f:
            found = scan("커밋 메시지", f.read(), secrets)
    else:
        found = check_staged(secrets) if a.staged else check_tracked(secrets)
    if not found:
        return 0
    print("[비밀값 검사] 공개되면 안 되는 값이 있습니다(값은 표시하지 않습니다):", file=sys.stderr)
    for where, what in found:
        print(f"  {where} — {what}", file=sys.stderr)
    print("  가짜 값으로 바꾼 뒤 다시 커밋하세요.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
