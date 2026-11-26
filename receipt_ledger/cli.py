"""명령줄 진입점.

python -m receipt_ledger run            # 1회 처리 (config 의 dry_run 설정 따름)
python -m receipt_ledger run --real     # dry_run 설정을 무시하고 실제 기록
python -m receipt_ledger watch          # 폴더 감시 상주 모드
python -m receipt_ledger init           # 구글 로그인 + 원장 시트 구조 생성
python -m receipt_ledger recategorize   # 기록된 행의 카테고리 다시 계산 (--dry-run 먼저)
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import __version__
from .config import ConfigError, load_config, require
from .log import setup as setup_logging


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="receipt-ledger", description="카톡 영수증 장부")
    parser.add_argument("--config", default="config.yaml", help="설정 파일 경로")
    parser.add_argument("--verbose", action="store_true", help="상세 로그")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="감시 폴더를 1회 처리")
    run_p.add_argument("--real", action="store_true", help="dry_run 설정 무시하고 실제 기록")
    run_p.add_argument("--dry-run", action="store_true", help="강제로 dry-run 실행")

    sub.add_parser("watch", help="폴더 감시 상주 모드 (카톡 내보내기 방식)")
    sub.add_parser("init", help="구글 로그인 및 원장 시트 구조 생성")
    sub.add_parser("retry", help="추출 실패로 '확인필요'가 된 건을 보관 원본으로 재추출")
    rc = sub.add_parser("recategorize", help="기록된 원장·품목상세의 카테고리를 다시 계산")
    rc.add_argument("--dry-run", action="store_true", help="시트는 그대로 두고 바뀔 내용 CSV 만")
    rc.add_argument("--only-empty", action="store_true", help="빈칸(목록 밖 값)만 채우기")
    rc.add_argument("--ai", action="store_true", help="보관 원본을 Gemini 로 다시 판독해 분류")
    rc.add_argument(
        "--rename",
        action="append",
        default=[],
        metavar="옛이름=새이름",
        help="카테고리 이름 변경 (설정 탭+기존 행). '기타=' 처럼 비우면 삭제",
    )
    sub.add_parser("telegram", help="텔레그램 실시간 수집 상주 모드")
    sub.add_parser("telegram-ids", help="봇이 들어간 방들의 chat_id 를 출력 (설정용)")

    args = parser.parse_args(argv)

    try:
        cfg = load_config(Path(args.config))
    except ConfigError as e:
        print(f"[설정 오류] {e}", file=sys.stderr)
        return 2

    setup_logging(cfg.state_dir, args.verbose)

    try:
        if args.command == "run":
            if getattr(args, "real", False):
                cfg.dry_run = False
            if getattr(args, "dry_run", False):
                cfg.dry_run = True
            from .pipeline import run_once

            report = run_once(cfg)
            return 1 if report.errors else 0
        if args.command == "watch":
            from .watcher import watch

            watch(cfg)
            return 0
        if args.command == "init":
            return _init(cfg)
        if args.command == "retry":
            from .pipeline import retry_failed

            updated = retry_failed(cfg)
            print(f"재추출 완료: {updated}건 갱신")
            return 0
        if args.command == "recategorize":
            from .recategorize import parse_renames, recategorize

            try:
                renames = parse_renames(args.rename)
            except ValueError as e:
                print(f"[입력 오류] {e}", file=sys.stderr)
                return 2
            r = recategorize(
                cfg,
                dry_run=args.dry_run,
                only_empty=args.only_empty,
                use_ai=args.ai,
                renames=renames,
            )
            head = "[dry-run] 바뀔 내용" if args.dry_run else "재분류 완료"
            print(f"{head}: 원장 {r.receipt_changes}건 / 품목 {r.item_changes}행 "
                  f"(대상 영수증 {r.receipts_total}건)")
            if r.renamed_settings:
                print(f"설정 탭에서 이름 변경: {r.renamed_settings}칸")
            if r.skipped_failed:
                print(f"추출 실패 {r.skipped_failed}건은 건너뜀 → 먼저 retry 를 실행하세요.")
            if r.ai_failed:
                print(f"AI 재판독 실패 {r.ai_failed}건은 규칙 방식으로 분류했습니다.")
            print(f"상세 보고서: {r.report_path}")
            return 0
        if args.command == "telegram":
            from .telegram_source import run_telegram

            run_telegram(cfg)
            return 0
        if args.command == "telegram-ids":
            from .telegram_source import discover_chat_ids

            discover_chat_ids(cfg.telegram)
            return 0
    except ConfigError as e:
        print(f"[설정 오류] {e}", file=sys.stderr)
        return 2
    except Exception as e:  # 마지막 안전망 — 원인 파일은 로그에 남는다
        print(f"[오류] {e}", file=sys.stderr)
        hint = _google_access_hint(cfg, e)
        if hint:
            print(hint, file=sys.stderr)
            return 1
        raise
    return 0


def _google_access_hint(cfg, err: Exception) -> str:
    """서비스 계정 모드에서 403/404 가 나면 공유 안내를 돌려준다."""
    try:
        from .storage.google_io import GoogleClients, access_hint

        return access_hint(err, GoogleClients.from_config(cfg))
    except Exception:  # 안내 생성 실패가 원래 오류를 가리지 않게
        return ""


def _init(cfg) -> int:
    """최초 1회: 구글 로그인 → 원장 시트에 탭·헤더·수식 생성."""
    require(
        cfg.ledger_spreadsheet_id,
        "ledger_spreadsheet_id",
        "구글시트에서 빈 스프레드시트를 만들고 URL 의 ID 를 넣으세요.",
    )
    from .storage.google_io import GoogleClients
    from .storage.sheets import LedgerSheet

    clients = GoogleClients.from_config(cfg)
    if clients.uses_service_account:
        print(f"구글 인증: 서비스 계정 {clients.service_account_email} (토큰 만료 없음)")
    else:
        print("구글 인증: 본인 계정 로그인(OAuth) — 테스트 상태 앱이면 7일마다 재로그인 필요")
    ledger = LedgerSheet(clients, cfg.ledger_spreadsheet_id)
    ledger.ensure_structure()
    if ledger.ensure_category_settings(cfg.categories):
        print("설정 탭 K열(카테고리)·M~N열(키워드 규칙)에 config.yaml 의 분류를 옮겨 적었습니다.")
    print("초기화 완료 — 원장 시트가 준비되었습니다.")
    _print_dashboard_link(cfg, ledger)
    print("다음: 설정 탭에 팀장 이메일·이름 별칭·구성원 이메일을 채우세요.")
    print("      카테고리 추가·변경·삭제도 설정 탭에서 하면 바로 반영됩니다.")
    return 0


def _print_dashboard_link(cfg, ledger) -> None:
    """원장에 연결된 대시보드를 만드는 링크 출력 (실패해도 init 은 성공으로 둔다)."""
    if not cfg.dashboard_template_report_id:
        return
    from .dashboard import dashboard_create_url

    try:
        gid = ledger.ledger_gid()
    except Exception as e:  # noqa: BLE001 — 링크는 부가 기능
        print(f"(대시보드 링크 생략: 원장 탭 정보를 읽지 못함 — {e})")
        return
    if gid is None:
        print("(대시보드 링크 생략: '원장' 탭을 찾지 못함)")
        return
    url = dashboard_create_url(cfg.dashboard_template_report_id, cfg.ledger_spreadsheet_id, gid)
    print("")
    print("대시보드 만들기 — 원장 시트 소유자 계정으로 아래 링크를 열고")
    print("[수정 및 공유] 를 누르세요:")
    print(url)
    print("  ※ 영수증 링크가 'Cannot render URLs' 로 보이면: 리소스 > 추가된 데이터 소스 관리 >")
    print("     수정 > 데이터 사용자 인증 정보를 '소유자' 로 바꾸세요 (SETUP_GUIDE.md 9단계).")


if __name__ == "__main__":
    sys.exit(main())
