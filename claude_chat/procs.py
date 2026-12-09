# -*- coding: utf-8 -*-
"""Windows 行程查詢（ctypes）：pid 活著嗎、行程建立時間（pid 會被回收再用，要配建立時間才認得是同一隻）。"""
import ctypes


def _pid_alive(pid):
    try:
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000, False, int(pid))
        if h:
            # 行程結束後，只要還有人握著它的 handle（啟動它的父行程通常就握著），OpenProcess 照樣成功：要看結束碼。
            # 259＝還在跑（STILL_ACTIVE）；問不到結束碼就照舊當它活著
            code = ctypes.c_ulong()
            ok = k.GetExitCodeProcess(h, ctypes.byref(code))
            k.CloseHandle(h)
            return not ok or code.value == 259
    except Exception:
        pass
    return False


def _proc_start_ft(pid):
    k = ctypes.windll.kernel32
    h = k.OpenProcess(0x1000, False, pid)
    if not h:
        return "0"
    import ctypes.wintypes as w

    class FT(ctypes.Structure):
        _fields_ = [("lo", w.DWORD), ("hi", w.DWORD)]
    c, e, kk, u = FT(), FT(), FT(), FT()
    try:
        k.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(kk), ctypes.byref(u))
    finally:
        k.CloseHandle(h)
    return str((c.hi << 32) | c.lo)
