"""讓 tests 不用安裝成套件就能 import claude_chat（pytest 預設只把 tests/ 放進 sys.path）。
每個測試都拿自己的臨時 SQLite：run／事件／待答卡的落地絕不能寫進正式的 state.sqlite。"""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from claude_chat.config import CONFIG  # noqa: E402  要等上面把 ROOT 放進 sys.path

# 自己的 config.json 設了通行碼之後，沒帶通行碼的測試會全被 401 擋掉；白名單也不該吃正式設定。要測認證的自己 monkeypatch
CONFIG["auth_token"] = ""
CONFIG["extra_hosts"] = []


@pytest.fixture(autouse=True)
def _tmp_desktop_gens(tmp_path_factory, monkeypatch):
    # 讀登錄檔會順手記「紀錄檔 → 桌面對話」對照：測試不能寫進正式的 desktop-gens.json
    from claude_chat import desktop
    monkeypatch.setattr(desktop, "GENS_FILE", tmp_path_factory.mktemp("gens") / "desktop-gens.json")
    monkeypatch.setattr(desktop, "_gens", {"data": None})


SEED_CWD = "C:\\claude-chat-test-seed"
SEED_SID_A = "5eed0000-0000-0000-0000-00000000000a"   # 檔名直接對上登錄檔，且有活著的行程
SEED_SID_B = "5eed0000-0000-0000-0000-00000000000b"   # 登錄檔沒記它：靠 (cwd, 最後時間 ±180 秒) 配對到一筆分支登錄
SEED_SID_C = "5eed0000-0000-0000-0000-00000000000c"   # 一般 CLI 對話，沒對上任何登錄
_SEED_REG_FILES = {}   # 登錄檔逐檔快取：整場共用，跟真的伺服器一樣，檔案沒變的下一輪就走快取命中


@pytest.fixture(scope="session")
def _seed_home(tmp_path_factory):
    """一份假的 ~/.claude 與桌面 app 登錄，形狀照真的，整場共用、只讀（rooms／perm 只讀這幾個位置）。
    順便打到 /api/health、/api/rooms、/api/pending 的測試照樣會走過：讀 APPDATA 找登錄目錄、登錄檔快取命中、
    直接配對與時間容差配對、分支對話的建立時間、活著的行程、超過 TAIL_BYTES 的大檔從尾端讀。"""
    import json
    import os

    from helpers import assistant, dump, iso, user
    root = tmp_path_factory.mktemp("seed-home")
    reg_dir = root / "appdata" / "Claude" / "claude-code-sessions" / "acct" / "org"
    reg_dir.mkdir(parents=True)
    t_a, t_b = 1_790_000_000, 1_790_003_600
    regs = {
        "local_seed-a": {"cliSessionId": SEED_SID_A, "title": "種子 A",
                         "createdAt": (t_a - 600) * 1000, "lastActivityAt": t_a * 1000},
        "local_seed-b": {"cliSessionId": "5eed0000-0000-0000-0000-0000000000ff", "title": "種子 B（分支）",
                         "createdAt": (t_b - 300) * 1000, "lastActivityAt": (t_b + 60) * 1000,
                         "forkedFromSessionId": "local_seed-a"},
    }
    for local_id, d in regs.items():
        (reg_dir / (local_id + ".json")).write_text(json.dumps(dict(d, sessionId=local_id, cwd=SEED_CWD)), "utf-8")
    proj = root / "projects" / "C--claude-chat-test-seed"
    proj.mkdir(parents=True)
    with open(proj / (SEED_SID_A + ".jsonl"), "w", encoding="utf-8", newline="\n") as f:
        f.write(dump(user("種子 A 的第一句", ts=iso(t_a - 600), cwd=SEED_CWD, entrypoint="claude-desktop")))
        f.write(dump(assistant("種子 A 的回覆，多放幾個字讓檔案超過兩百位元組的門檻", ts=iso(t_a))))
    with open(proj / (SEED_SID_B + ".jsonl"), "w", encoding="utf-8", newline="\n") as f:
        f.write(dump(user("種子 B 的第一句", ts=iso(t_b - 7200), cwd=SEED_CWD, entrypoint="claude-desktop")))
        for i in range(320):   # 每行約 1KB、共 >320KB：超過 HEAD_BYTES 與 TAIL_BYTES，頭尾都會切到半行
            f.write(dump(assistant("種子 B 第 %d 段 " % i + "字" * 330, ts=iso(t_b - 320 + i))))
    # 檔頭沒有 cwd：靠資料夾名反查登錄檔的 cwd
    with open(proj / (SEED_SID_C + ".jsonl"), "w", encoding="utf-8", newline="\n") as f:
        f.write(dump(user("種子 C 的第一句", ts=iso(t_a - 90_000), entrypoint="cli")))
        f.write(dump(assistant("種子 C 的回覆，多放幾個字讓檔案超過兩百位元組的門檻", ts=iso(t_a - 86_400))))
    (root / "live").mkdir()
    (root / "live" / "1.json").write_text(json.dumps({"sessionId": SEED_SID_A, "pid": os.getpid()}), "utf-8")
    (root / "codex").mkdir()   # 跟這台機器一樣：有 codex 目錄（空的）、沒有 API_CHATS 目錄
    return root


