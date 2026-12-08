"""上傳（/api/upload）與讀檔（/api/file）的邊界：副檔名大小寫、總量與單檔上限、空檔、檔頭檢查、開放範圍。
上傳資料夾一律換成 tmp_path，不碰正式的 uploads/。"""
import pytest
from fastapi.testclient import TestClient

from claude_chat import api as A
from claude_chat import config as C
from claude_chat.config import CONFIG

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 24


@pytest.fixture
def up(monkeypatch, tmp_path):
    monkeypatch.setitem(CONFIG, "auth_token", "")
    d = tmp_path / "uploads"
    monkeypatch.setattr(A, "UPLOAD_DIR", d)
    return d


def _post(name, data):
    return TestClient(A.app).post("/api/upload", files={"file": (name, data, "application/octet-stream")})


def test_uppercase_extension_from_iphone_is_accepted_and_saved_lowercase(up):
    r = _post("IMG_0001.JPG", b"\xff\xd8\xff\xe0" + b"\0" * 16)
    assert r.status_code == 200 and r.json()["name"].endswith(".jpg")


def test_quota_full_means_507_and_just_under_is_fine(up, monkeypatch):
    up.mkdir()
    monkeypatch.setattr(A, "UPLOAD_QUOTA", 10)
    (up / "old.bin").write_bytes(b"x" * 9)
    assert _post("a.png", PNG).status_code == 200
    up2 = up.parent / "uploads2"
    up2.mkdir()
    (up2 / "old.bin").write_bytes(b"x" * 10)
    monkeypatch.setattr(A, "UPLOAD_DIR", up2)
    assert _post("b.png", PNG).status_code == 507
    assert [f.name for f in up2.iterdir()] == ["old.bin"]


def test_size_limit_is_inclusive_and_oversize_leaves_no_file(up, monkeypatch):
    monkeypatch.setattr(A, "UPLOAD_MAX", len(PNG))
    assert _post("ok.png", PNG).status_code == 200
    n = len(list(up.iterdir()))
    assert _post("big.png", PNG + b"\0").status_code == 413
    assert len(list(up.iterdir())) == n


def test_empty_text_file_is_rejected(up):
    assert _post("empty.txt", b"").status_code == 400
    assert list(up.iterdir()) == []


def test_pdf_must_start_with_pdf_header(up):
    assert _post("fake.pdf", b"hello, not a pdf").status_code == 400
    assert _post("real.pdf", b"%PDF-1.4\n%fake\n").status_code == 200
    assert [f.suffix for f in up.iterdir()] == [".pdf"]


def test_text_file_with_nul_bytes_is_rejected(up):
    assert _post("bin.txt", b"MZ\x00\x00binary").status_code == 400
    assert _post("note.md", "# 假筆記\n".encode()).status_code == 200


def test_magic_bytes_are_checked_on_the_first_chunk_only(up, monkeypatch):
    monkeypatch.setattr(A, "UPLOAD_CHUNK", 16)
    assert _post("big.png", PNG + b"junk" * 10).status_code == 200            # 頭對、後面是什麼都行
    assert _post("sneaky.png", b"junk" * 4 + PNG).status_code == 400          # 圖片檔頭藏在後面的塊不算


def _roots_for(monkeypatch, upload_dir, **cfg):
    monkeypatch.setattr(C, "UPLOAD_DIR", upload_dir)
    monkeypatch.setitem(CONFIG, "allow_home_reads", cfg.get("allow_home_reads", False))
    monkeypatch.setitem(CONFIG, "extra_file_roots", cfg.get("extra_file_roots", []))
    return C._build_allowed_roots()


def test_allowed_roots_do_not_leak_to_sibling_folders_or_home_by_default(monkeypatch, tmp_path):
    roots = _roots_for(monkeypatch, tmp_path / "uploads")
    inside = str((tmp_path / "uploads" / "a.png").resolve()).casefold()
    sibling = str((tmp_path / "uploads-evil" / "a.png").resolve()).casefold()
    assert any(inside.startswith(r) for r in roots)
    assert not any(sibling.startswith(r) for r in roots)
    home = str(C.HOME).casefold().rstrip("\\") + "\\"
    assert home not in roots
    assert home in _roots_for(monkeypatch, tmp_path / "uploads", allow_home_reads=True)


def test_file_endpoint_downloads_unknown_types_and_refuses_folders(monkeypatch, tmp_path):
    monkeypatch.setitem(CONFIG, "auth_token", "")
    monkeypatch.setattr(A, "ALLOWED_FILE_ROOTS", (str(tmp_path.resolve()).casefold() + "\\",))
    (tmp_path / "run.bat").write_text("echo fake")
    (tmp_path / "sub").mkdir()
    c = TestClient(A.app)
    r = c.get("/api/file", params={"path": str(tmp_path / "run.bat")})
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    assert c.get("/api/file", params={"path": str(tmp_path / "sub")}).status_code == 404
