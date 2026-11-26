"""Flask 路由级自测：后台异步排样、双工作页、任务合并、失效收起与重启续算。"""
import os
import sqlite3
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_fd, DB = tempfile.mkstemp(suffix=".db")
os.close(_fd)
os.environ["MUSICBOX_DB"] = DB
os.environ["SEED_DEMO"] = "0"

import app as m  # noqa: E402
import pytest  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def _start_worker():
    m.init_db(seed=False)
    m.manager.recover_on_startup()
    m.manager.start()
    yield
    m.manager.wait_idle(timeout=10)


@pytest.fixture()
def client():
    # 后台 worker 持有 WAL 连接，不能删数据库文件；每轮清空全部表即可
    m.manager.wait_idle(timeout=10)
    conn = sqlite3.connect(DB)
    conn.execute("PRAGMA foreign_keys = OFF")
    for tbl in ("solutions", "solve_jobs", "punches", "groups", "tunes"):
        conn.execute(f"DELETE FROM {tbl}")
    conn.execute("DELETE FROM sqlite_sequence")
    conn.commit()
    conn.close()
    m.app.config.update(TESTING=True)
    with m.app.test_client() as c:
        yield c
    m.manager.wait_idle(timeout=10)


def create_tune(client, **kw):
    data = {"name": "测试曲", "strip_length": "12", "min_spacing": "2"}
    data.update(kw)
    resp = client.post("/tunes", data=data)
    assert resp.status_code == 302
    return int(resp.headers["Location"].split("/")[-2])


def save_groups(client, tid, text):
    return client.post(f"/tune/{tid}/groups", data={"groups_text": text},
                       follow_redirects=True)


def state(client, tid):
    return client.get(f"/tune/{tid}/state").get_json()


def test_create_save_async_solve_flow(client):
    tid = create_tune(client)
    resp = save_groups(client, tid, "2: C4\n5: G4 E4")
    assert resp.status_code == 200
    # 保存立即返回，此时任务在后台排队/计算，页面不直接给待打孔
    st = state(client, tid)
    assert st["job_status"] in ("queued", "running")
    assert st["latest"] is None and st["active"] is False
    assert m.manager.wait_idle(tid)
    st = state(client, tid)
    assert st["job_status"] is None and st["active"] is True
    assert st["latest"]["feasible"] is True
    assert st["latest"]["total_shift"] == 0
    # 还要打的孔：2:C4、5:G4、5:E4
    assert st["latest"]["detail"]["holes_to_punch"] == \
        [[2, "C4"], [5, "E4"], [5, "G4"]]
    # 改谱页挂载排样面板，初始状态以 JSON 内嵌，由前端 JS 渲染
    page = client.get(f"/tune/{tid}/score").get_data(as_text=True)
    assert "layout-panel" in page and "layout.js" in page


def test_two_work_pages_and_legacy_redirect(client):
    tid = create_tune(client)
    save_groups(client, tid, "2: C4")
    m.manager.wait_idle(tid)
    assert client.get(f"/tune/{tid}/score").status_code == 200
    assert client.get(f"/tune/{tid}/punch").status_code == 200
    old = client.get(f"/tune/{tid}")
    assert old.status_code == 302 and old.headers["Location"].endswith(
        f"/tune/{tid}/score")
    assert client.get("/tune/999999/score").status_code == 404


def test_punch_record_and_reuse(client):
    tid = create_tune(client)
    save_groups(client, tid, "2: C4\n5: G4")
    m.manager.wait_idle(tid)
    resp = client.post(f"/tune/{tid}/punches",
                       data={"punches_text": "2 C4"}, follow_redirects=True)
    assert resp.status_code == 200
    assert m.manager.wait_idle(tid)
    st = state(client, tid)
    assert st["latest"]["detail"]["reused"] == [[2, "C4"]]
    assert st["latest"]["detail"]["holes_to_punch"] == [[5, "G4"]]
    conn = sqlite3.connect(DB)
    n = conn.execute("SELECT COUNT(*) FROM punches WHERE tune_id=?", (tid,)).fetchone()[0]
    conn.close()
    assert n == 1


