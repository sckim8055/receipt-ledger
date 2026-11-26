"""고객 배포용 zip 만들기 — 허용 목록(allowlist) 방식 + 비밀정보 검사.

사용법 (프로그램 폴더에서):
    python make_dist.py            → dist/receipt-ledger-kit-v<버전>.zip
    python make_dist.py --check    → zip 은 만들지 않고 포함될 파일·검사 결과만 출력

원칙
  * 넣을 파일을 '목록에 있는 것만' 고른다. 새 파일이 생겨도 자동으로 섞여 들어가지 않는다.
  * config.yaml, credentials.json, service_account.json, token*, python.local.bat,
    데이터·백업·배포 폴더, docs/*.docx 는 목록에 없으므로 절대 포함되지 않는다.
  * 포함 대상 파일 내용에서 API 키·봇 토큰·개인키·실제 chat_id 같은 패턴이 보이면 중단한다.
  * 추가로 막고 싶은 문자열(내 이메일, 가족 이름 등)은 .dist-deny 파일에 한 줄에 하나씩 적는다.
    (.dist-deny 자체는 배포되지 않는다)
"""

from __future__ import annotations

import argparse
import re
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent

# 포함할 파일 (glob, ROOT 기준)
INCLUDE = [
    "README.md",
    "SETUP_GUIDE.md",
    "config.example.yaml",
    "pyproject.toml",
    "requirements.txt",
    ".gitignore",
    "make_dist.py",
    "install.bat",
    "init.bat",
    "run.bat",
    "retry.bat",
    "watch.bat",
    "telegram.bat",
    "telegram-ids.bat",
    "receipt_ledger/**/*.py",
    "tests/**/*.py",
    "tests/fixtures/*.txt",
    "samples/*",
]

# 목록에 걸려도 절대 넣지 않을 이름 (이중 안전장치)
NEVER = re.compile(
    r"(^|/)(config\.yaml|credentials\.json|token[^/]*|[^/]*service_account[^/]*\.json"
    r"|python\.local\.bat|\.dist-deny|[^/]*\.key)$",
    re.IGNORECASE,
)
NEVER_DIRS = (
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    "_backup",
    "배포",
    "dist",
    "receipt-ledger-data",
    "state",
    ".venv",
)

# 내용 검사 패턴 — 실제 비밀값 모양만 잡는다 (예시 자리표시는 통과)
SECRET_PATTERNS = {
    "Google API 키": re.compile(r"AIza[0-9A-Za-z_\-]{30,}"),
    "텔레그램 봇 토큰": re.compile(r"\b\d{8,10}:[A-Za-z0-9_\-]{35}\b"),
    "개인키": re.compile(r"-----BEGIN (RSA |EC )?PRIVATE KEY-----"),
    "서비스계정 키 필드": re.compile(r"\"private_key(_id)?\"\s*:"),
    "OAuth 클라이언트 비밀": re.compile(r"GOCSPX-[0-9A-Za-z_\-]{20,}"),
    "OAuth 리프레시 토큰": re.compile(r"\b1//[0-9A-Za-z_\-]{30,}"),
}
# 예시 chat_id 는 허용
ALLOWED_CHAT_IDS = {"-1001234567890", "-1009876543210"}
CHAT_ID = re.compile(r"-100\d{9,13}")


def version() -> str:
    text = (ROOT / "receipt_ledger" / "__init__.py").read_text(encoding="utf-8")
    m = re.search(r"__version__\s*=\s*[\"']([^\"']+)", text)
    return m.group(1) if m else "0.0.0"


def collect() -> list[Path]:
    files: set[Path] = set()
    for pattern in INCLUDE:
        for p in ROOT.glob(pattern):
            if not p.is_file():
                continue
            rel = p.relative_to(ROOT).as_posix()
            if NEVER.search(rel) or any(part in NEVER_DIRS for part in p.relative_to(ROOT).parts):
                continue
            files.add(p)
    return sorted(files)


def deny_words() -> list[str]:
    f = ROOT / ".dist-deny"
    if not f.exists():
        return []
    words = []
    for line in f.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            words.append(line)
    return words


def scan(files: list[Path], words: list[str]) -> list[str]:
    problems = []
    for p in files:
        rel = p.relative_to(ROOT).as_posix()
        if rel == "make_dist.py":
            continue  # 패턴 정의 자체
        try:
            text = p.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for label, rx in SECRET_PATTERNS.items():
            if rx.search(text):
                problems.append(f"{rel}: {label} 모양의 값")
        for m in CHAT_ID.finditer(text):
            if m.group(0) not in ALLOWED_CHAT_IDS:
                problems.append(f"{rel}: 실제 텔레그램 chat_id 로 보이는 값 {m.group(0)}")
        for w in words:
            if w.casefold() in text.casefold():
                problems.append(f"{rel}: .dist-deny 단어 포함 ({w[:2]}…)")
    return problems


def main() -> int:
    ap = argparse.ArgumentParser(description="고객 배포용 zip 만들기")
    ap.add_argument("--check", action="store_true", help="zip 없이 목록·검사만")
    args = ap.parse_args()

    files = collect()
    missing = [
        f
        for f in ("SETUP_GUIDE.md", "config.example.yaml", "requirements.txt")
        if not (ROOT / f).exists()
    ]
    problems = scan(files, deny_words())

    print(f"포함 파일 {len(files)}개:")
    for p in files:
        print("  ", p.relative_to(ROOT).as_posix())
    if missing:
        print("필수 파일 없음:", ", ".join(missing))
    if problems:
        print("\n[중단] 비밀정보/개인정보로 보이는 내용이 있습니다:")
        for msg in problems:
            print("  -", msg)
        return 1
    if missing:
        return 1
    if args.check:
        print("\n검사 통과 (--check: zip 은 만들지 않음)")
        return 0

    out_dir = ROOT / "dist"
    out_dir.mkdir(exist_ok=True)
    name = f"receipt-ledger-kit-v{version()}"
    out = out_dir / f"{name}.zip"
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for p in files:
            z.write(p, f"{name}/{p.relative_to(ROOT).as_posix()}")
    print(f"\n완료: {out} ({out.stat().st_size // 1024} KB)")
    print(
        "보내기 전 확인: zip 안에 config.yaml·*.json 키 파일이 없는지 한 번 더 보세요."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
