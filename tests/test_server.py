"""進入點：監聽被關掉要在同一個位址補開。"""
import asyncio

import server as S


def test_listener_closed_by_proactor_is_reopened(monkeypatch):
    """Proactor 接連線遇到 OSError（如 WinError 64）會把監聽 socket 關掉、行程照活，127.0.0.1 從此連不上。
    這裡照它的做法直接關掉 uvicorn 的監聽 socket，看門員要在同一個位址補開一個。"""
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    made = []

    class Rec(S.uvicorn.Server):
        def __init__(self, config):
            super().__init__(config)
            made.append(self)

    monkeypatch.setattr(S, "PORT", port)
    monkeypatch.setattr(S, "LISTENER_CHECK_S", 0.2)
    monkeypatch.setattr(S.uvicorn, "Server", Rec)

    async def connect_ok():
        try:
            _, w = await asyncio.open_connection("127.0.0.1", port)
        except ConnectionRefusedError:
            return False
        w.close()
        return True

    async def scenario():
        serve = asyncio.ensure_future(S._serve("127.0.0.1", lifespan="off"))
        for _ in range(50):
            if made and made[0].started:
                break
            await asyncio.sleep(0.05)
        assert await connect_ok()
        for srv in made[0].servers:
            for sock in srv._sockets:
                sock.close()   # 跟 proactor_events 遇到 OSError 時的 sock.close() 一樣
        assert not await connect_ok()
        for _ in range(40):
            await asyncio.sleep(0.1)
            if len(made) > 1 and made[-1].started and await connect_ok():
                break
        assert len(made) == 2 and made[1].config.lifespan == "off" and await connect_ok()
        for m in made:
            m.should_exit = True
        await asyncio.wait_for(serve, 5)

    asyncio.run(scenario())


def test_watchdog_logs_all_stacks_once_per_stall_and_again_after_recovery(monkeypatch, caplog):
    """卡住時查不出誰起的頭：事件迴圈超過 STALL_S 秒沒心跳就把所有執行緒的 stack 寫進 log，同一次停頓只記一次。"""
    import logging
    import time
    caplog.set_level(logging.INFO, logger="claude-chat")
    monkeypatch.setitem(S._beat, "stalled", 0.0)
    now = time.monotonic()
    monkeypatch.setitem(S._beat, "t", now - 1)
    assert S.check_stall(now) is False and not caplog.records
    monkeypatch.setitem(S._beat, "t", now - 5)
    assert S.check_stall(now) is True
    msg = caplog.records[-1].getMessage()
    assert "5.0 秒" in msg and "test_watchdog_logs_all_stacks" in msg and "MainThread" in msg   # 帶得出是哪段程式卡住
    assert S.check_stall(now + 1) is False and len(caplog.records) == 1   # 還在停：不洗版
    monkeypatch.setitem(S._beat, "t", now + 2)
    assert S.check_stall(now + 2) is False and "恢復" in caplog.records[-1].getMessage()
    monkeypatch.setitem(S._beat, "t", now - 10)
    assert S.check_stall(now) is True   # 恢復後的下一次停頓再記


def test_loop_exception_handler_drops_connection_resets_only(monkeypatch):
    seen = []

    class Loop:
        def default_exception_handler(self, ctx):
            seen.append(ctx)
    S._loop_exception(Loop(), {"exception": ConnectionResetError(10054, "遠端主機已強制關閉一個現存的連線")})
    assert seen == []
    S._loop_exception(Loop(), {"exception": ValueError("真的錯")})
    S._loop_exception(Loop(), {"message": "沒有 exception 的情況"})
    assert len(seen) == 2