def test_duplicate_punch_ignored(client):
    tid = create_tune(client)
    save_groups(client, tid, "2: C4")
    client.post(f"/tune/{tid}/punches", data={"punches_text": "2 C4"})
    client.post(f"/tune/{tid}/punches", data={"punches_text": "2 C4"})
    m.manager.wait_idle(tid)
    conn = sqlite3.connect(DB)
    n = conn.execute("SELECT COUNT(*) FROM punches WHERE tune_id=?", (tid,)).fetchone()[0]
    conn.close()
    assert n == 1


def test_infeasible_collapses_old_solution_keeps_punches(client):
    tid = create_tune(client)
    save_groups(client, tid, "2: C4")
    assert m.manager.wait_idle(tid)
    # 补记一个任何组都够不着的孔 → 无解；求解期间旧排样作为 stale 收起
    client.post(f"/tune/{tid}/punches", data={"punches_text": "11 C4"})
    st = state(client, tid)
    assert st["job_status"] in ("queued", "running")
    assert st["latest"] is None and st["stale"] is not None
    assert m.manager.wait_idle(tid)
    st = state(client, tid)
    assert st["active"] is True and st["latest"]["feasible"] is False
    assert "没有任何音符组" in st["latest"]["message"]
    # 打孔页保留打孔记录；旧排样通过初始 state 下发，前端折叠展示（勿照此打孔）
    page = client.get(f"/tune/{tid}/punch").get_data(as_text=True)
    assert "layout-panel" in page and "11" in page and "C4" in page
    # 折叠与警示文案由前端脚本渲染
    js = client.get("/static/layout.js").get_data(as_text=True)
    assert "勿照此打孔" in js and "old-solution" in js
    conn = sqlite3.connect(DB)
    n = conn.execute("SELECT COUNT(*) FROM punches WHERE tune_id=?", (tid,)).fetchone()[0]
    conn.close()
    assert n == 1


def test_active_infeasible_keeps_old_feasible_collapsed(client):
    """当前版本生效但无解时，更早的可行排样折叠为失效参考。"""
    tid = create_tune(client)
    save_groups(client, tid, "2: C4")
    m.manager.wait_idle(tid)
    # 制造无解版本
    client.post(f"/tune/{tid}/punches", data={"punches_text": "11 C4"})
    m.manager.wait_idle(tid)
    st = state(client, tid)
    assert st["active"] is True and st["latest"]["feasible"] is False
    assert st["stale_old_feasible"]["feasible"] is True
    assert st["stale_old_feasible"]["tune_version"] < st["version"]


def test_delete_bad_punch_recovers_solution(client):
    tid = create_tune(client)
    save_groups(client, tid, "2: C4")
    client.post(f"/tune/{tid}/punches", data={"punches_text": "11 C4"})
    m.manager.wait_idle(tid)
    assert state(client, tid)["latest"]["feasible"] is False
    conn = sqlite3.connect(DB)
    pid = conn.execute(
        "SELECT id FROM punches WHERE tune_id=? AND pos=11", (tid,)).fetchone()[0]
    conn.close()
    client.post(f"/tune/{tid}/punches/{pid}/delete")
    assert m.manager.wait_idle(tid)
    st = state(client, tid)
    assert st["latest"]["feasible"] is True  # 删误记孔后自动补算成功


def test_group_limit_16(client):
    tid = create_tune(client, strip_length="60")
    text = "\n".join(f"{3 * i + 1}: C4" for i in range(17))
    resp = save_groups(client, tid, text)
    assert "1～16" in resp.get_data(as_text=True)


def test_groups_must_be_increasing(client):
    tid = create_tune(client)
    resp = save_groups(client, tid, "5: C4\n3: G4")
    assert "严格递增" in resp.get_data(as_text=True)


def test_group_pos_out_of_strip(client):
    tid = create_tune(client)
    resp = save_groups(client, tid, "2: C4\n99: G4")
    assert "超出纸带范围" in resp.get_data(as_text=True)


def test_punch_out_of_strip_rejected(client):
    tid = create_tune(client)
    save_groups(client, tid, "2: C4")
    m.manager.wait_idle(tid)
    resp = client.post(f"/tune/{tid}/punches",
                       data={"punches_text": "99 C4"}, follow_redirects=True)
    assert "超出纸带范围" in resp.get_data(as_text=True)