@pytest.fixture(autouse=True)
def _no_real_home_scan(request, tmp_path_factory, monkeypatch):
    # 只是順便打到 /api/health、/api/rooms、/api/pending 的測試，不該去掃這台電腦的桌面 app 登錄檔與真的 ~/.claude/projects：
    # 冷快取一次要 10 秒上下，還會讀到使用者自己的對話。改指到 _seed_home 那份假的（掃描、配對邏輯照樣真的跑）；
    # 會寫入的幾個檔（手機開的對話名單、封存標記、改名、快照）每個測試各自一份暫存。
    # test_desktop／test_rooms 自己再 monkeypatch 蓋掉這裡。test_ui.py 整個模組共用一台真伺服器、自己換掉這些路徑，這裡不碰它。
    if request.path.name == "test_ui.py":
        return
    seed = request.getfixturevalue("_seed_home")
    from claude_chat import desktop, perm, rooms
    monkeypatch.setenv("APPDATA", str(seed / "appdata"))
    monkeypatch.setattr(desktop, "HOME", seed)   # 另一個候選（macOS 的 Library）也落在假的家目錄裡
    monkeypatch.setattr(desktop, "_desktop_reg_cache", {"at": 0.0, "data": {}})
    monkeypatch.setattr(desktop, "_desktop_reg_files", _SEED_REG_FILES)
    home = tmp_path_factory.mktemp("home")
    for name in ("APP_SESSIONS", "WEB_ARCHIVE", "TITLES_FILE", "SNAP_FILE"):
        monkeypatch.setattr(rooms, name, home / name.lower())
    for name, sub in (("PROJECTS_DIR", "projects"), ("LIVE_DIR", "live"), ("CODEX_SESSIONS", "codex"), ("API_CHATS", "api")):
        monkeypatch.setattr(rooms, name, seed / sub)
    monkeypatch.setattr(perm, "PROJECTS_DIR", seed / "projects")


@pytest.fixture(autouse=True)
def _tmp_store(tmp_path_factory):
    # 放在獨立目錄，不放 tmp_path：有些測試會列舉自己的 tmp_path，不該看到資料庫檔
    from claude_chat import store
    store.init(tmp_path_factory.mktemp("store") / "state.sqlite")


@pytest.fixture(autouse=True)
def _runs_do_not_leak(request):
    # 用假的執行器起的工作不會自己收工，留在登記表裡會佔掉「同時最多幾個工作」的名額：
    # 測試檔變多之後，別的檔留下的幾個加上自己起的幾個就滿了，/api/send 被擋（跑的順序一換就紅）。每個測試收掉自己起的。
    if request.path.name == "test_ui.py":   # 整個模組共用一台真伺服器，它的工作自己管
        yield
        return
    from claude_chat.runs import BY_SESSION, RUNS
    before = set(RUNS)
    yield
    for rid in set(RUNS) - before:
        run = RUNS.pop(rid)
        if BY_SESSION.get(run.sid) == rid:
            BY_SESSION.pop(run.sid, None)
