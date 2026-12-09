"""行程查詢：結束了的行程不能算活著。"""
import subprocess
import time

from claude_chat.procs import _pid_alive


def test_a_process_that_has_exited_is_not_alive_even_while_someone_still_holds_its_handle():
    """Windows 上行程結束後，只要還有人握著它的 handle（啟動它的父行程通常就握著），OpenProcess 照樣成功。
    用真的對話行程驗「電腦那個行程不在了」時抓到：關掉之後 30 秒都還被當成活著。"""
    # p 一直握著它的 handle。用 ping 當靶：單一行程（venv 的 python.exe 會再生一隻子行程，殺掉外層會留下孤兒）
    p = subprocess.Popen(["ping", "-n", "60", "127.0.0.1"], stdout=subprocess.DEVNULL)
    try:
        assert _pid_alive(p.pid) is True
        p.kill()
        p.wait(10)
        t0 = time.time()
        while _pid_alive(p.pid) and time.time() - t0 < 2:
            time.sleep(0.05)
        assert _pid_alive(p.pid) is False
    finally:
        p.kill()
        p.wait(10)


def test_a_pid_that_does_not_exist_is_not_alive():
    assert _pid_alive(0x7FFFFFF0) is False and _pid_alive(None) is False and _pid_alive("x") is False