def test_pitch_normalization(client):
    tid = create_tune(client)
    save_groups(client, tid, "2: c4 Bb3\n5: 60")
    m.manager.wait_idle(tid)
    st = state(client, tid)
    notes = [a["notes"] for a in st["latest"]["detail"]["assignments"]]
    assert notes == [["C4", "A#3"], ["60"]]


def test_meta_update_triggers_resolve(client):
    tid = create_tune(client)
    save_groups(client, tid, "2: C4\n3: C4\n4: C4")  # 孔距 2 下可挪成 (1,3,5)
    m.manager.wait_idle(tid)
    assert state(client, tid)["latest"]["feasible"] is True
    # 孔距改成 3 → 三组同音 ±1 挪不出两两 ≥3 → 后台补算得无解
    client.post(f"/tune/{tid}/meta",
                data={"name": "测试曲", "strip_length": "12",
                      "min_spacing": "3"})
    assert m.manager.wait_idle(tid)
    st = state(client, tid)
    assert st["latest"]["feasible"] is False


def test_manual_solve_button_coalesced(client, monkeypatch):
    """同版本排队 / 计算中重复点「立即重排」合为一次。"""
    import solver
    orig = solver.solve
    gate = threading.Event()

    def slow_solve(*a, **k):
        gate.wait(5)
        return orig(*a, **k)

    monkeypatch.setattr(m, "solve", slow_solve)
    tid = create_tune(client)
    save_groups(client, tid, "2: C4")
    m.manager.wait_idle(tid)
    # 同版本连点两次（求解被 gate 卡住，第二次必然落在排队/计算窗口内）
    r1 = client.post(f"/tune/{tid}/solve",
                     headers={"Accept": "application/json"})
    time.sleep(0.1)
    r2 = client.post(f"/tune/{tid}/solve",
                     headers={"Accept": "application/json"})
    assert r1.get_json()["ok"] is True and r2.get_json()["ok"] is True
    conn = sqlite3.connect(DB)
    assert conn.execute("SELECT COUNT(*) FROM solve_jobs").fetchone()[0] == 1
    conn.close()
    gate.set()
    assert m.manager.wait_idle(tid)
    conn = sqlite3.connect(DB)
    rows = conn.execute(
        "SELECT tune_version FROM solutions WHERE tune_id=?", (tid,)).fetchall()
    conn.close()
    assert [r[0] for r in rows] == [2, 2]  # 保存一次 + 合并后的手动重排一次


def test_rapid_saves_only_latest_version_runs(client, monkeypatch):
    """计算期间连续保存：中间版本不落结论，最终只补算最新版本。"""
    import solver
    orig = solver.solve

    def slow_solve(*a, **k):
        time.sleep(0.25)
        return orig(*a, **k)

    monkeypatch.setattr(m, "solve", slow_solve)

    tid = create_tune(client)
    save_groups(client, tid, "2: C4")
    time.sleep(0.05)  # 让 worker 先进入 running
    client.post(f"/tune/{tid}/groups", data={"groups_text": "3: C4"})
    client.post(f"/tune/{tid}/groups", data={"groups_text": "4: C4"})
    client.post(f"/tune/{tid}/groups", data={"groups_text": "5: C4"})
    assert m.manager.wait_idle(tid, timeout=15)
    st = state(client, tid)
    assert st["version"] == 5 and st["job_status"] is None
    assert st["latest"]["tune_version"] == 5
    conn = sqlite3.connect(DB)
    versions = [r[0] for r in conn.execute(
        "SELECT tune_version FROM solutions WHERE tune_id=? ORDER BY id",
        (tid,))]
    conn.close()
    # 中间版本 3、4 不会产生结论；最新版本 5 必有结论
    assert versions[-1] == 5
    assert all(v in (2, 5) for v in versions)


