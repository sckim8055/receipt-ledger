"""만료된 토큰(invalid_grant)이면 오류로 멈추지 않고 브라우저 재로그인으로 넘어가야 한다."""

from google.auth.exceptions import RefreshError

from receipt_ledger.storage import google_io


class _Expired:
    expired = True
    refresh_token = "r"
    valid = False

    def refresh(self, request):
        raise RefreshError("invalid_grant: Bad Request")


class _Fresh:
    valid = True

    def to_json(self):
        return "{}"


def test_expired_refresh_token_falls_back_to_browser_login(tmp_path, monkeypatch):
    (tmp_path / "token.json").write_text("{}", encoding="utf-8")
    cred_file = tmp_path / "credentials.json"
    cred_file.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(
        google_io.Credentials, "from_authorized_user_file", staticmethod(lambda *a: _Expired())
    )

    class _Flow:
        def run_local_server(self, port):
            return _Fresh()

    monkeypatch.setattr(
        google_io.InstalledAppFlow,
        "from_client_secrets_file",
        staticmethod(lambda *a: _Flow()),
    )
    creds = google_io.GoogleClients(tmp_path, cred_file)._credentials()
    assert isinstance(creds, _Fresh)
