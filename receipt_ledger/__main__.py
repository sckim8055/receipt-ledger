"""python -m receipt_ledger 진입점.

cli 를 import 하기 전에 파이썬 버전부터 확인한다 — 이 프로그램은 3.11+
문법(enum.StrEnum 등)을 쓰므로, 오래된 파이썬이 PATH 에 먼저 잡혀 있으면
알 수 없는 AttributeError 대신 원인과 조치를 바로 알려주기 위해서다.
(실제 사례: PC 에 3.9 와 3.14 가 함께 설치되어 있어 3.9 가 실행됨)
"""

import sys

_REQUIRED = (3, 11)

if sys.version_info < _REQUIRED:
    sys.stderr.write(
        f"[파이썬 버전 오류] 이 프로그램은 Python {_REQUIRED[0]}.{_REQUIRED[1]} 이상이 필요한데,\n"
        f"지금 실행된 것은 Python {sys.version_info.major}.{sys.version_info.minor} 입니다:\n"
        f"  {sys.executable}\n\n"
        "해결 방법 (둘 중 하나):\n"
        "  1) https://www.python.org/downloads/ 에서 최신 파이썬을 설치하세요\n"
        "     (설치 첫 화면의 'Add python.exe to PATH' 체크 필수).\n"
        "  2) 이미 새 파이썬이 있다면, .bat 파일 안의 python 을 그 파이썬의\n"
        '     전체 경로로 바꾸세요. 예: "C:\\Python314\\python.exe" -m receipt_ledger ...\n'
    )
    raise SystemExit(2)

from .cli import main  # noqa: E402 — 버전 확인 후에 import 해야 안전하다

raise SystemExit(main())