def test_single_running_job_per_tune(client, monkeypatch):
    """同一曲目同时最多一次求解：运行中再保存只提升排队版本。"""
    import solver
    orig = solver.solve
    entered = threading.Event()

    def slow_solve(*a, **k):
        entered.set()
        time.sleep(0.3)
        return orig(*a, **k)

    monkeypatch.setattr(m, "solve", slow_solve)
    tid = create_tune(client)
    save_groups(client, tid, "2: C4")
    assert entered.wait(5)
    client.post(f"/tune/{tid}/groups", data={"groups_text": "3: C4"})
    conn = sqlite3.connect(DB)
    jobs = conn.execute("SELECT status, target_version FROM solve_jobs").fetchall()
    conn.close()
    # 每曲至多一行任务；running 行版本不动，最新版本排队等待
    assert len(jobs) == 1
    assert jobs[0][0] == "running"
    assert m.manager.wait_idle(tid, timeout=15)
    assert state(client, tid)["latest"]["tune_version"] == 3


def test_restart_recovers_unfinished_latest(client):
    """重启后按已保存数据自动补算未完成的最新版本。"""
    tid = create_tune(client)
    save_groups(client, tid, "2: C4\n5: G4")
    m.manager.wait_idle(tid)
    # 再改一版但不让它算完：直接把任务置为 running 后模拟进程退出
    client.post(f"/tune/{tid}/groups", data={"groups_text": "2: C4\n6: G4"})
    m.manager.wait_idle(tid)  # 让正常任务先跑完，随后手动制造中断现场
    conn = sqlite3.connect(DB)
    cur_version = conn.execute(
        "SELECT version FROM tunes WHERE id=?", (tid,)).fetchone()[0]
    conn.execute(
        "INSERT INTO solve_jobs (tune_id, target_version, status, started_at)"
        " VALUES (?,?, 'running', datetime('now'))"
        " ON CONFLICT(tune_id) DO UPDATE SET"
        " target_version=excluded.target_version, status='running'",
        (tid, cur_version))
    # 删掉当前版本结论，模拟“算了一半进程没了”
    conn.execute("DELETE FROM solutions WHERE tune_id=? AND tune_version=?",
                 (tid, cur_version))
    conn.commit()
    conn.close()

    pending = m.manager.recover_on_startup()
    assert pending == 1
    assert m.manager.wait_idle(tid, timeout=15)
    st = state(client, tid)
    assert st["job_status"] is None and st["active"] is True
    assert st["latest"]["tune_version"] == cur_version


def test_worker_retries_then_abands_after_repeated_failure(client, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("模拟求解器崩溃")

    monkeypatch.setattr(m, "solve", boom)
    tid = create_tune(client)
    save_groups(client, tid, "2: C4")
    # 重试达到上限后任务被移除，并落一条失败结论
    assert m.manager.wait_idle(tid, timeout=20)
    st = state(client, tid)
    assert st["job_status"] is None and st["active"] is True
    assert st["latest"]["feasible"] is False
    assert "已停止" in st["latest"]["message"]


def test_schema_migration_adds_attempts_columns():
    """旧版本库（无 attempts/last_error 列）启动时自动补列。"""
    old_db = tempfile.mktemp(suffix=".db")
    conn = sqlite3.connect(old_db)
    conn.executescript(m.SCHEMA.replace(
        "    attempts INTEGER NOT NULL DEFAULT 0,\n    last_error TEXT,\n", ""))
    conn.execute("INSERT INTO tunes (name, strip_length, min_spacing)"
                 " VALUES ('旧库', 10, 2)")
    conn.commit()
    conn.close()
    old_path = m.DB_PATH
    m.DB_PATH = old_db
    try:
        m.init_db(seed=False)
        conn = sqlite3.connect(old_db)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(solve_jobs)")}
        conn.close()
        assert {"attempts", "last_error"} <= cols
    finally:
        m.DB_PATH = old_path
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(old_db + suffix):
                os.remove(old_db + suffix)


def test_index_lists_tune_and_status(client):
    tid = create_tune(client, name="我的曲子")
    save_groups(client, tid, "2: C4")
    page = client.get("/").get_data(as_text=True)
    assert "我的曲子" in page and "改谱" in page and "打孔" in page
    m.manager.wait_idle(tid)
    page = client.get("/").get_data(as_text=True)
    assert "空闲" in page
