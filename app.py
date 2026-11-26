"""手摇音乐盒纸带续排网页（Flask + SQLite + 后台求解线程）。

功能：
- 录入纸带格数、同音孔最小间距、最多 16 组音符（同一拍格的音算一组）；
- 实际打出的孔可随时补记 / 删除误记；
- 改谱、改参数或补记 / 删除孔位只负责保存并把求解任务丢到后台，
  保存请求无须等待求解结束；同一曲目同时最多有一个求解任务，
  连续保存只补算最新版本，同版本重复点「立即重排」合为一次；
- 排样区通过轮询接口自动更新，等待期间收起旧的「待打孔」，
  只有与当前曲目版本相符的最小移位排样或无解结论才生效；
- 服务重启后按已保存的曲谱、参数和孔位自动补算未完成的最新版本；
- 曲谱、打孔记录、历次排样结果与任务状态均存入 SQLite。
"""

import json
import os
import re
import sqlite3
import threading
import time

from flask import (Flask, abort, flash, g, jsonify, redirect, render_template,
                   request, url_for)

from solver import Group, solve

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("MUSICBOX_DB", os.path.join(BASE_DIR, "musicbox.db"))

MAX_GROUPS = 16
MAX_MIN_SPACING = 8  # 求解状态数随孔距指数增长，演示版限制孔距上限
MAX_SOLVE_ATTEMPTS = 5  # 后台任务异常重试上限，避免永久性故障造成死循环
POLL_INTERVAL_MS = 1500

SCHEMA = """
CREATE TABLE IF NOT EXISTS tunes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    strip_length INTEGER NOT NULL,
    min_spacing INTEGER NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tune_id INTEGER NOT NULL REFERENCES tunes(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    orig_pos INTEGER NOT NULL,
    notes TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS punches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tune_id INTEGER NOT NULL REFERENCES tunes(id) ON DELETE CASCADE,
    pos INTEGER NOT NULL,
    pitch TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (tune_id, pos, pitch)
);
CREATE TABLE IF NOT EXISTS solutions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tune_id INTEGER NOT NULL REFERENCES tunes(id) ON DELETE CASCADE,
    tune_version INTEGER NOT NULL,
    feasible INTEGER NOT NULL,
    total_shift INTEGER,
    detail TEXT,
    message TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS solve_jobs (
    tune_id INTEGER PRIMARY KEY REFERENCES tunes(id) ON DELETE CASCADE,
    target_version INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('queued', 'running')),
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    enqueued_at TEXT NOT NULL DEFAULT (datetime('now')),
    started_at TEXT
);
"""

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "musicbox-dev-secret")


# ---------------------------------------------------------------- 数据库

