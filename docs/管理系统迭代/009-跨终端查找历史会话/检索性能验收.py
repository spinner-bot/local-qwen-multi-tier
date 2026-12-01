"""Measure literal search on a synthetic personal workspace. Run with PYTHONPATH=src."""
from pathlib import Path
from statistics import median, quantiles
from tempfile import TemporaryDirectory
from time import perf_counter
import sqlite3

from local_qwen.store import ConversationStore


def main():
    with TemporaryDirectory() as temp:
        store = ConversationStore(Path(temp) / "search.sqlite")
        sessions, turns = 2000, 12
        filler = "研发现场正在整理今天的设备观测数据。" * 6
        with sqlite3.connect(store.path) as db:
            for i in range(sessions):
                sid = str(i)
                now = f"{i:06d}"
                db.execute("INSERT INTO sessions(id,tier,title,created_at,updated_at,project) VALUES(?,?,?,?,?,?)",
                           (sid, "l1", "工作记录"+sid, now, now, "项目"+str(i % 10)))
                for turn in range(turns):
                    tag = "误差系数%_甲" if i % 50 == 0 and turn == 3 else ""
                    db.executemany("INSERT INTO messages(session_id,role,content,created_at) VALUES(?,?,?,?)",
                                   [(sid, "user", filler+str(turn), now),
                                    (sid, "assistant", filler+tag, now)])
        print(f"临时数据 {sessions} 个会话，{sessions * turns * 2} 条消息，数据库 {store.path.stat().st_size / (1024**2):.1f} MiB")
        for query, expected in (("误差系数%_甲", 30), ("项目3", 30), ("无此文字", 0)):
            samples = []
            for _ in range(11):
                start = perf_counter()
                rows = store.search_sessions(query, 30, 0)
                samples.append((perf_counter() - start) * 1000)
                assert len(rows) == expected
            # Exclude the first query of each kind; these timings describe warm local reads.
            warm = samples[1:]
            p95 = quantiles(warm, n=20, method="inclusive")[18]
            print(f"{query!r} 首页 {expected} 项，首查 {samples[0]:.1f} ms，后续 10 次中位数 {median(warm):.1f} ms，P95 {p95:.1f} ms")
        second = store.search_sessions("误差系数%_甲", 30, 30)
        assert len(second) == 10 and all("误差系数%_甲" in row["match_excerpt"] for row in second)
        print("末页 10 项全部包含指定正文字面量")


if __name__ == "__main__":
    main()
