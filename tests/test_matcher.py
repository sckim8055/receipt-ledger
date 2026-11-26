"""사진 ↔ 메시지 매칭 테스트 — 모호 매칭이 '확인필요' 재료가 되는지 포함."""

from pathlib import Path

from receipt_ledger.config import DEFAULT_FILENAME_PATTERNS
from receipt_ledger.kakao_parser import parse_export
from receipt_ledger.photo_matcher import collect_images, match_photos

FIXTURES = Path(__file__).parent / "fixtures"
MARKERS = ["사진"]


def _make_images(folder: Path, names: list[str]) -> list[Path]:
    paths = []
    for i, name in enumerate(names):
        p = folder / name
        p.write_bytes(b"fake-image-bytes-" + str(i).encode())
        paths.append(p)
    return paths


def test_unique_minute_matches_sender(tmp_path):
    messages = parse_export(FIXTURES / "sample_export_pc.txt", MARKERS)
    images = _make_images(
        tmp_path,
        [
            "KakaoTalk_Photo_2026-08-21-14-31-07.jpeg",
            "KakaoTalk_Photo_2026-08-21-17-02-33.jpeg",
        ],
    )
    uploads, problems = match_photos("1팀", messages, images, DEFAULT_FILENAME_PATTERNS)
    assert len(uploads) == 2
    by_name = {u.image_path.name: u for u in uploads}
    assert by_name["KakaoTalk_Photo_2026-08-21-14-31-07.jpeg"].sender == "김지훈"
    assert by_name["KakaoTalk_Photo_2026-08-21-17-02-33.jpeg"].sender == "박서연"
    assert not any(u.ambiguous_match for u in uploads)
    assert problems == []


def test_same_minute_two_senders_marked_ambiguous(tmp_path):
    messages = parse_export(FIXTURES / "sample_export_pc.txt", MARKERS)
    images = _make_images(
        tmp_path,
        [
            "KakaoTalk_Photo_2026-08-22-09-15-01.jpeg",
            "KakaoTalk_Photo_2026-08-22-09-15-40.jpeg",
        ],
    )
    uploads, _ = match_photos("1팀", messages, images, DEFAULT_FILENAME_PATTERNS)
    assert len(uploads) == 2
    assert all(u.ambiguous_match for u in uploads)


def test_orphan_photo_reported_as_problem(tmp_path):
    messages = parse_export(FIXTURES / "sample_export_pc.txt", MARKERS)
    images = _make_images(tmp_path, ["KakaoTalk_Photo_2026-08-25-10-00-00.jpeg"])
    uploads, problems = match_photos("1팀", messages, images, DEFAULT_FILENAME_PATTERNS)
    assert uploads == []
    assert len(problems) == 1


def test_unreadable_filename_skipped(tmp_path):
    messages = parse_export(FIXTURES / "sample_export_pc.txt", MARKERS)
    images = _make_images(tmp_path, ["random_name.jpg"])
    uploads, problems = match_photos("1팀", messages, images, DEFAULT_FILENAME_PATTERNS)
    assert uploads == []
    assert "시각을 읽지 못해" in problems[0]


def test_context_text_collected(tmp_path):
    messages = parse_export(FIXTURES / "sample_export_pc.txt", MARKERS)
    images = _make_images(tmp_path, ["KakaoTalk_Photo_2026-08-21-14-31-07.jpeg"])
    uploads, _ = match_photos("1팀", messages, images, DEFAULT_FILENAME_PATTERNS)
    assert "회식" in uploads[0].context_text


def test_collect_images_filters_non_images(tmp_path):
    (tmp_path / "a.jpg").write_bytes(b"x")
    (tmp_path / "chat.txt").write_text("not an image", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "b.PNG").write_bytes(b"y")
    found = collect_images(tmp_path)
    assert sorted(p.name for p in found) == ["a.jpg", "b.PNG"]