def test_log_rotates_past_5mb_while_stderr_file_is_open(tmp_path):
    """stdout/stderr 改接 stderr.log 後，主 log 才能在 Windows 上改名輪替（同檔另一個 handle 開著會 WinError 32）。"""
    import logging
    log_file = tmp_path / "server.log"
    errs = open(tmp_path / "stderr.log", "a", encoding="utf-8")   # 跟 main() 一樣：pythonw 的 stdout/stderr 開著
    h = S._log_handler(log_file)
    failed = []
    h.handleError = lambda record: failed.append(record)   # 輪替失敗時 logging 只會呼叫這個、不丟例外
    lg = logging.getLogger("rotate-test")
    lg.propagate = False
    lg.addHandler(h)
    try:
        line = "x" * 100_000   # 一行 100KB、寫 62 行≈6MB：跨過真的 5MB 門檻，不用逐行寫六千次
        for _ in range(62):
            lg.warning(line)
    finally:
        lg.removeHandler(h)
        h.close()
        errs.close()
    assert not failed
    assert (tmp_path / "server.log.1").exists() and log_file.stat().st_size < S.LOG_MAX_BYTES


def test_already_running_sees_a_listener_and_main_exits_before_startup(monkeypatch, tmp_path):
    """排程每 10 分鐘起一次：正牌在聽就安靜退出，不能跑到啟動程序（會把正牌的 run 標成結果不明）。"""
    import socket
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen()
    port = srv.getsockname()[1]
    monkeypatch.setattr(S, "PORT", port)
    assert S._already_running() is True
    monkeypatch.setattr(S, "LOG_FILE", tmp_path / "logs" / "server.log")
    monkeypatch.setattr(S.asyncio, "run", lambda *a: (_ for _ in ()).throw(AssertionError("不該啟動")))
    monkeypatch.setattr(S.asyncio, "set_event_loop_policy", lambda *a: None)
    assert S.main() is None
    srv.close()
    assert S._already_running() is False


def test_startup_runs_once_when_bound_to_two_addresses(monkeypatch, tmp_path):
    """bind_tailscale 開著時有兩個位址：啟動程序只由第一個跑，不然桌面通道登記兩次、首頁暖機做兩遍。"""
    seen = []

    async def fake_serve(host, lifespan="auto"):
        seen.append((host, lifespan))
    monkeypatch.setattr(S, "LOG_FILE", tmp_path / "logs" / "server.log")
    monkeypatch.setattr(S, "_already_running", lambda: False)
    monkeypatch.setattr(S, "bind_hosts", lambda: ["127.0.0.1", "100.64.0.1"])
    monkeypatch.setattr(S, "_serve", fake_serve)
    monkeypatch.setattr(S, "_watchdog", lambda: None)
    monkeypatch.setattr(S.asyncio, "set_event_loop_policy", lambda *a: None)
    S.main()
    assert seen == [("127.0.0.1", "auto"), ("100.64.0.1", "off")]


def test_bind_hosts_waits_while_tailscale_ip_cannot_be_bound_yet(monkeypatch):
    """Tailscale 正在連線途中：tailscale ip 已經回 100.x，但這個位址還綁不上。直接拿去開的話 uvicorn 會 sys.exit，
    連 127.0.0.1 一起停掉。要等到綁得上才放進清單。"""
    from types import SimpleNamespace

    import claude_chat.config as C
    binds = [False, True]
    monkeypatch.setitem(C.CONFIG, "bind_tailscale", True)
    monkeypatch.setattr(C.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout="100.1.2.3\n"))
    monkeypatch.setattr(C, "can_bind", lambda host: binds.pop(0))
    monkeypatch.setattr(C.time, "sleep", lambda _: None)
    assert C.bind_hosts() == ["127.0.0.1", "100.1.2.3"] and not binds


def test_can_bind_says_no_for_an_address_this_machine_does_not_have(monkeypatch):
    import socket

    import claude_chat.config as C
    with socket.socket() as s:   # 拿一個空的埠：PORT 本身可能正被別的服務用著
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    monkeypatch.setattr(C, "PORT", port)
    assert C.can_bind("127.0.0.1") is True
    assert C.can_bind("192.0.2.1") is False   # TEST-NET-1：保證不是本機位址
