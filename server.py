# -*- coding: utf-8 -*-
"""claude-chat — 用聊天室介面操作 Claude Code sessions（手機經 Tailscale 使用）。

聊天室 = ~/.claude/projects/<slug>/<session-id>.jsonl
送訊息 = 對該 session 跑 `claude -p --resume <sid>`，stream-json 事件經 SSE 推給前端。
只綁 127.0.0.1 與 Tailscale IP，家用區網與外網碰不到。

這個檔只是進入點（排程工作 claude-chat-server 跑的就是它，位置不能動）。程式本體在 claude_chat/：
  config    路徑、設定檔、常數、引擎表      jsonl     對話紀錄解析（純函式）
  rooms     聊天室清單、桌面登錄對齊          history   歷史訊息、尾讀
  runs      進行中工作的登記表               runner    跑 claude -p / codex / API 引擎
  peer      直送桌面行程的 pipe 通道          perm      授權卡（先問我模式、桌面確認框）
  bgtasks   背景任務偵測                     usage     方案額度與 token 統計
  search    全文搜尋                         desktop   桌面 app 登錄檔、claude:// 連結
  bridge    hook / MCP 設定檔落地            procs     Windows 行程查詢
  api       FastAPI 路由層（/api/*、靜態頁、前端 JS 組裝）
改完程式先跑 check.cmd，再用 restart-server.cmd 重啟。
"""
import asyncio
import logging
import socket
import sys
import threading
import time
import traceback
from logging.handlers import RotatingFileHandler

import uvicorn

from claude_chat.api import app
from claude_chat.config import CLAUDE_ARGV, CONFIG, LOG_FILE, PORT, bind_hosts, can_bind, log

LISTENER_CHECK_S = 30
STALL_S = 3   # 事件迴圈超過這麼多秒沒心跳＝被餓住了
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUPS = 3


def _config(host, lifespan):
    # X-Forwarded-For 只信本機轉進來的（tailscale serve）：寫死，不靠 uvicorn 的隱含預設——
    # 環境變數 FORWARDED_ALLOW_IPS 被設成 * 時，遠端帶 X-Forwarded-For: 127.0.0.1 就能冒充本機、跳過通行碼
    return uvicorn.Config(app, host=host, port=PORT, log_config=None, access_log=False, lifespan=lifespan,
                          proxy_headers=True, forwarded_allow_ips="127.0.0.1")


async def _refused(host):
    """自己連一下：被拒＝這個位址已經沒人在聽。慢、逾時、網路怪都不算（伺服器忙時系統照樣先接下連線）。"""
    try:
        _, w = await asyncio.wait_for(asyncio.open_connection(host, PORT), 5)
    except ConnectionRefusedError:
        return True
    except (OSError, asyncio.TimeoutError):
        return False
    w.close()
    return False


def _can_bind(host):
    return can_bind(host, PORT)   # 讀這個模組的 PORT（測試會換成空的埠）


async def _serve(host, lifespan="auto"):
    """跑 uvicorn；監聽被關掉就在同一個位址補開一個（啟動程序不重跑）。
    Windows 的 Proactor 在接連線時遇到任何 OSError（例如客戶端排隊時先斷線的 WinError 64）就把監聽 socket 關掉、
    不再重開（asyncio/proactor_events.py）：那個位址從此連不上，行程卻還活著，看門狗看不出來。"""
    task = asyncio.ensure_future(uvicorn.Server(_config(host, lifespan)).serve())
    while not task.done():
        await asyncio.wait({task}, timeout=LISTENER_CHECK_S)
        if not task.done() and await _refused(host):
            if not _can_bind(host):   # 位址不在了（Tailscale 斷線）：硬開會 sys.exit 拖垮整個行程，下一輪再看
                log.warning("%s:%s 沒人在聽、位址也綁不上，等它回來", host, PORT)
                continue
            log.warning("%s:%s 的監聽被關掉了，補開一個", host, PORT)
            asyncio.ensure_future(uvicorn.Server(_config(host, "off")).serve())
    await task


# ---------- 事件迴圈看門狗 ----------
# 迴圈上的心跳每秒更新；另一條執行緒每秒看一次，超過 STALL_S 秒沒更新就把所有執行緒的 stack 寫進 log。
# 同一次停頓只記一次，恢復時再記一行停了多久。

