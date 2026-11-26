"""本機 token 統計（claude_chat/usage.py）：增量讀——還在長的檔只解析新寫進來的完整行，結果跟整檔重算一樣。"""
import time

from helpers import append_jsonl, assistant, iso, write_jsonl

from claude_chat import usage as U


def turn(rid, out_tokens, ts):
    r = assistant("回覆", ts=iso(ts), requestId=rid)
    r["message"]["model"] = "claude-opus-5"
    r["message"]["usage"] = {"input_tokens": 1, "output_tokens": out_tokens}
    return r


def test_usage_reads_only_new_lines_and_matches_a_full_recount(tmp_path, monkeypatch):
    monkeypatch.setattr(U, "PROJECTS_DIR", tmp_path)
    monkeypatch.setattr(U, "_usage_cache", {})
    now = time.time()
    f = write_jsonl(tmp_path / "p" / "s.jsonl", [turn("r1", 10, now), turn("r2", 20, now)])
    assert U.token_usage()["today"]["out"] == 30
    parsed = []
    real = U._loads
    monkeypatch.setattr(U, "_loads", lambda line: parsed.append(line) or real(line))
    append_jsonl(f, [turn("r2", 20, now), turn("r3", 5, now)])   # r2 重複（同一個請求分好幾行寫）不能算兩次
    with open(f, "a", encoding="utf-8") as fh:
        fh.write('{"type":"assistant","message":{"usage"')        # 寫到一半的行：這次不算
    assert U.token_usage()["today"] == {"msgs": 3, "in": 3, "out": 35, "cache_read": 0, "cache_write": 0}
    assert len(parsed) == 2   # 只解析新增的兩行，舊的不重讀
    monkeypatch.setattr(U, "_usage_cache", {})
    assert U.token_usage()["today"]["out"] == 35   # 從頭整檔重算也一樣
