import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "make_dist", Path(__file__).resolve().parents[1] / "make_dist.py"
)
md = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(md)


def test_never_blocks_secret_files():
    for name in [
        "config.yaml",
        "credentials.json",
        "token.json",
        "token.jso789n",
        "service_account.json",
        "my-service_account-key.json",
        "python.local.bat",
        ".dist-deny",
    ]:
        assert md.NEVER.search(name), name
    assert not md.NEVER.search("config.example.yaml")
    assert not md.NEVER.search("receipt_ledger/config.py")


def test_scan_detects_secrets(tmp_path, monkeypatch):
    monkeypatch.setattr(md, "ROOT", tmp_path)
    bad = tmp_path / "a.txt"
    bad.write_text(
        "key AIza" + "x" * 35 + "\nbot 123456789:" + "A" * 35 + "\nchat -100" + "5" * 10 + "\n",
        encoding="utf-8",
    )
    ok = tmp_path / "b.txt"
    ok.write_text('gemini_api_key: "여기에_API_키"\n"-1001234567890": "영업팀"\n', encoding="utf-8")
    problems = md.scan([bad, ok], ["홍길동"])
    joined = "\n".join(problems)
    assert "Google API 키" in joined
    assert "봇 토큰" in joined
    assert "-100" + "5" * 10 in joined
    assert "b.txt" not in joined


def test_scan_deny_words(tmp_path, monkeypatch):
    monkeypatch.setattr(md, "ROOT", tmp_path)
    f = tmp_path / "c.md"
    f.write_text("담당: 홍길동", encoding="utf-8")
    assert md.scan([f], ["홍길동"])
