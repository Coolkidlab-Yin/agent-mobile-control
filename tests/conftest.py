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


@pytest.fixture(autouse=True)
def _tmp_store(tmp_path_factory):
    # 放在獨立目錄，不放 tmp_path：有些測試會列舉自己的 tmp_path，不該看到資料庫檔
    from claude_chat import store
    store.init(tmp_path_factory.mktemp("store") / "state.sqlite")
