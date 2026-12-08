"""認證閘的邊角：免登入的圖示路徑要整串比對、未登入的 POST / 是 401 不是轉址。
TestClient 預設 client="testclient"（不算本機），等同手機連進來。"""
import pytest
from fastapi.testclient import TestClient

from claude_chat import api as A
from claude_chat.config import CONFIG


@pytest.fixture
def phone(monkeypatch):
    monkeypatch.setitem(CONFIG, "auth_token", "fake-token-for-tests")
    monkeypatch.setitem(CONFIG, "extra_hosts", [])
    return TestClient(A.app, follow_redirects=False)


@pytest.mark.parametrize("path", ["/static/icon-192.js", "/static/icon-x.png.map", "/static/icon-"])
def test_only_exact_icon_pngs_skip_login(phone, path):
    assert phone.get(path).status_code == 401


def test_unauthenticated_post_to_root_is_401_not_a_redirect(phone):
    assert phone.post("/").status_code == 401
