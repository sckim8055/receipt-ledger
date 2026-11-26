from urllib.parse import parse_qs, urlparse

from receipt_ledger.config import DEFAULT_DASHBOARD_TEMPLATE
from receipt_ledger.dashboard import dashboard_create_url
from receipt_ledger.storage.sheets import LedgerSheet


def test_url_has_linking_params():
    url = dashboard_create_url("tpl-1", "SHEET_ID", 12345)
    u = urlparse(url)
    assert u.netloc == "datastudio.google.com" and u.path == "/reporting/create"
    q = parse_qs(u.query)
    assert q["c.reportId"] == ["tpl-1"]
    assert q["ds.*.connector"] == ["googleSheets"]
    assert q["ds.*.spreadsheetId"] == ["SHEET_ID"]
    assert q["ds.*.worksheetId"] == ["12345"]
    assert q["r.reportName"] == ["영수증 비용 대시보드"]
    assert "ds.*." in url  # 와일드카드 별칭은 인코딩하지 않는다


def test_url_empty_without_template_or_sheet():
    assert dashboard_create_url("", "S", 0) == ""
    assert dashboard_create_url("T", "", 0) == ""


def test_default_template_set():
    assert DEFAULT_DASHBOARD_TEMPLATE


class _Req:
    def __init__(self, data):
        self._d = data

    def execute(self):
        return self._d


class _Sheets:
    def __init__(self, data):
        self._d = data

    def spreadsheets(self):
        return self

    def get(self, **_kw):
        return _Req(self._d)


class _Clients:
    def __init__(self, data):
        self.sheets = _Sheets(data)


def test_ledger_gid_found_and_missing():
    data = {
        "sheets": [
            {"properties": {"title": "설정", "sheetId": 7}},
            {"properties": {"title": "원장", "sheetId": 991}},
        ]
    }
    assert LedgerSheet(_Clients(data), "x").ledger_gid() == 991
    assert LedgerSheet(_Clients({"sheets": []}), "x").ledger_gid() is None
