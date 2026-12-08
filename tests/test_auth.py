"""認證閘：cookie 登入、Host／Origin 白名單、安全標頭、路徑先擋 UNC。
TestClient 預設 client="testclient"（不算本機）、Host 與伺服器位址都是 "testserver"（等同手機連伺服器綁的 IP）。"""
import asyncio
import hashlib
import time

import pytest
from fastapi.testclient import TestClient

from claude_chat import api as A
from claude_chat.config import CONFIG

TOKEN = "s3cret"
GOOD_COOKIE = hashlib.sha256(TOKEN.encode()).hexdigest()


@pytest.fixture
def phone(monkeypatch):
    monkeypatch.setitem(CONFIG, "auth_token", TOKEN)
    monkeypatch.setitem(CONFIG, "extra_hosts", [])
    return TestClient(A.app, follow_redirects=False)


def test_no_token_means_everything_works_as_before(monkeypatch):
    monkeypatch.setitem(CONFIG, "auth_token", "")
    c = TestClient(A.app, follow_redirects=False)
    assert c.get("/api/health").status_code == 200
    assert c.get("/").status_code == 200
    assert c.get("/login").status_code == 303   # 沒設通行碼就不用登入頁


def test_unauthenticated_phone_gets_401_for_api_and_redirect_for_page(phone):
    r = phone.get("/api/health")
    assert r.status_code == 401 and r.json() == {"detail": "沒有權限"}
    r = phone.get("/")
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert phone.get("/static/app.js").status_code == 401
    # 登入頁與主畫面圖示不用登入
    r = phone.get("/login")
    assert r.status_code == 200 and 'type="password"' in r.text and 'action="/login"' in r.text
    assert phone.get("/apple-touch-icon.png").status_code == 200
    assert phone.get("/static/manifest.webmanifest").status_code == 200


def test_login_right_sets_long_lived_httponly_cookie(phone):
    t0 = time.perf_counter()
    r = phone.post("/login", data={"token": TOKEN})
    assert time.perf_counter() - t0 < 0.9   # 對的不延遲
    assert r.status_code == 303 and r.headers["location"] == "/"
    sc = r.headers["set-cookie"]
    assert sc.startswith("cc_auth=" + GOOD_COOKIE + ";")
    low = sc.lower()
    assert "httponly" in low and "samesite=lax" in low and "max-age=31536000" in low and "path=/" in low
    # 之後同一支手機（cookie 已存）就能用
    assert phone.get("/api/health").status_code == 200
    assert phone.get("/").status_code == 200


def test_login_wrong_returns_401_page_and_delays(phone, monkeypatch):
    slept = []
    scale = 0.2

    class FastClock:   # 快轉的時鐘：api 模組的 asyncio.sleep 真的等，只是等 1/5；等完才記帳。其餘照用真的 asyncio
        def __getattr__(self, name):
            return getattr(asyncio, name)

        async def sleep(self, seconds, *a, **k):
            await asyncio.sleep(seconds * scale)
            slept.append(seconds)
    monkeypatch.setattr(A, "asyncio", FastClock())
    t0 = time.perf_counter()
    r = phone.post("/login", data={"token": "nope"})
    took = time.perf_counter() - t0
    assert r.status_code == 401 and "通行碼不對" in r.text and "set-cookie" not in r.headers
    # 失敗固定延遲，最便宜的防暴力嘗試：回應出來時延遲必須已經等完（丟到背景不等的話帳本還是空的），且換算回真實時間 ≥ 0.9 秒
    assert sum(slept) >= 0.9 and took >= 0.9 * scale


def test_cookie_and_header_auth(phone):
    assert phone.get("/api/health", headers={"cookie": "cc_auth=" + GOOD_COOKIE}).status_code == 200
    assert phone.get("/api/health", headers={"cookie": "cc_auth=" + TOKEN}).status_code == 401   # 明文 token 不是 cookie 值
    assert phone.get("/api/health", headers={"cookie": "cc_auth=" + "0" * 64}).status_code == 401
    assert phone.get("/api/health", headers={"x-auth-token": TOKEN}).status_code == 200
    assert phone.get("/api/health", headers={"x-auth-token": "bad"}).status_code == 401
    assert phone.get("/api/health", params={"token": TOKEN}).status_code == 401


def test_local_clients_skip_auth(monkeypatch):
    monkeypatch.setitem(CONFIG, "auth_token", TOKEN)
    for ip in ("127.0.0.1", "::1"):
        c = TestClient(A.app, client=(ip, 50000), base_url="http://127.0.0.1:8899")
        assert c.get("/api/health").status_code == 200


