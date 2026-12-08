"""桌面 app 登錄檔：子對話的父對話、改名來源、/clear 前後紀錄檔的對照。
深層連結：claude:// 登錄指著被自動更新刪掉的舊版 exe 時，要改走安裝根目錄的啟動器。"""
import sys

import pytest

from claude_chat import desktop as D

URL ="claude://resume?session=eeeeeeee-0000-0000-0000-000000000009"


@pytest.fixture
def calls(monkeypatch):
    # 絕不能真的叫起桌面 app：startfile 與 Popen 都換成只記錄
    box = {"startfile": [], "popen": []}
    monkeypatch.setattr(D.os, "startfile", lambda u: box["startfile"].append(u), raising=False)
    monkeypatch.setattr(D.subprocess, "Popen", lambda args: box["popen"].append(args))
    return box


@pytest.mark.skipif(sys.platform != "win32", reason="解析的是 Windows 路徑")
@pytest.mark.parametrize("value, want", [
    (r'"C:\Apps\Claude\app-1.2.3\claude.exe" "%1"', r"C:\Apps\Claude\app-1.2.3\claude.exe"),   # 安裝程式寫的標準格式
    (r"C:\Apps\Claude\claude.exe %1", r"C:\Apps\Claude\claude.exe"),                            # 沒引號、路徑沒空白
    (r"C:\Program Files\Claude\claude.exe %1", None),   # 沒引號又有空白：只切得到 C:\Program，不能拿它當依據
    ('"" "%1"', None),                                   # 空引號：會變成相對路徑
    ("claude.exe %1", None),                             # 相對路徑
    ("", None),
])
def test_registered_exe_parsing_only_trusts_an_absolute_exe_path(monkeypatch, value, want):
    """登錄值讀不準就回 None（→ 照舊交給系統開）：猜錯路徑會把「能開」變成「報找不到」，甚至去跑別的 claude.exe。"""
    class Key:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    fake = type("W", (), {"HKEY_CURRENT_USER": 1, "OpenKey": staticmethod(lambda *a: Key()),
                          "QueryValue": staticmethod(lambda k, n: value)})
    monkeypatch.setitem(sys.modules, "winreg", fake)   # 不讀真的登錄
    got = D._win_registered_exe()
    assert (str(got) if got else None) == want


def test_registered_exe_missing_key_is_none(monkeypatch):
    def boom(*a):
        raise OSError("沒有這個登錄")
    monkeypatch.setitem(sys.modules, "winreg", type("W", (), {"HKEY_CURRENT_USER": 1, "OpenKey": staticmethod(boom)}))
    assert D._win_registered_exe() is None


def test_registered_exe_present_uses_protocol(tmp_path, monkeypatch, calls):
    exe = tmp_path / "app-2.0" / "claude.exe"
    exe.parent.mkdir()
    exe.write_bytes(b"")
    monkeypatch.setattr(D, "_win_registered_exe", lambda: exe)
    D._win_open_url(URL)
    assert calls == {"startfile": [URL], "popen": []}


def test_no_registration_still_uses_protocol(monkeypatch, calls):
    monkeypatch.setattr(D, "_win_registered_exe", lambda: None)   # 讀不到登錄：照舊交給系統處理
    D._win_open_url(URL)
    assert calls == {"startfile": [URL], "popen": []}


def test_stale_registration_falls_back_to_stub(tmp_path, monkeypatch, calls):
    (tmp_path / "claude.exe").write_bytes(b"")          # 安裝根目錄的啟動器
    stale = tmp_path / "app-1.0" / "claude.exe"          # 舊版資料夾已被刪
    monkeypatch.setattr(D, "_win_registered_exe", lambda: stale)
    D._win_open_url(URL)
    assert calls["startfile"] == []
    assert calls["popen"] == [[str(tmp_path / "claude.exe"), URL]]


def test_stale_and_no_stub_raises(tmp_path, monkeypatch, calls):
    monkeypatch.setattr(D, "_win_registered_exe", lambda: tmp_path / "app-1.0" / "claude.exe")
    with pytest.raises(FileNotFoundError):
        D._win_open_url(URL)
    assert calls == {"startfile": [], "popen": []}


def test_desktop_open_on_windows_goes_through_the_stale_registration_check(monkeypatch, calls):
    """「在桌面 App 打開」在 Windows 一定要走 _win_open_url：直接 startfile 的話，登錄指著舊版時就報找不到應用程式。"""
    sid = "eeeeeeee-0000-0000-0000-000000000009"
    opened = []
    monkeypatch.setattr(D.sys, "platform", "win32")
    monkeypatch.setattr(D, "desktop_app_available", lambda: True)
    monkeypatch.setattr(D, "_win_open_url", opened.append)
    monkeypatch.setattr(D, "desktop_registry", lambda: {})
    assert D.desktop_open(sid) == "imported"       # 桌面還沒登記：匯進去
    monkeypatch.setattr(D, "desktop_registry", lambda: {sid: {"local_id": "local_abc"}})
    assert D.desktop_open(sid) == "opened"         # 已登記：只切過去
    assert opened == [URL, "claude://code/continue?session=local_abc"]
    assert calls == {"startfile": [], "popen": []}
    with pytest.raises(ValueError):
        D.desktop_open("../not-a-session-id")      # 格式不對的 id 不會被拼進網址
    assert len(opened) == 2


