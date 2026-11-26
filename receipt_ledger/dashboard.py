"""대시보드 복사 링크 — 템플릿 보고서를 '내 원장 시트'에 연결한 새 보고서로 만든다.

데이터 스튜디오(구 루커 스튜디오) Linking API:
  https://datastudio.google.com/reporting/create?c.reportId=<템플릿>
      &ds.*.connector=googleSheets&ds.*.spreadsheetId=<원장ID>&ds.*.worksheetId=<원장 gid>
링크를 연 사람의 계정으로 새 보고서가 만들어지고, 차트·계산 필드·필터는 템플릿과 같다.
템플릿은 샘플 데이터 시트에 연결되어 있고 '링크가 있는 사용자 보기' 로 공유되어 있어야 한다.
"""

from __future__ import annotations

from urllib.parse import quote, urlencode

BASE = "https://datastudio.google.com/reporting/create"


def dashboard_create_url(
    template_report_id: str,
    spreadsheet_id: str,
    worksheet_gid: int,
    name: str = "영수증 비용 대시보드",
) -> str:
    if not template_report_id or not spreadsheet_id:
        return ""
    params = [
        ("c.reportId", template_report_id),
        ("r.reportName", name),
        ("ds.*.connector", "googleSheets"),
        ("ds.*.spreadsheetId", spreadsheet_id),
        ("ds.*.worksheetId", str(worksheet_gid)),
        ("ds.*.hasHeader", "true"),
        ("ds.*.refreshFields", "false"),
    ]
    return f"{BASE}?{urlencode(params, quote_via=quote, safe='*')}"