_beat = {"t": time.monotonic(), "stalled": 0.0}


async def _heartbeat():
    while True:
        _beat["t"] = time.monotonic()
        await asyncio.sleep(1)


def check_stall(now=None):
    """看門狗每秒叫一次；回有沒有寫 stack。"""
    lag = (now or time.monotonic()) - _beat["t"]
    if lag <= STALL_S:
        if _beat["stalled"]:
            log.warning("事件迴圈恢復了（這次至少停了 %.1f 秒）", _beat["stalled"])
            _beat["stalled"] = 0.0
        return False
    first = not _beat["stalled"]
    _beat["stalled"] = lag
    if not first:
        return False
    names = {t.ident: t.name for t in threading.enumerate()}
    stacks = "".join("--- thread %s (%s)\n%s" % (names.get(tid, "?"), tid, "".join(traceback.format_stack(fr)))
                     for tid, fr in sys._current_frames().items())
    log.warning("事件迴圈 %.1f 秒沒有動靜，所有執行緒的 stack：\n%s", lag, stacks)
    return True


def _watchdog():
    while True:
        time.sleep(1)
        try:
            check_stall()
        except Exception:
            log.exception("watchdog")


def _loop_exception(loop, ctx):
    """手機那頭先斷線時 3.11 Proactor 收尾會報 ConnectionResetError（WinError 10054），量多到把真錯誤淹掉；略過。"""
    if isinstance(ctx.get("exception"), ConnectionResetError):
        return
    loop.default_exception_handler(ctx)


# ---------- 進入點 ----------

def _already_running():
    """127.0.0.1:PORT 已經有人在聽（正牌實例）。只認「連得上」：連線被拒、逾時都當沒人，照常啟動。"""
    try:
        socket.create_connection(("127.0.0.1", PORT), timeout=2).close()
        return True
    except OSError:
        return False


def _log_handler(path):
    """5MB×3 輪替。stdout/stderr 不接到同一個檔：另一個 handle 開著，Windows 改名會失敗（WinError 32）。"""
    return RotatingFileHandler(str(path), maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS, encoding="utf-8")


def _warn_weak_token():
    t = CONFIG["auth_token"]
    if t and len(t) < 16:
        log.warning("auth_token 只有 %d 個字元，太短（建議 16 個以上的亂數）；照常啟動", len(t))


def main():
    LOG_FILE.parent.mkdir(exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s",
                        handlers=[_log_handler(LOG_FILE)])
    # pythonw 下 stdout/stderr 是 None，接到另一個檔避免噴錯
    if sys.stdout is None or sys.stderr is None:
        f = open(LOG_FILE.with_name("stderr.log"), "a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = f
        if sys.stderr is None:
            sys.stderr = f
    # 排程或看門狗重複來起一次：正牌還在就安靜退出。一定要在啟動程序之前擋——第二個實例的啟動程序
    # 會把正牌實例進行中的 run 標成「結果不明」
    if _already_running():
        log.info("127.0.0.1:%s 已經有伺服器在跑，這個實例不啟動", PORT)
        return
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    _warn_weak_token()
    hosts = bind_hosts()
    log.info("claude-chat starting on %s:%s (claude=%s)", hosts, PORT, CLAUDE_ARGV)

    async def serve_all():
        asyncio.get_running_loop().set_exception_handler(_loop_exception)
        _beat["t"] = time.monotonic()
        hb = asyncio.ensure_future(_heartbeat())   # noqa: F841  留著參照，不然 task 可能被回收
        threading.Thread(target=_watchdog, name="loop-watchdog", daemon=True).start()
        # 啟動程序只由第一個位址跑一次：每個位址各跑一份的話，桌面通道會登記兩次、首頁暖機也做兩遍
        await asyncio.gather(*(_serve(h, "auto" if i == 0 else "off") for i, h in enumerate(hosts)))

    try:
        asyncio.run(serve_all())
    except KeyboardInterrupt:
        pass
    except OSError as e:
        log.error("port busy or bind failed: %s", e)


if __name__ == "__main__":
    main()