def test_registry_reads_fork_and_side_session_parents(tmp_path, monkeypatch):
    import json
    d = tmp_path / "acct" / "org"
    d.mkdir(parents=True)
    files = {
        "local_p": {"cliSessionId": "cli-p", "title": "父對話", "permissionMode": "acceptEdits", "bypassChosenInApp": True},
        "local_f": {"cliSessionId": "cli-f", "title": "父對話 (fork)", "forkedFromSessionId": "local_p",
                    "createdAt": 1794000000000},
        "local_u": {"cliSessionId": "cli-u", "spawnedFrom": {"sessionId": "local_p", "userFork": True}},
        "local_s": {"cliSessionId": "cli-s", "spawnedFrom": {"sessionId": "local_p", "sideSession": True},
                    "permissionMode": 123},
        "local_q": {"cliSessionId": "cli-q", "permissionMode": "plan", "modeBeforePlan": "bypassPermissions"},
        "local_r": {"cliSessionId": "cli-r", "permissionMode": "plan", "modeBeforePlan": "acceptEdits",
                    "bypassChosenInApp": True},
    }
    for name, body in files.items():
        (d / (name + ".json")).write_text(json.dumps(dict(body, sessionId=name)), "utf-8")
    monkeypatch.setattr(D, "_desktop_reg_dirs", lambda: [tmp_path])
    monkeypatch.setattr(D, "_desktop_reg_cache", {"at": 0, "data": {}})
    monkeypatch.setattr(D, "_desktop_reg_files", {})
    reg = D.desktop_registry()
    assert (reg["cli-p"]["parent"], reg["cli-p"]["kind"]) == ("", "")
    assert (reg["cli-f"]["parent"], reg["cli-f"]["kind"]) == ("local_p", "fork")
    assert (reg["cli-u"]["parent"], reg["cli-u"]["kind"]) == ("local_p", "fork")
    assert (reg["cli-s"]["parent"], reg["cli-s"]["kind"]) == ("local_p", "side")
    # 分出那一刻（手機分辨同名對話用）：分支紀錄檔會複製父對話的舊訊息，所以開始時間要看登錄檔的 createdAt
    assert (reg["cli-f"]["created"], reg["cli-p"]["created"]) == (1794000000.0, 0)
    # 那個對話在電腦上的權限模式（手機直送要照它宣告類別，不然會被扣住）；沒寫就是空字串
    assert (reg["cli-p"]["pm"], reg["cli-f"]["pm"]) == ("acceptEdits", "")
    assert (reg["cli-p"]["bypass_ok"], reg["cli-f"]["bypass_ok"]) == (True, False)
    assert reg["cli-s"]["pm"] == ""   # 不是字串就當沒寫
    # plan 之前是什麼模式：有 modeBeforePlan 就以它為準（就算這個對話以前選過略過權限）
    assert (reg["cli-q"]["bypass_ok"], reg["cli-r"]["bypass_ok"]) == (True, False)


def test_registry_keeps_the_live_copy_when_two_accounts_have_the_same_session(tmp_path, monkeypatch):
    """換過帳號：同一個對話在兩個帳號資料夾各有一份登錄檔，舊帳號那份凍結不動。要拿最近有動靜的那份
    （讀檔順序是舊的在後，以前後讀的蓋掉先讀的，等於永遠拿到凍結那份）。快取命中時也一樣。"""
    import json
    for acct, last, pm in [("a-new", 2000, "acceptEdits"), ("z-old", 1000, "bypassPermissions")]:
        d = tmp_path / acct / "org"
        d.mkdir(parents=True)
        (d / "local_x.json").write_text(json.dumps({"sessionId": "local_x", "cliSessionId": "cli-x", "title": acct,
                                                     "lastActivityAt": last, "permissionMode": pm}), "utf-8")
    monkeypatch.setattr(D, "_desktop_reg_dirs", lambda: [tmp_path])
    monkeypatch.setattr(D, "_desktop_reg_cache", {"at": 0, "data": {}})
    monkeypatch.setattr(D, "_desktop_reg_files", {})
    for _ in range(2):   # 第二次走「檔案沒變、用快取」那條
        reg = D.desktop_registry()
        assert (reg["cli-x"]["title"], reg["cli-x"]["pm"]) == ("a-new", "acceptEdits")
        D._desktop_reg_cache["at"] = 0


def test_registry_remembers_which_desktop_session_each_transcript_belonged_to(tmp_path, monkeypatch):
    import json
    d = tmp_path / "acct" / "org"
    d.mkdir(parents=True)
    f = d / "local_p.json"
    monkeypatch.setattr(D, "_desktop_reg_dirs", lambda: [tmp_path])
    for cli in ("cli-1", "cli-2"):   # 同一個桌面對話 /clear 一次：紀錄檔從 cli-1 換到 cli-2
        f.write_text(json.dumps({"sessionId": "local_p", "cliSessionId": cli, "titleSource": "user"}), "utf-8")
        monkeypatch.setattr(D, "_desktop_reg_cache", {"at": 0, "data": {}})
        monkeypatch.setattr(D, "_desktop_reg_files", {})
        assert D.desktop_registry()[cli]["renamed"] is True
    assert json.loads(D.GENS_FILE.read_text("utf-8")) == {"cli-1": "local_p", "cli-2": "local_p"}