@pytest.mark.parametrize("host", ["evil.example", "evil.example:8899", "127.0.0.1.evil.example"])
def test_bad_host_is_400_even_from_local(monkeypatch, host):
    """DNS rebinding：惡意網域解析到 127.0.0.1，連線是本機來的、Host 卻是那個網域。"""
    monkeypatch.setitem(CONFIG, "auth_token", "")
    c = TestClient(A.app, client=("127.0.0.1", 50000))
    assert c.get("/api/health", headers={"host": host}).status_code == 400


@pytest.mark.parametrize("host", ["127.0.0.1:8899", "localhost", "LOCALHOST:8899", "[::1]:8899", "testserver"])
def test_allowed_hosts_with_or_without_port(monkeypatch, host):
    monkeypatch.setitem(CONFIG, "auth_token", "")
    c = TestClient(A.app)
    assert c.get("/api/health", headers={"host": host}).status_code == 200


def test_extra_hosts_from_config(monkeypatch):
    monkeypatch.setitem(CONFIG, "auth_token", "")
    c = TestClient(A.app)
    assert c.get("/api/health", headers={"host": "desk.tail1234.ts.net"}).status_code == 400
    monkeypatch.setitem(CONFIG, "extra_hosts", ["Desk.tail1234.ts.net"])
    assert c.get("/api/health", headers={"host": "desk.tail1234.ts.net:8899"}).status_code == 200


def test_origin_check(monkeypatch):
    monkeypatch.setitem(CONFIG, "auth_token", "")
    c = TestClient(A.app, client=("127.0.0.1", 50000))
    # 靶只用純讀端點：檢查若被弄壞，請求穿過去也不能有副作用（突變測試時穿過去的請求會真的執行）
    assert c.post("/api/health", headers={"origin": "https://evil.example"}).status_code == 403   # 穿過去會是 405
    assert c.get("/api/health", headers={"origin": "https://evil.example"}).status_code == 403
    assert c.get("/api/health", headers={"origin": "null"}).status_code == 403   # sandbox iframe 的 Origin
    assert c.get("/api/health", headers={"origin": "http://testserver"}).status_code == 200   # 同源：Origin 的 netloc＝Host
    assert c.get("/api/health").status_code == 200   # hook／curl 不帶 Origin


def test_security_headers_on_every_response(phone):
    for r in (phone.get("/api/health"), phone.get("/login"), phone.get("/api/health", headers={"host": "x.example"})):
        assert r.headers["x-content-type-options"] == "nosniff" and r.headers["x-frame-options"] == "SAMEORIGIN"


@pytest.mark.parametrize("path", [r"\\evil\share\x.png", "//evil/share/x.png", r"\\?\C:\x.png", "relative.txt", "/etc/passwd"])
def test_file_rejects_non_drive_paths_before_touching_disk(monkeypatch, path):
    monkeypatch.setitem(CONFIG, "auth_token", "")

    def boom(*a, **k):
        pytest.fail("路徑還沒過檢查就碰了檔案系統")
    monkeypatch.setattr(A.Path, "resolve", boom)
    assert TestClient(A.app).get("/api/file", params={"path": path}).status_code == 400


def test_patch_rejects_unc_root_before_resolve(monkeypatch):
    monkeypatch.setitem(CONFIG, "auth_token", "")
    monkeypatch.setattr(A, "find_room_file", lambda slug, sid: "x.jsonl")
    monkeypatch.setattr(A, "_cwd_of", lambda f: "")
    monkeypatch.setattr(A.C, "allowed_patch_targets", lambda *a: pytest.fail("UNC root 不該走到 resolve"))
    r = TestClient(A.app).get("/api/changes/s/i/patch", params={"root": r"\\evil\share", "rel": "a.py"})
    assert r.status_code == 400


def test_send_rejects_unc_project_before_is_dir(monkeypatch):
    monkeypatch.setitem(CONFIG, "auth_token", "")
    monkeypatch.setattr(A.Path, "is_dir", lambda self: pytest.fail("UNC 不該給 is_dir 碰"))
    for fn in ("run_claude", "run_codex", "run_api"):   # 保險：檢查壞掉時也絕不真的叫起 agent
        monkeypatch.setattr(A, fn, lambda *a, **k: pytest.fail("不該啟動引擎"))
    r = TestClient(A.app).post("/api/send", json={"text": "hi", "mode": "plan", "project": r"\\evil\share"})
    assert r.status_code == 400


