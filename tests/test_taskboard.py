"""Task board: lease, приёмка, deps, reload."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.taskboard import TaskBoard  # noqa: E402


def test_claim_and_lease(tmp_path):
    b = TaskBoard(tmp_path)
    tid = b.add("T", owner="versta")["id"]
    assert b.claim(tid, "luch")["exit"] == 0
    assert b.claim(tid, "daedalus")["exit"] == 2
    assert b.claim(tid, "daedalus", ttl_min=0)["exit"] == 2  # lease ещё жив


def test_review_by_executor_denied(tmp_path):
    b = TaskBoard(tmp_path)
    tid = b.add("T", owner="versta")["id"]
    b.claim(tid, "luch")
    b.complete(tid, "luch", "done")
    assert b.accept(tid, "luch", True)["exit"] == 2
    assert b.accept(tid, "versta", True)["exit"] == 0
    assert b.list("done")["count"] == 1


def test_deps_block_claim(tmp_path):
    b = TaskBoard(tmp_path)
    t1 = b.add("T1")["id"]
    t2 = b.add("T2", deps=[t1])["id"]
    assert b.claim(t2, "x")["exit"] == 2
    b.claim(t1, "x")
    b.complete(t1, "x", "ok")
    b.accept(t1, "versta", True)
    assert b.claim(t2, "x")["exit"] == 0


def test_reload_projection(tmp_path):
    b = TaskBoard(tmp_path)
    tid = b.add("T")["id"]
    b.claim(tid, "x")
    b.complete(tid, "x", "ok")
    b2 = TaskBoard(tmp_path)
    assert b2.list("review")["count"] == 1
