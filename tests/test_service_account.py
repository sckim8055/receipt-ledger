"""서비스 계정 모드(v0.8.0) — 인증 선택, 미러 시트 생성 불가 시 처리, 권한 오류 안내."""

import json
from types import SimpleNamespace

from googleapiclient.errors import HttpError

from receipt_ledger.storage import google_io
from receipt_ledger.storage.google_io import GoogleClients, access_hint
from receipt_ledger.storage.sheets import MirrorSheets

SA = {"type": "service_account", "client_email": "bot@proj.iam.gserviceaccount.com"}


def _http_error(status: int) -> HttpError:
    return HttpError(SimpleNamespace(status=status, reason="x"), b"{}")


def test_service_account_used_when_key_file_exists(tmp_path, monkeypatch):
    key = tmp_path / "service_account.json"
    key.write_text(json.dumps(SA), encoding="utf-8")
    seen = {}

    def fake_from_file(path, scopes):
        seen["path"], seen["scopes"] = path, scopes
        return "SA-CREDS"

    monkeypatch.setattr(
        google_io.service_account.Credentials,
        "from_service_account_file",
        staticmethod(fake_from_file),
    )
    c = GoogleClients(tmp_path, tmp_path / "credentials.json", key)
    assert c.uses_service_account
    assert c.service_account_email == SA["client_email"]
    assert c._credentials() == "SA-CREDS"
    assert seen["scopes"] == google_io.SCOPES


def test_oauth_used_when_no_key_file(tmp_path):
    c = GoogleClients(tmp_path, tmp_path / "credentials.json", tmp_path / "missing.json")
    assert not c.uses_service_account
    assert c.service_account_email == ""


def test_access_hint_only_for_service_account_permission_errors(tmp_path):
    key = tmp_path / "sa.json"
    key.write_text(json.dumps(SA), encoding="utf-8")
    sa = GoogleClients(tmp_path, tmp_path / "c.json", key)
    oauth = GoogleClients(tmp_path, tmp_path / "c.json", None)
    assert SA["client_email"] in access_hint(_http_error(403), sa)
    assert access_hint(_http_error(404), sa)
    assert access_hint(_http_error(500), sa) == ""
    assert access_hint(_http_error(403), oauth) == ""
    assert access_hint(ValueError("x"), sa) == ""


# ---------- 미러 시트: 서비스 계정은 새 파일을 못 만든다 ----------


class _Exec:
    def __init__(self, result=None, error=None):
        self._r, self._e = result, error

    def execute(self):
        if self._e:
            raise self._e
        return self._r


class _FakeDrive:
    def __init__(self, found):
        self.found = found

    def files(self):
        return self

    def list(self, **kw):
        self.query = kw["q"]
        return _Exec({"files": [{"id": f} for f in self.found]})


class _FakeSheets:
    def __init__(self, create_error=None, tabs=("청구내역",)):
        self.create_error = create_error
        self.tabs = list(tabs)
        self.added = []
        self.created = False

    def spreadsheets(self):
        return self

    def create(self, **kw):
        self.created = True
        return _Exec({"spreadsheetId": "NEW"}, self.create_error)

    def get(self, **kw):
        return _Exec({"sheets": [{"properties": {"title": t}} for t in self.tabs]})

    def batchUpdate(self, **kw):
        self.added += [r["addSheet"]["properties"]["title"] for r in kw["body"]["requests"]]
        return _Exec({})


def _clients(drive, sheets, sa=True):
    return SimpleNamespace(
        drive=drive,
        sheets=sheets,
        uses_service_account=sa,
        service_account_email="bot@proj.iam.gserviceaccount.com" if sa else "",
    )


def test_mirror_found_by_title_is_registered_and_tabs_added(tmp_path):
    sheets = _FakeSheets(tabs=["Sheet1"])
    m = MirrorSheets(_clients(_FakeDrive(["SHARED"]), sheets), tmp_path / "mirrors.json")
    sid = m._ensure_spreadsheet("team:회사", "영수증장부-회사", ["청구내역", "요약"])
    assert sid == "SHARED" and not sheets.created
    assert sheets.added == ["청구내역", "요약"]
    assert json.loads((tmp_path / "mirrors.json").read_text(encoding="utf-8")) == {
        "team:회사": "SHARED"
    }
    assert "영수증장부-회사" in m._c.drive.query


def test_service_account_create_failure_skips_without_crashing(tmp_path, caplog):
    sheets = _FakeSheets(create_error=_http_error(403))
    m = MirrorSheets(_clients(_FakeDrive([]), sheets), tmp_path / "mirrors.json")
    assert m._ensure_spreadsheet("person:민수", "영수증장부-민수", ["청구내역"]) == ""
    assert "영수증장부-민수" in caplog.text and "bot@proj" in caplog.text
    assert not (tmp_path / "mirrors.json").exists()
    m.sync_person("민수", [], "a@b.c")  # 시트가 없으면 조용히 건너뛴다


def test_oauth_create_failure_still_raises(tmp_path):
    sheets = _FakeSheets(create_error=_http_error(500))
    m = MirrorSheets(_clients(_FakeDrive([]), sheets, sa=False), tmp_path / "mirrors.json")
    try:
        m._ensure_spreadsheet("team:x", "영수증장부-x", ["청구내역"])
    except HttpError:
        return
    raise AssertionError("OAuth 모드의 생성 실패는 숨기면 안 된다")