def _connect(db_path: str | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path or DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def get_db():
    if "db" not in g:
        g.db = _connect()
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db(seed: bool = True):
    parent = os.path.dirname(DB_PATH)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = _connect()
    conn.executescript(SCHEMA)
    _migrate(conn)
    if seed and conn.execute("SELECT COUNT(*) FROM tunes").fetchone()[0] == 0:
        seed_demo(conn)
    conn.commit()
    conn.close()


def _migrate(conn):
    """给旧版本库补齐后续新增的任务表列。"""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(solve_jobs)")}
    if "attempts" not in cols:
        conn.execute("ALTER TABLE solve_jobs ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
    if "last_error" not in cols:
        conn.execute("ALTER TABLE solve_jobs ADD COLUMN last_error TEXT")


def seed_demo(conn):
    """写入一段《小星星》示例（含两个已打孔与首次排样），便于演示。"""
    cur = conn.execute(
        "INSERT INTO tunes (name, strip_length, min_spacing) VALUES (?,?,?)",
        ("示例：小星星片段", 28, 2))
    tid = cur.lastrowid
    melody = ["C4", "C4", "G4", "G4", "A4", "A4", "G4",
              "F4", "F4", "E4", "E4", "D4", "D4", "C4"]
    groups = []
    for seq, note in enumerate(melody, 1):
        pos = 2 * seq - 1
        conn.execute(
            "INSERT INTO groups (tune_id, seq, orig_pos, notes) VALUES (?,?,?,?)",
            (tid, seq, pos, note))
        groups.append(Group(pos=pos, notes=(note,)))
    punches = {(1, "C4"), (3, "C4")}
    for pos, pitch in sorted(punches):
        conn.execute(
            "INSERT OR IGNORE INTO punches (tune_id, pos, pitch) VALUES (?,?,?)",
            (tid, pos, pitch))
    res = solve(28, 2, groups, punches)
    if res.feasible:
        conn.execute(
            "INSERT INTO solutions"
            " (tune_id, tune_version, feasible, total_shift, detail, message)"
            " VALUES (?,?,?,?,?,?)",
            (tid, 1, 1, res.total_shift, json.dumps({
                "assignments": res.assignments,
                "holes_to_punch": res.holes_to_punch,
                "reused": res.reused,
            }, ensure_ascii=False), res.message))


# ---------------------------------------------------------------- 解析

_ENHARMONIC = {"DB": "C#", "EB": "D#", "GB": "F#", "AB": "G#", "BB": "A#"}
_PITCH_RE = re.compile(r"^([A-G])([#B])?(-?\d{1,2})$")


def normalize_pitch(raw: str) -> str:
    """规范化音名：c4->C4，降号转等音升号（Bb3->A#3）；也接受 MIDI 音高数字。"""
    s = raw.strip().upper()
    m = _PITCH_RE.match(s)
    if m:
        letter, acc, octave = m.groups()
        base = letter + (acc or "")
        return f"{_ENHARMONIC.get(base, base)}{octave}"
    if re.fullmatch(r"\d{1,3}", s):
        return s
    raise ValueError(f"无效音名：{raw!r}（应为 C4、F#3、Bb5 或 0-127 的数字）")


def parse_groups(text: str, strip_length: int) -> list[Group]:
    """解析音符组文本：每行「拍格: 音名1 音名2 …」，拍格严格递增。"""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not 1 <= len(lines) <= MAX_GROUPS:
        raise ValueError(
            f"音符组数量须在 1～{MAX_GROUPS} 之间（当前 {len(lines)} 行）")
    groups: list[Group] = []
    prev = 0
    for ln in lines:
        m = re.match(r"^(\d+)\s*[:：]?\s*(.+)$", ln)
        if not m:
            raise ValueError(f"无法解析行：{ln!r}，格式应为「拍格: 音名1 音名2 …」")
        pos = int(m.group(1))
        tokens = [t for t in re.split(r"[\s,，、]+", m.group(2)) if t]
        if not tokens:
            raise ValueError(f"第 {pos} 格一组至少需要一个音")
        notes: list[str] = []
        for t in tokens:
            p = normalize_pitch(t)
            if p not in notes:
                notes.append(p)
        if pos <= prev:
            raise ValueError("各组拍格必须按严格递增顺序填写")
        if not 1 <= pos <= strip_length:
            raise ValueError(f"拍格 {pos} 超出纸带范围 1～{strip_length}")
        prev = pos
        groups.append(Group(pos=pos, notes=tuple(notes)))
    return groups


def parse_punches(text: str, strip_length: int) -> list[tuple[int, str]]:
    """解析打孔补记文本：每行「拍格 音名」（分隔符可为空格/冒号/逗号）。"""
    out: list[tuple[int, str]] = []
    for ln in text.splitlines():
        ln = ln.strip()
        if not ln:
            continue
        m = re.match(r"^(\d+)\s*[:：,，\s]\s*(\S+)\s*$", ln)
        if not m:
            raise ValueError(f"无法解析打孔记录行：{ln!r}，格式应为「拍格 音名」")
        pos = int(m.group(1))
        if not 1 <= pos <= strip_length:
            raise ValueError(f"打孔位置 {pos} 超出纸带范围 1～{strip_length}")
        out.append((pos, normalize_pitch(m.group(2))))
    if not out:
        raise ValueError("没有可添加的打孔记录")
    return out


def parse_meta_form(form) -> tuple[str, int, int]:
    name = (form.get("name") or "").strip() or "未命名曲目"
    try:
        strip_length = int(form.get("strip_length", ""))
        min_spacing = int(form.get("min_spacing", ""))
    except ValueError:
        raise ValueError("纸带格数与同音孔距须为整数")
    if not 1 <= strip_length <= 100000:
        raise ValueError("纸带格数须在 1～100000 之间")
    if not 1 <= min_spacing <= MAX_MIN_SPACING:
        raise ValueError(f"同音孔最小间距须在 1～{MAX_MIN_SPACING} 之间")
    return name, strip_length, min_spacing


# ---------------------------------------------------------------- 后台求解

class SolveManager:
    """单后台线程的求解调度器。

    不变量：
    - 每首曲目在 solve_jobs 中至多一行（queued/running），即同时最多一次求解；
    - queued 行的 target_version 始终是该曲最新待算版本，连续保存只覆盖版本号；
    - 同版本的重复请求（含「立即重排」）不会产生新任务。
    """

    def __init__(self, flask_app: Flask):
        self.app = flask_app
        self._wake = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def start(self):
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(
                target=self._loop, name="solve-worker", daemon=True)
            self._thread.start()

    def request_solve(self, tid: int, version: int):
        """登记 / 提升某曲目的待算版本（同版本重复调用合为一次）。"""
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO solve_jobs (tune_id, target_version, status)"
                " VALUES (?,?, 'queued')"
                " ON CONFLICT(tune_id) DO UPDATE SET"
                " target_version = MAX(excluded.target_version, solve_jobs.target_version),"
                " status = CASE WHEN solve_jobs.status = 'running'"
                " THEN solve_jobs.status ELSE 'queued' END",
                (tid, version))
            conn.commit()
        finally:
            conn.close()
        self._wake.set()

    def recover_on_startup(self):
        """重启续算：未完成（含上次中断）的最新版本重新入队。"""
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT t.id, t.version FROM tunes t"
                " WHERE EXISTS (SELECT 1 FROM groups g WHERE g.tune_id = t.id)"
                " AND NOT EXISTS ("
                "   SELECT 1 FROM solutions s"
                "   WHERE s.tune_id = t.id AND s.tune_version = t.version)"
            ).fetchall()
            for r in rows:
                conn.execute(
                    "INSERT INTO solve_jobs (tune_id, target_version, status)"
                    " VALUES (?,?, 'queued')"
                    " ON CONFLICT(tune_id) DO UPDATE SET"
                    " target_version = solve_jobs.target_version,"
                    " status = 'queued'",
                    (r["id"], r["version"]))
            conn.commit()
            pending = conn.execute(
                "SELECT COUNT(*) AS c FROM solve_jobs").fetchone()["c"]
        finally:
            conn.close()
        if pending:
            self._wake.set()
        return pending

    def wait_idle(self, tid: int | None = None, timeout: float = 10.0):
        """等待任务全部完成（测试用）。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            conn = _connect()
            try:
                if tid is None:
                    n = conn.execute(
                        "SELECT COUNT(*) AS c FROM solve_jobs").fetchone()["c"]
                else:
                    n = conn.execute(
                        "SELECT COUNT(*) AS c FROM solve_jobs WHERE tune_id=?",
                        (tid,)).fetchone()["c"]
            finally:
                conn.close()
            if n == 0:
                return True
            time.sleep(0.02)
        return False

    def _loop(self):
        while True:
            self._wake.wait(timeout=5)
            self._wake.clear()
            while True:
                job = self._claim_next()
                if job is None:
                    break
                self._run_job(job["tune_id"], job["target_version"])

    def _claim_next(self):
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT * FROM solve_jobs WHERE status='queued'"
                " ORDER BY rowid LIMIT 1").fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE solve_jobs SET status='running',"
                " attempts = attempts + 1, started_at=datetime('now')"
                " WHERE tune_id=? AND status='queued'",
                (row["tune_id"],))
            conn.commit()
            return row
        finally:
            conn.close()

    def _run_job(self, tid: int, target_version: int):
        with self.app.app_context():
            try:
                self._execute(tid, target_version)
            except Exception as exc:  # 后台任务不能让 worker 挂掉
                app.logger.exception("求解任务失败 tid=%s: %s", tid, exc)
                self._requeue_or_abandon(tid, target_version, exc)

    def _requeue_or_abandon(self, tid: int, target_version: int, exc: Exception):
        attempts = 0
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT attempts FROM solve_jobs WHERE tune_id=?", (tid,),
            ).fetchone()
            attempts = (row["attempts"] if row else 0) + 1
            if attempts >= MAX_SOLVE_ATTEMPTS:
                # 达到重试上限：落一条无解结论并移除任务，避免无限重试
                conn.execute(
                    "INSERT INTO solutions"
                    " (tune_id, tune_version, feasible, total_shift, detail, message)"
                    " VALUES (?,?,0,NULL,NULL,?)",
                    (tid, target_version,
                     f"后台求解连续 {attempts} 次失败，已停止：{exc}"))
                conn.execute("DELETE FROM solve_jobs WHERE tune_id=?", (tid,))
                app.logger.error("tid=%s 求解重试上限，已放弃", tid)
            else:
                conn.execute(
                    "UPDATE solve_jobs SET status='queued', started_at=NULL,"
                    " last_error=? WHERE tune_id=?", (str(exc), tid))
                app.logger.warning("tid=%s 第 %s 次失败，重新排队", tid, attempts)
            conn.commit()
        finally:
            conn.close()
        if attempts < MAX_SOLVE_ATTEMPTS:
            time.sleep(0.5)
            self._wake.set()

    def _execute(self, tid: int, target_version: int):
        conn = _connect()
        try:
            tune = conn.execute(
                "SELECT * FROM tunes WHERE id=?", (tid,)).fetchone()
            if tune is None:
                conn.execute("DELETE FROM solve_jobs WHERE tune_id=?", (tid,))
                conn.commit()
                return
            current_version = tune["version"]
            group_rows = conn.execute(
                "SELECT orig_pos, notes FROM groups"
                " WHERE tune_id=? ORDER BY seq", (tid,)).fetchall()

            if not group_rows:
                # 空曲谱无需排样；若之后再录入曲谱会重新入队
                conn.execute("DELETE FROM solve_jobs WHERE tune_id=?", (tid,))
                conn.commit()
                return

            groups = [Group(pos=r["orig_pos"],
                            notes=tuple(r["notes"].split())) for r in group_rows]
            punches = {(r["pos"], r["pitch"]) for r in conn.execute(
                "SELECT pos, pitch FROM punches WHERE tune_id=?", (tid,))}
            res = solve(tune["strip_length"], tune["min_spacing"],
                        groups, punches)

            # 计算期间版本又变了：本次结果不作数，直接补算最新版本
            if current_version != target_version:
                self.request_solve(tid, current_version)
                return

            detail = None
            if res.feasible:
                detail = json.dumps({
                    "assignments": res.assignments,
                    "holes_to_punch": res.holes_to_punch,
                    "reused": res.reused,
                }, ensure_ascii=False)
            conn.execute(
                "INSERT INTO solutions"
                " (tune_id, tune_version, feasible, total_shift, detail, message)"
                " VALUES (?,?,?,?,?,?)",
                (tid, target_version, 1 if res.feasible else 0,
                 res.total_shift if res.feasible else None,
                 detail, res.message))
            # 若提交结果前又有保存（版本前进），保留任务并补算最新版本
            row = conn.execute(
                "SELECT target_version FROM solve_jobs WHERE tune_id=?",
                (tid,)).fetchone()
            if row is not None and row["target_version"] != target_version:
                conn.execute(
                    "UPDATE solve_jobs SET status='queued',"
                    " started_at=NULL WHERE tune_id=?", (tid,))
            else:
                conn.execute("DELETE FROM solve_jobs WHERE tune_id=?", (tid,))
            conn.commit()
        finally:
            conn.close()


manager = SolveManager(app)


# ---------------------------------------------------------------- 数据访问

def load_tune(tid: int):
    row = get_db().execute("SELECT * FROM tunes WHERE id=?", (tid,)).fetchone()
    if row is None:
        abort(404)
    return row


def load_groups(tid: int) -> list[Group]:
    rows = get_db().execute(
        "SELECT orig_pos, notes FROM groups WHERE tune_id=? ORDER BY seq",
        (tid,)).fetchall()
    return [Group(pos=r["orig_pos"], notes=tuple(r["notes"].split()))
            for r in rows]


def bump_version(db, tid: int):
    db.execute("UPDATE tunes SET version = version + 1 WHERE id=?", (tid,))


def groups_text(tid: int) -> str:
    return "\n".join(
        f"{r['orig_pos']}: {r['notes']}" for r in get_db().execute(
            "SELECT orig_pos, notes FROM groups WHERE tune_id=? ORDER BY seq",
            (tid,)))


def latest_solution(db, tid: int):
    return db.execute(
        "SELECT * FROM solutions WHERE tune_id=? ORDER BY id DESC LIMIT 1",
        (tid,)).fetchone()


def last_feasible_solution(db, tid: int):
    return db.execute(
        "SELECT * FROM solutions WHERE tune_id=? AND feasible=1"
        " ORDER BY id DESC LIMIT 1", (tid,)).fetchone()


def serialize_state(db, tid: int, tune) -> dict:
    """排样区轮询数据：只有与当前版本相符的结论才是生效结论。"""
    job = db.execute(
        "SELECT * FROM solve_jobs WHERE tune_id=?", (tid,)).fetchone()
    latest = latest_solution(db, tid)
    last_feasible = last_feasible_solution(db, tid)

    job_status = job["status"] if job else None
    target_version = job["target_version"] if job else None
    active = bool(latest and latest["tune_version"] == tune["version"])

    data = {
        "version": tune["version"],
        "job_status": job_status,          # queued / running / null
        "target_version": target_version,
        "attempts": job["attempts"] if job else 0,
        "last_error": job["last_error"] if job else None,
        "active": active,
        "latest": None,
        "stale": None,
    }

    def sol_dict(row):
        detail = json.loads(row["detail"]) if row["detail"] else None
        return {
            "tune_version": row["tune_version"],
            "feasible": bool(row["feasible"]),
            "total_shift": row["total_shift"],
            "message": row["message"],
            "detail": detail,
            "created_at": row["created_at"],
        }

    if active:
        data["latest"] = sol_dict(latest)
        # 当前版本无解时，把更早的可行排样折叠为失效参考
        if not latest["feasible"] and last_feasible is not None \
                and last_feasible["id"] != latest["id"]:
            data["stale_old_feasible"] = sol_dict(last_feasible)
    elif latest is not None:
        # 等待期间旧待打孔收起：旧结论只作为失效参考
        data["stale"] = sol_dict(latest)
        if not latest["feasible"] and last_feasible is not None \
                and last_feasible["id"] != latest["id"]:
            data["stale_old_feasible"] = sol_dict(last_feasible)
    return data


# ---------------------------------------------------------------- 页面

@app.route("/")
def index():
    tunes = get_db().execute(
        "SELECT t.*,"
        " (SELECT COUNT(*) FROM groups g WHERE g.tune_id = t.id) AS ngroups,"
        " (SELECT COUNT(*) FROM punches p WHERE p.tune_id = t.id) AS npunches,"
        " (SELECT j.status FROM solve_jobs j WHERE j.tune_id = t.id) AS job_status"
        " FROM tunes t ORDER BY t.id DESC").fetchall()
    return render_template("index.html", tunes=tunes)


@app.route("/tunes", methods=["POST"])
def create_tune():
    try:
        name, strip_length, min_spacing = parse_meta_form(request.form)
    except ValueError as e:
        flash(str(e), "error")
        return redirect(url_for("index"))
    db = get_db()
    cur = db.execute(
        "INSERT INTO tunes (name, strip_length, min_spacing) VALUES (?,?,?)",
        (name, strip_length, min_spacing))
    db.commit()
    flash("已创建曲目，请录入音符组", "ok")
    return redirect(url_for("score_page", tid=cur.lastrowid))


def _render_work_page(tid: int, active: str):
    db = get_db()
    tune = load_tune(tid)
    punches = db.execute(
        "SELECT * FROM punches WHERE tune_id=? ORDER BY pos, pitch",
        (tid,)).fetchall()
    state = serialize_state(db, tid, tune)
    return render_template(
        f"{active}.html", tune=tune, punches=punches,
        groups_text=groups_text(tid), state=state,
        max_groups=MAX_GROUPS, max_spacing=MAX_MIN_SPACING,
        poll_ms=POLL_INTERVAL_MS)


@app.route("/tune/<int:tid>")
def tune_page(tid):
    # 旧入口保留：默认进入改谱页
    return redirect(url_for("score_page", tid=tid))


@app.route("/tune/<int:tid>/score")
def score_page(tid):
    return _render_work_page(tid, "score")


@app.route("/tune/<int:tid>/punch")
def punch_page(tid):
    return _render_work_page(tid, "punch")


@app.route("/tune/<int:tid>/state")
def tune_state(tid):
    db = get_db()
    tune = load_tune(tid)
    return jsonify(serialize_state(db, tid, tune))


@app.route("/tune/<int:tid>/meta", methods=["POST"])
def update_meta(tid):
    db = get_db()
    tune = load_tune(tid)
    try:
        name, strip_length, min_spacing = parse_meta_form(request.form)
    except ValueError as e:
        flash(str(e), "error")
        return redirect(url_for("score_page", tid=tid))
    out_of_range = db.execute(
        "SELECT (SELECT COUNT(*) FROM groups WHERE tune_id=? AND orig_pos>?)"
        "     + (SELECT COUNT(*) FROM punches WHERE tune_id=? AND pos>?) AS c",
        (tid, strip_length, tid, strip_length)).fetchone()["c"]
    if out_of_range:
        flash("新的纸带格数小于已有音符组或打孔位置，未保存", "error")
        return redirect(url_for("score_page", tid=tid))
    db.execute(
        "UPDATE tunes SET name=?, strip_length=?, min_spacing=? WHERE id=?",
        (name, strip_length, min_spacing, tid))
    bump_version(db, tid)
    version = tune["version"] + 1
    db.commit()
    manager.request_solve(tid, version)
    flash("参数已保存，已在后台重新排样", "ok")
    return redirect(url_for("score_page", tid=tid))


@app.route("/tune/<int:tid>/groups", methods=["POST"])
def save_groups(tid):
    db = get_db()
    tune = load_tune(tid)
    try:
        groups = parse_groups(request.form.get("groups_text", ""),
                              tune["strip_length"])
    except ValueError as e:
        flash(str(e), "error")
        return redirect(url_for("score_page", tid=tid))
    db.execute("DELETE FROM groups WHERE tune_id=?", (tid,))
    for seq, grp in enumerate(groups, 1):
        db.execute(
            "INSERT INTO groups (tune_id, seq, orig_pos, notes) VALUES (?,?,?,?)",
            (tid, seq, grp.pos, " ".join(grp.notes)))
    bump_version(db, tid)
    version = tune["version"] + 1
    db.commit()
    # 保存即返回；求解在后台进行，连续保存只会补算最新版本
    manager.request_solve(tid, version)
    flash("曲谱已保存，已在后台重新排样（无需等待）", "ok")
    return redirect(url_for("score_page", tid=tid))


@app.route("/tune/<int:tid>/punches", methods=["POST"])
def add_punches(tid):
    db = get_db()
    tune = load_tune(tid)
    try:
        items = parse_punches(request.form.get("punches_text", ""),
                              tune["strip_length"])
    except ValueError as e:
        flash(str(e), "error")
        return redirect(url_for("punch_page", tid=tid))
    added = 0
    for pos, pitch in items:
        cur = db.execute(
            "INSERT OR IGNORE INTO punches (tune_id, pos, pitch) VALUES (?,?,?)",
            (tid, pos, pitch))
        added += cur.rowcount
    bump_version(db, tid)
    version = tune["version"] + 1
    db.commit()
    manager.request_solve(tid, version)
    msg = f"补记 {added} 个已打孔"
    if len(items) - added:
        msg += f"（{len(items) - added} 个重复已忽略）"
    msg += "，已在后台重新排样"
    flash(msg, "ok")
    return redirect(url_for("punch_page", tid=tid))


@app.route("/tune/<int:tid>/punches/<int:pid>/delete", methods=["POST"])
def delete_punch(tid, pid):
    db = get_db()
    tune = load_tune(tid)
    db.execute("DELETE FROM punches WHERE id=? AND tune_id=?", (pid, tid))
    bump_version(db, tid)
    version = tune["version"] + 1
    db.commit()
    manager.request_solve(tid, version)
    flash("已删除该打孔记录，已在后台重新排样", "ok")
    return redirect(request.referrer or url_for("punch_page", tid=tid))


@app.route("/tune/<int:tid>/solve", methods=["POST"])
def solve_now(tid):
    db = get_db()
    tune = load_tune(tid)
    n = db.execute(
        "SELECT COUNT(*) AS c FROM groups WHERE tune_id=?", (tid,),
    ).fetchone()["c"]
    if not n:
        if request.headers.get("Accept") == "application/json":
            return jsonify(ok=False, message="尚未录入音符组，无法重排"), 400
        flash("尚未录入音符组，无法重排", "error")
        return redirect(request.referrer or url_for("score_page", tid=tid))
    # 同版本排队 / 计算中时重复点击合为一次：target_version 已等于当前版本
    manager.request_solve(tid, tune["version"])
    if request.headers.get("Accept") == "application/json":
        return jsonify(ok=True, job_status="queued",
                       target_version=tune["version"])
    flash("已提交后台重新排样", "ok")
    return redirect(request.referrer or url_for("score_page", tid=tid))


@app.route("/tune/<int:tid>/delete", methods=["POST"])
def delete_tune(tid):
    db = get_db()
    load_tune(tid)
    db.execute("DELETE FROM solve_jobs WHERE tune_id=?", (tid,))
    db.execute("DELETE FROM tunes WHERE id=?", (tid,))
    db.commit()
    flash("曲目已删除", "ok")
    return redirect(url_for("index"))


# ---------------------------------------------------------------- 启动

def startup():
    init_db(seed=os.environ.get("SEED_DEMO", "1") != "0")
    pending = manager.recover_on_startup()
    manager.start()
    return pending


if __name__ == "__main__":
    startup()
    # 单实例单线程：一个后台求解线程，配合 SQLite 持久化任务状态
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")),
            threaded=True, use_reloader=False)
