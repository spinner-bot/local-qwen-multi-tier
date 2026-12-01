"""Measure real SQLite reads on a long conversation while another connection appends pairs."""
import math
import sqlite3
import statistics
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from local_qwen.store import ConversationStore


def main():
    size, writers, readers, repeats = 50000, 48, 8, 20
    with tempfile.TemporaryDirectory() as tmp:
        store = ConversationStore(Path(tmp)/"long.sqlite")
        sid = store.create_session("l1")
        other = store.create_session("l2")
        def seed():
            for index in range(1,size+1):
                yield (sid, "user", f"q{index}")
                yield (sid, "assistant", f"a{index}")
                if index % 5 == 0:
                    yield (other, "user", "其他会话")
                    yield (other, "assistant", "其他会话回答")
        with sqlite3.connect(store.path) as db:
            db.executemany("INSERT INTO messages(session_id,role,content,created_at) VALUES (?,?,?,'验收')",seed())
            plan = db.execute("EXPLAIN QUERY PLAN SELECT COUNT(*) FROM messages WHERE session_id=?", (sid,)).fetchall()
        barrier = threading.Barrier(readers+1)
        def append():
            barrier.wait(10)
            for i in range(size+1,size+writers+1):
                store.append_turn(sid, f"q{i}", f"a{i}")
        def read():
            barrier.wait(10)
            results = []
            for _ in range(repeats):
                start = time.monotonic()
                rows, total = store.history_for_turn(sid)
                results.append((time.monotonic()-start)*1000)
                assert size <= total <= size+writers
                expected = [f"{prefix}{i}" for i in range(total-19,total+1) for prefix in ("q","a")]
                assert [row["content"] for row in rows] == expected
            return results
        with ThreadPoolExecutor(max_workers=readers+1) as pool:
            changing = pool.submit(append)
            data = [pool.submit(read) for _ in range(readers)]
            latencies = sorted(sample for future in data for sample in future.result())
            changing.result()
        rows,total = store.history_for_turn(sid)
        assert (len(rows),total,rows[-1]["content"]) == (40,size+writers,f"a{size+writers}")
        assert store.history_for_turn(other)[1] == size//5
        print("计数查询计划",plan[0][-1])
        print(f"源会话 {size} 轮，交错的另一会话 {size//5} 轮，追加 {writers} 轮。"
              f"{readers} 个并发读者共 {len(latencies)} 次按轮逐项核对快照，均取回最新 20 轮。")
        print(f"范围和最近正文读取耗时（毫秒） 中位数 {statistics.median(latencies):.2f}，"
              f"P95 {latencies[math.ceil(.95*len(latencies))-1]:.2f}，最大 {max(latencies):.2f}。")


if __name__ == "__main__":
    main()