def test_file_permission_error_is_403(monkeypatch, tmp_path):
    monkeypatch.setitem(CONFIG, "auth_token", "")
    monkeypatch.setattr(A, "ALLOWED_FILE_ROOTS", (str(tmp_path.resolve()).casefold() + "\\",))
    f = tmp_path / "locked.txt"
    f.write_text("x")
    real_open = open

    def deny(p, *a, **k):
        if str(p) == str(f.resolve()):
            raise PermissionError(13, "denied")
        return real_open(p, *a, **k)
    monkeypatch.setattr("builtins.open", deny)
    assert TestClient(A.app).get("/api/file", params={"path": str(f)}).status_code == 403


def test_client_disconnect_mid_request_is_499_not_traceback():
    """BaseHTTPMiddleware：客戶端中途斷線時 call_next 丟 RuntimeError('No response returned.')。"""
    class Req:
        headers = {"host": "127.0.0.1:8899"}
        scope = {"server": ("127.0.0.1", 8899)}
        client = type("C", (), {"host": "127.0.0.1"})()
        method = "GET"
        url = type("U", (), {"path": "/api/home"})()
        cookies = {}

        async def is_disconnected(self):
            return True

    async def call_next(_):
        raise RuntimeError("No response returned.")
    r = asyncio.run(A._gate(Req(), call_next))
    assert r.status_code == 499


def test_origin_must_match_host_including_port(monkeypatch):
    """只比主機名時，本機別的 port 的網頁（例如 vite 5173）能跨 port 送無 body 的 POST。靶只用 /api/health（純讀）。"""
    monkeypatch.setitem(CONFIG, "auth_token", "")
    c = TestClient(A.app, client=("127.0.0.1", 50000))
    h = {"host": "127.0.0.1:8899"}
    for origin in ("http://127.0.0.1:5173", "http://localhost:3000", "http://127.0.0.1", "null"):
        assert c.post("/api/health", headers=dict(h, origin=origin)).status_code == 403, origin
    assert c.get("/api/health", headers=dict(h, origin="http://127.0.0.1:8899")).status_code == 200
    assert c.post("/api/health", headers=dict(h, origin="http://127.0.0.1:8899")).status_code == 405   # 同源放行（到路由才 405）
    assert c.get("/api/health", headers={"host": "LOCALHOST:8899", "origin": "http://localhost:8899"}).status_code == 200


@pytest.mark.parametrize("headers", [{"host": "[::1"}, {"host": "127.0.0.1:8899", "origin": "http://["}])
def test_malformed_host_or_origin_is_400_not_500(monkeypatch, headers):
    monkeypatch.setitem(CONFIG, "auth_token", "")
    c = TestClient(A.app, client=("127.0.0.1", 50000), raise_server_exceptions=False)
    assert c.get("/api/health", headers=headers).status_code == 400


def test_other_runtime_errors_are_not_swallowed_as_disconnects():
    """只有「No response returned.」＋客戶端真的走了才回 499；其他 RuntimeError 要照常丟出，不然真 bug 會隱形。"""
    class Req:
        headers = {"host": "127.0.0.1:8899"}
        scope = {"server": ("127.0.0.1", 8899)}
        client = type("C", (), {"host": "127.0.0.1"})()
        method = "GET"
        url = type("U", (), {"path": "/api/home"})()
        cookies = {}

        async def is_disconnected(self):
            return True

    async def call_next(_):
        raise RuntimeError("dictionary changed size during iteration")
    with pytest.raises(RuntimeError, match="dictionary changed"):
        asyncio.run(A._gate(Req(), call_next))


def test_forwarded_for_from_a_remote_client_does_not_make_it_local(monkeypatch):
    """server._config 寫死只信 127.0.0.1 轉進來的 X-Forwarded-For；環境變數設成 * 也一樣。"""
    import server as S
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "*")
    monkeypatch.setitem(CONFIG, "auth_token", TOKEN)
    monkeypatch.setitem(CONFIG, "extra_hosts", [])
    cfg = S._config("127.0.0.1", "off")
    cfg.load()
    c = TestClient(cfg.loaded_app, client=("100.64.0.5", 40000))
    assert c.get("/api/health", headers={"x-forwarded-for": "127.0.0.1"}).status_code == 401
    assert c.get("/api/health", headers={"x-forwarded-for": "127.0.0.1", "x-auth-token": TOKEN}).status_code == 200


def test_short_auth_token_only_warns(monkeypatch, caplog):
    import logging

    import server as S
    caplog.set_level(logging.WARNING, logger="claude-chat")
    monkeypatch.setitem(CONFIG, "auth_token", "short")
    S._warn_weak_token()
    assert "太短" in caplog.text
    caplog.clear()
    monkeypatch.setitem(CONFIG, "auth_token", "x" * 16)
    S._warn_weak_token()
    monkeypatch.setitem(CONFIG, "auth_token", "")
    S._warn_weak_token()
    assert not caplog.records
