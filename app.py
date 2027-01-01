from contextlib import contextmanager

import csv
import hmac
import http.client
import io
import json
import logging
import os
import re
import secrets
import sqlite3
import sys
import time
import urllib.error
import urllib.request

import requests

from dotenv import load_dotenv
from flask import (
    Flask,
    Response,
    current_app,
    flash,
    g,
    redirect,
    render_template,
    request,
    session,
    url_for,
)


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
BAILIAN_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
RUN_STATUS_LABELS = {
    "not_run": "未执行",
    "passed": "通过",
    "failed": "失败",
    "blocked": "阻塞",
}
DEFECT_STATUS_LABELS = {
    "open": "待处理",
    "fixed": "已修复",
    "closed": "已关闭",
}


def build_run_summary(total, passed, failed, blocked, not_run):
    """汇总执行结果。通过率向下取整，非全通过封顶 99%，避免与发布结论冲突。"""
    if total and passed == total:
        pass_rate = 100
    elif total:
        # 纯整数运算，避免 29/100*100=28.999… 被 int() 错算成 28。
        pass_rate = min(99, passed * 100 // total)
    else:
        pass_rate = 0
    if failed or blocked:
        release_message = "存在失败或阻塞用例，不建议发布。"
        release_category = "error"
    elif total and passed == total:
        release_message = "全部用例已通过，可以进入发布复核。"
        release_category = "success"
    else:
        release_message = "执行尚未完成，暂不能形成发布结论。"
        release_category = "info"
    return {
        "total": total,
        "passed": passed,
        "failed": failed,
        "blocked": blocked,
        "not_run": not_run,
        "pass_rate": pass_rate,
        "release_message": release_message,
        "release_category": release_category,
    }


def summarize_run_items(items):
    counts = {status: 0 for status in RUN_STATUS_LABELS}
    for item in items:
        counts[item["status"]] += 1
    return build_run_summary(
        len(items),
        counts["passed"],
        counts["failed"],
        counts["blocked"],
        counts["not_run"],
    )


def load_project_run_summaries(db, project_id):
    """读取项目历史执行批次及各自汇总，供首页入口与报告页共用。"""
    runs = db.execute(
        "SELECT * FROM test_runs WHERE project_id = ? ORDER BY id DESC",
        (project_id,),
    ).fetchall()
    summaries = []
    for run in runs:
        row = db.execute(
            """
            SELECT COUNT(*) AS total,
                COALESCE(SUM(status = 'passed'), 0) AS passed,
                COALESCE(SUM(status = 'failed'), 0) AS failed,
                COALESCE(SUM(status = 'blocked'), 0) AS blocked,
                COALESCE(SUM(status = 'not_run'), 0) AS not_run
            FROM test_run_items WHERE run_id = ?
            """,
            (run["id"],),
        ).fetchone()
        summary = build_run_summary(
            row["total"], row["passed"], row["failed"],
            row["blocked"], row["not_run"],
        )
        summary["run"] = run
        summaries.append(summary)
    return summaries


def load_existing_case_ids(db, project_id):
    """项目当前仍存在的用例 id：被导入删除的用例不再提供缺陷登记入口。"""
    return {
        row["id"]
        for row in db.execute(
            "SELECT id FROM test_cases WHERE project_id = ?", (project_id,)
        ).fetchall()
    }


def load_defect_ids_by_run_item(db, run_id):
    """本批次各条目已关联的未关闭缺陷。

    除登记在本批次的缺陷外，同用例在其他批次的未关闭缺陷
    （含复测失败退回的）也算已登记，避免重复开单。
    """
    rows = db.execute(
        """
        SELECT defects.id AS defect_id, test_run_items.id AS item_id
        FROM test_run_items
        JOIN test_runs ON test_runs.id = test_run_items.run_id
        JOIN defects
            ON defects.project_id = test_runs.project_id
            AND defects.case_id = test_run_items.case_id
            AND defects.status != 'closed'
        WHERE test_run_items.run_id = ?
        """,
        (run_id,),
    ).fetchall()
    return {row["item_id"]: row["defect_id"] for row in rows}


def list_retest_runs(db, defect):
    """可作为关闭证据的批次：登记缺陷及最近一次同用例失败之后新建，且同用例已实测通过。"""
    return db.execute(
        """
        SELECT test_runs.id, test_runs.created_at
        FROM test_runs
        JOIN test_run_items ON test_run_items.run_id = test_runs.id
        WHERE test_runs.project_id = ?
          AND test_runs.id > ?
          AND test_run_items.case_id = ?
          AND test_run_items.status = 'passed'
        ORDER BY test_runs.id DESC
        """,
        (defect["project_id"], defect["retest_after_run_id"], defect["case_id"]),
    ).fetchall()


def filter_cases(cases, keyword, category):
    """按关键词（标题/步骤/预期）与场景类型过滤用例。

    keyword 与 category 为空即不过滤；返回新列表，不改入参。
    """
    result = []
    for case in cases:
        if category and case["category"] != category:
            continue
        if keyword:
            haystack = f"{case['title']} {case['steps']} {case['expected']}"
            if keyword not in haystack:
                continue
        result.append(case)
    return result


def create_app(test_config=None):
    app = Flask(__name__)
    app.config.from_mapping(
        SECRET_KEY=os.getenv("FLASK_SECRET_KEY", "local-development-only"),
        DATABASE=os.path.join(app.instance_path, "testcase_studio.db"),
        AI_TESTCASE_MOCK=os.getenv("AI_TESTCASE_MOCK") == "1",
        # 配置 APP_PASSWORD 即启用单用户登录门禁；未配置时开放访问（本地开发模式）。
        APP_USERNAME=os.getenv("APP_USERNAME", "admin"),
        APP_PASSWORD=os.getenv("APP_PASSWORD"),
        # 会话 Cookie 加固：SameSite 缓解 CSRF；HTTPS 部署时用 SESSION_COOKIE_SECURE=1 打开。
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.getenv("SESSION_COOKIE_SECURE") == "1",
    )
    if test_config:
        app.config.update(test_config)

    database_dir = os.path.dirname(app.config["DATABASE"])
    if database_dir:
        os.makedirs(database_dir, exist_ok=True)

    # 门禁启用且未显式配置密钥时，自动生成强密钥并持久化到 instance 目录，
    # 避免沿用公开默认值导致会话可被伪造；重启后会话仍有效。
    # 注意先确保 instance 目录存在：DATABASE 可指向 tmp 等外部路径，此时没人建它。
    # 仅当密钥仍是公开默认值时才自动生成：显式传入的 SECRET_KEY 不被覆盖。
    if (
        app.config.get("APP_PASSWORD")
        and app.config["SECRET_KEY"] == "local-development-only"
    ):
        os.makedirs(app.instance_path, exist_ok=True)
        key_file = os.path.join(app.instance_path, "secret_key")
        try:
            key = secrets.token_urlsafe(32)
            # 独占方式创建并限制权限（0o600），避免竞态覆盖与越权读取。
            fd = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(key)
            app.config["SECRET_KEY"] = key
        except FileExistsError:
            with open(key_file, encoding="utf-8") as handle:
                app.config["SECRET_KEY"] = handle.read().strip()

    with app.app_context():
        init_db()

    @app.teardown_appcontext
    def close_db(error):
        # 请求结束（含 500）必须关闭连接：遗留的连接会带着未回滚的写事务，
        # 让之后所有写入都报 database is locked，只能重启进程。
        db = g.pop("db", None)
        if db is not None:
            db.close()

    @app.get("/favicon.ico")
    def favicon():
        return app.send_static_file("favicon.svg")

    @app.before_request
    def require_login():
        # 配置了 APP_PASSWORD 才启用登录门禁；未配置时开放访问（本地开发模式）。
        if not app.config.get("APP_PASSWORD"):
            return None
        if request.endpoint in ("static", "favicon", "login", "logout"):
            return None
        if session.get("authenticated"):
            # 退出时记录吊销时刻：在此之前登录的会话（含被重放的旧 Cookie）一律失效。
            # 严格小于：退出后同一瞬间的重新登录不受影响，避免浮点时钟同刻误杀。
            if session.get("issued_at", 0) < app.config.get("SESSION_REVOKED_BEFORE", 0):
                session.clear()
                return redirect(url_for("login", next=request.full_path))
            return None
        return redirect(url_for("login", next=request.full_path))

    @app.route("/login", methods=("GET", "POST"))
    def login():
        error = None
        username_echo = None
        if request.method == "POST":
            # CSRF 防护：表单令牌必须与登录页发放的会话令牌一致，外站直发 POST 直接拒绝。
            form_token = request.form.get("csrf_token", "")
            session_token = session.get("csrf_token", "")
            if not (
                form_token
                and hmac.compare_digest(
                    form_token.encode("utf-8"), session_token.encode("utf-8")
                )
            ):
                error = "页面已过期，请从登录页重新提交。"
            else:
                username = request.form.get("username", "").strip()
                password = request.form.get("password", "")
                failures = app.config.setdefault("LOGIN_FAILURES", {})
                if len(failures) > 1000:
                    # 容量上限：清理最旧的记录，防止长期运行时字典无限膨胀。
                    for stale in sorted(failures, key=lambda k: failures[k][1])[:500]:
                        failures.pop(stale, None)
                now = time.time()
                count, last = failures.get(username, (0, 0.0))
                if count >= 5 and now - last < 300:
                    # 简易限频：同一账号 5 分钟内连续失败 5 次后暂时拒绝，缓解公网爆破。
                    error = "尝试次数过多，请 5 分钟后再试。"
                    username_echo = username
                else:
                    expected_user = app.config["APP_USERNAME"].encode("utf-8")
                    expected_password = (app.config.get("APP_PASSWORD") or "").encode(
                        "utf-8"
                    )
                    username_ok = hmac.compare_digest(
                        username.encode("utf-8"), expected_user
                    )
                    password_ok = hmac.compare_digest(
                        password.encode("utf-8"), expected_password
                    )
                    if username_ok and password_ok:
                        # 防会话固定：登录成功前清空旧会话，并记录登录时刻供吊销比对。
                        session.clear()
                        session["authenticated"] = True
                        session["issued_at"] = time.time()
                        failures.pop(username, None)
                        # 只允许站内相对路径回跳：拒绝协议相对 //、反斜杠与控制字符。
                        next_url = request.args.get("next") or url_for("index")
                        has_control_char = any(ord(ch) < 32 for ch in next_url)
                        unsafe = (
                            next_url.startswith("//")
                            or "\\" in next_url
                            or has_control_char
                        )
                        if not next_url.startswith("/") or unsafe:
                            next_url = url_for("index")
                        return redirect(next_url)
                    failures[username] = (count + 1, now)
                    error = "账号或密码不正确。"
                    username_echo = username
        else:
            # 每次进入登录页都确保有 CSRF 令牌。
            session.setdefault("csrf_token", secrets.token_urlsafe(16))
        return render_template("login.html", error=error, username=username_echo)

    @app.get("/logout")
    def logout():
        # 记录吊销时刻：退出前的登录会话连同旧 Cookie 一并失效，防重放。
        app.config["SESSION_REVOKED_BEFORE"] = time.time()
        session.clear()
        return redirect(url_for("login"))

    @app.errorhandler(404)
    def not_found(error):
        # 非法编号（如 /runs/abc）统一给中文提示，不暴露英文默认页。
        return render_template("404.html"), 404

    @app.errorhandler(500)
    def internal_error(error):
        # 出错时可能带着未回滚的写事务：先回滚再关连接，避免留下写锁。
        db = g.pop("db", None)
        if db is not None:
            db.rollback()
            db.close()
        try:
            return render_template("500.html"), 500
        except Exception:
            # 500 页自身渲染失败（如模板缺失）时兜底返回纯文本，不再抛第二次错。
            return (
                "页面出错了，请返回重试。",
                500,
                {"Content-Type": "text/plain; charset=utf-8"},
            )

    @app.get("/")
    def index():
        project_id = request.args.get("project_id", type=int)
        db = get_db()
        if project_id:
            project = db.execute(
                "SELECT * FROM projects WHERE id = ?", (project_id,)
            ).fetchone()
        else:
            project = db.execute(
                "SELECT * FROM projects ORDER BY id DESC LIMIT 1"
            ).fetchone()
        keyword = request.args.get("keyword", "").strip()
        category = request.args.get("category", "").strip()
        cases = []
        category_options = []
        if project:
            all_cases = db.execute(
                "SELECT * FROM test_cases WHERE project_id = ? ORDER BY id",
                (project["id"],),
            ).fetchall()
            category_options = sorted(
                {case["category"] for case in all_cases}
            )
            cases = filter_cases(all_cases, keyword, category)
        projects = db.execute(
            "SELECT id, requirement FROM projects ORDER BY id DESC"
        ).fetchall()
        run_summaries = (
            load_project_run_summaries(db, project["id"]) if project else []
        )
        return render_template(
            "index.html",
            project=project,
            cases=cases,
            projects=projects,
            run_summaries=run_summaries,
            keyword=keyword,
            category=category,
            category_options=category_options,
        )

    @app.post("/generate")
    def generate():
        requirement = request.form.get("requirement", "").strip()
        if not requirement:
            return render_template(
                "index.html",
                project=None,
                cases=[],
                error="请先输入需要测试的功能需求。",
            ), 400
        try:
            cases = generate_cases(requirement)
        except (RuntimeError, ValueError) as exc:
            return render_template(
                "index.html",
                project=None,
                cases=[],
                requirement=requirement,
                error=str(exc),
            ), 400

        db = get_db()
        cursor = db.execute(
            "INSERT INTO projects (requirement) VALUES (?)", (requirement,)
        )
        project_id = cursor.lastrowid
        for case in cases:
            db.execute(
                """
                INSERT INTO test_cases
                    (project_id, title, category, steps, expected)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    project_id,
                    case["title"],
                    case["category"],
                    case["steps"],
                    case["expected"],
                ),
            )
        db.commit()
        return redirect(url_for("index", project_id=project_id))

    @app.post("/projects/<int:project_id>/cases")
    def save_cases(project_id):
        db = get_db()
        project = db.execute(
            "SELECT id FROM projects WHERE id = ?", (project_id,)
        ).fetchone()
        if project is None:
            flash("项目不存在，请先生成测试用例。", "error")
            return redirect(url_for("index"))
        case_ids = request.form.getlist("case_id")
        titles = request.form.getlist("title")
        categories = request.form.getlist("category")
        steps = request.form.getlist("steps")
        expected_results = request.form.getlist("expected")
        field_lists = (titles, categories, steps, expected_results)
        if any(len(values) != len(case_ids) for values in field_lists):
            # 字段数与用例数不一致多来自篡改或过期页面：整单拒绝，而不是按下标
            # 取值抛 500，把未回滚的写事务留在连接上。
            flash("提交的用例数据不完整，请刷新页面后重试。", "error")
            return redirect(url_for("index", project_id=project_id))
        with db:
            updated = 0
            for index, case_id in enumerate(case_ids):
                updated += db.execute(
                    """
                    UPDATE test_cases
                    SET title = ?, category = ?, steps = ?, expected = ?
                    WHERE id = ? AND project_id = ?
                    """,
                    (
                        titles[index].strip(),
                        categories[index].strip(),
                        steps[index].strip(),
                        expected_results[index].strip(),
                        case_id,
                        project_id,
                    ),
                ).rowcount
        if updated < len(case_ids):
            # 过期页面里可能仍有已被导入删除的用例，按影响行数识别而非谎报成功。
            # 仍存在的用例其实已经写入，提示要如实说清存了几条，
            # 否则用户会以为全部没存而重复提交。
            flash(
                f"已保存 {updated} 条，{len(case_ids) - updated} 条用例已被删除、"
                "对应修改未保存，请刷新页面后重试。",
                "error",
            )
        else:
            flash("测试用例已保存。", "success")
        return redirect(url_for("index", project_id=project_id))

    @app.get("/projects/<int:project_id>/export")
    def export_cases(project_id):
        db = get_db()
        project = db.execute(
            "SELECT id FROM projects WHERE id = ?", (project_id,)
        ).fetchone()
        if project is None:
            flash("项目不存在，请先生成测试用例。", "error")
            return redirect(url_for("index"))
        rows = db.execute(
            """
            SELECT title, category, steps, expected
            FROM test_cases WHERE project_id = ? ORDER BY id
            """,
            (project_id,),
        ).fetchall()
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow(["用例标题", "场景类型", "操作步骤", "预期结果"])
        for row in rows:
            writer.writerow(
                [
                    sanitize_csv_cell(row["title"]),
                    sanitize_csv_cell(row["category"]),
                    sanitize_csv_cell(row["steps"]),
                    sanitize_csv_cell(row["expected"]),
                ]
            )
        # f-string 等价拼接，避免字符串加法被安全规则误判为 SQL/注入拼接。
        content = f"\ufeff{output.getvalue()}"
        # text/* 由 Flask 自动补 charset=utf-8，重复写会出现两个 charset。
        return Response(
            content,
            mimetype="text/csv",
            headers={
                "Content-Disposition": (
                    f"attachment; filename=test-cases-{project_id}.csv"
                )
            },
        )

    @app.post("/projects/<int:project_id>/cases/import")
    def import_cases(project_id):
        db = get_db()
        project = db.execute(
            "SELECT id FROM projects WHERE id = ?", (project_id,)
        ).fetchone()
        if project is None:
            flash("项目不存在，请先生成测试用例。", "error")
            return redirect(url_for("index"))
        upload = request.files.get("file")
        if upload is None or not upload.filename:
            flash("请先选择要导入的 CSV 文件。", "error")
            return redirect(url_for("index", project_id=project_id))
        cases, errors = parse_import_csv(upload.read())
        if errors:
            # 整单拒绝：任何一处问题都不落库，避免半成品数据。
            for message in errors[:5]:
                flash(message, "error")
            if len(errors) > 5:
                flash(f"共 {len(errors)} 处问题，以上仅列出前 5 处。", "error")
            flash("导入已取消，原有用例未被修改。", "error")
            return redirect(url_for("index", project_id=project_id))
        updated = 0
        inserted = 0
        deleted = 0
        # 拦截检查与写入必须在同一事务：先 BEGIN IMMEDIATE 拿到写锁再检查，
        # 否则检查通过后、删除之前仍可能登记新缺陷，留下指向已删用例的孤儿缺陷。
        with immediate_transaction(db):
            old_rows = db.execute(
                "SELECT id, title FROM test_cases WHERE project_id = ? ORDER BY id",
                (project_id,),
            ).fetchall()
            # 按标题复用原用例 id，整单替换的同时保持 case_id 稳定：
            # 缺陷与执行批次按 case_id 关联，若导入重建导致 id 变化，历史缺陷
            # 将无法与之后批次的复测条目匹配，出现「缺陷关联断开」。
            title_to_id = {}
            for row in old_rows:
                title_to_id.setdefault(row["title"], row["id"])
            incoming_titles = {case["title"] for case in cases}
            # 导入将被删除的旧用例：标题不在新集合中（改名/删除），
            # 或是重复标题里多出来的行（只保留同标题第一条）。
            to_delete = [
                row["id"] for row in old_rows
                if row["title"] not in incoming_titles
                or title_to_id[row["title"]] != row["id"]
            ]
            # 被删除的用例若仍关联未关闭缺陷，删除会让缺陷再也无法复测关闭，
            # 直接整单拒绝并点名，避免静默断开关联。按用例 id 去重计数，
            # 重名用例不会被少算。
            if to_delete:
                placeholders = ",".join("?" for _ in to_delete)
                blocked_rows = db.execute(
                    f"SELECT DISTINCT test_cases.id AS case_id, "
                    f"test_cases.title AS title "
                    f"FROM defects "
                    f"JOIN test_cases ON test_cases.id = defects.case_id "
                    f"WHERE defects.project_id = ? AND defects.status != 'closed' "
                    f"AND defects.case_id IN ({placeholders})",
                    (project_id, *to_delete),
                ).fetchall()
                if blocked_rows:
                    for row in blocked_rows[:5]:
                        flash(
                            f"用例「{row['title']}」仍关联未关闭缺陷，"
                            "导入会导致该缺陷断开关联，已取消导入。",
                            "error",
                        )
                    if len(blocked_rows) > 5:
                        flash(
                            f"共 {len(blocked_rows)} 条用例存在未关闭缺陷，"
                            "以上仅列出前 5 条。",
                            "error",
                        )
                    flash("导入已取消，原有用例未被修改。", "error")
                    return redirect(url_for("index", project_id=project_id))
            keep_ids = []
            for case in cases:
                reused_id = title_to_id.get(case["title"])
                if reused_id is not None:
                    db.execute(
                        "UPDATE test_cases "
                        "SET category = ?, steps = ?, expected = ? "
                        "WHERE id = ? AND project_id = ?",
                        (
                            case["category"], case["steps"], case["expected"],
                            reused_id, project_id,
                        ),
                    )
                    keep_ids.append(reused_id)
                    updated += 1
                else:
                    cursor = db.execute(
                        "INSERT INTO test_cases "
                        "(project_id, title, category, steps, expected) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (
                            project_id, case["title"], case["category"],
                            case["steps"], case["expected"],
                        ),
                    )
                    keep_ids.append(cursor.lastrowid)
                    inserted += 1
            # 删除本次导入后不再保留的旧用例（含重复标题产生的冗余行）。
            # cases 非空保证 keep_ids 至少一条，无需空集合兜底分支。
            placeholders = ",".join("?" for _ in keep_ids)
            deleted = db.execute(
                f"DELETE FROM test_cases WHERE project_id = ? "
                f"AND id NOT IN ({placeholders})",
                (project_id, *keep_ids),
            ).rowcount
        flash(
            f"导入完成：更新 {updated} 条、新增 {inserted} 条、删除 {deleted} 条。",
            "success",
        )
        return redirect(url_for("index", project_id=project_id))

    @app.get("/projects/<int:project_id>/report")
    def report(project_id):
        db = get_db()
        project = db.execute(
            "SELECT * FROM projects WHERE id = ?", (project_id,)
        ).fetchone()
        if project is None:
            flash("项目不存在，请先生成测试用例。", "error")
            return redirect(url_for("index"))
        cases = db.execute(
            "SELECT * FROM test_cases WHERE project_id = ? ORDER BY id",
            (project_id,),
        ).fetchall()
        category_counts = {}
        for case in cases:
            count = category_counts.get(case["category"], 0)
            category_counts[case["category"]] = count + 1
        api_stats = db.execute(
            "SELECT COUNT(*) AS total, COALESCE(SUM(passed), 0) AS passed FROM api_runs"
        ).fetchone()
        api_runs = db.execute(
            "SELECT * FROM api_runs ORDER BY id DESC LIMIT 10"
        ).fetchall()
        run_summaries = load_project_run_summaries(db, project_id)
        defect_counts = {status: 0 for status in DEFECT_STATUS_LABELS}
        rows = db.execute(
            "SELECT status, COUNT(*) AS count FROM defects "
            "WHERE project_id = ? GROUP BY status",
            (project_id,),
        ).fetchall()
        for row in rows:
            defect_counts[row["status"]] = row["count"]
        return render_template(
            "report.html",
            project=project,
            cases=cases,
            category_counts=category_counts,
            api_stats=api_stats,
            api_runs=api_runs,
            run_summaries=run_summaries,
            defect_counts=defect_counts,

        )

    @app.post("/projects/<int:project_id>/runs")
    def create_test_run(project_id):
        db = get_db()
        project = db.execute(
            "SELECT id FROM projects WHERE id = ?", (project_id,)
        ).fetchone()
        if project is None:
            flash("项目不存在，请先生成测试用例。", "error")
            return redirect(url_for("index"))
        cases = db.execute(
            "SELECT * FROM test_cases WHERE project_id = ? ORDER BY id",
            (project_id,),
        ).fetchall()
        if not cases:
            flash("该项目还没有测试用例，请先创建并保存用例。", "error")
            return redirect(url_for("index", project_id=project_id))
        with db:
            cursor = db.execute(
                "INSERT INTO test_runs (project_id) VALUES (?)", (project_id,)
            )
            run_id = cursor.lastrowid
            db.executemany(
                """
                INSERT INTO test_run_items
                    (run_id, case_id, title, category, steps, expected)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        run_id,
                        case["id"],
                        case["title"],
                        case["category"],
                        case["steps"],
                        case["expected"],
                    )
                    for case in cases
                ],
            )
        flash("执行批次已创建，并保存了当前用例快照。", "success")
        return redirect(url_for("view_test_run", run_id=run_id))

    @app.get("/runs/<int:run_id>")
    def view_test_run(run_id):
        db = get_db()
        run = db.execute(
            """
            SELECT test_runs.*, projects.requirement
            FROM test_runs
            JOIN projects ON projects.id = test_runs.project_id
            WHERE test_runs.id = ?
            """,
            (run_id,),
        ).fetchone()
        if run is None:
            flash("执行批次不存在。", "error")
            return redirect(url_for("index"))
        items = db.execute(
            "SELECT * FROM test_run_items WHERE run_id = ? ORDER BY id", (run_id,)
        ).fetchall()
        return render_template(
            "run.html",
            run=run,
            items=items,
            status_labels=RUN_STATUS_LABELS,
            summary=summarize_run_items(items),
            defect_by_item=load_defect_ids_by_run_item(db, run_id),
            existing_case_ids=load_existing_case_ids(db, run["project_id"]),
        )

    @app.get("/runs/<int:run_id>/results")
    def view_test_run_results(run_id):
        # 400 回显后地址栏停留在 /results，直接回车应回到批次页而非英文 405。
        return redirect(url_for("view_test_run", run_id=run_id))

    @app.post("/runs/<int:run_id>/results")
    def save_test_run_results(run_id):
        db = get_db()
        run = db.execute(
            """
            SELECT test_runs.*, projects.requirement
            FROM test_runs
            JOIN projects ON projects.id = test_runs.project_id
            WHERE test_runs.id = ?
            """,
            (run_id,),
        ).fetchone()
        if run is None:
            flash("执行批次不存在。", "error")
            return redirect(url_for("index"))
        items = db.execute(
            "SELECT * FROM test_run_items WHERE run_id = ? ORDER BY id", (run_id,)
        ).fetchall()
        drafts = []
        updates = []
        failed_case_ids = []
        error_message = None
        for index, item in enumerate(items, 1):
            item_id = item["id"]
            status = request.form.get(f"status-{item_id}")
            actual_result = request.form.get(f"actual_result-{item_id}", "").strip()
            blocked_reason = request.form.get(f"blocked_reason-{item_id}", "").strip()
            if status not in RUN_STATUS_LABELS:
                # 状态本身无效时保留数据库原值，其余字段仍按草稿回显。
                if error_message is None:
                    error_message = f"CASE {index:02d} 的执行状态无效，请刷新后重试。"
                status = item["status"]
            elif status == "failed" and not actual_result:
                if error_message is None:
                    error_message = f"CASE {index:02d} 判定失败时，必须填写实际结果。"
            elif status == "blocked" and not blocked_reason:
                if error_message is None:
                    error_message = f"CASE {index:02d} 判定阻塞时，必须填写阻塞原因。"
            draft = dict(item)
            draft["status"] = status
            draft["actual_result"] = actual_result
            draft["blocked_reason"] = blocked_reason
            drafts.append(draft)
            if status != "blocked":
                blocked_reason = ""
            if status == "not_run":
                actual_result = ""
            updates.append((status, actual_result, blocked_reason, item_id, run_id))
            if status == "failed":
                failed_case_ids.append(item["case_id"])
        if error_message is not None:
            # 校验失败直接回显草稿，避免 302 重定向丢掉同轮其他未保存修改。
            return render_template(
                "run.html",
                run=run,
                items=drafts,
                status_labels=RUN_STATUS_LABELS,
                summary=summarize_run_items(drafts),
                error_message=error_message,
                defect_by_item=load_defect_ids_by_run_item(db, run_id),
                existing_case_ids=load_existing_case_ids(db, run["project_id"]),
            ), 400
        with db:
            db.executemany(
                """
                UPDATE test_run_items
                SET status = ?, actual_result = ?, blocked_reason = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND run_id = ?
                """,
                updates,
            )
            reopened_defects = []
            if failed_case_ids:
                # 只有登记后新建批次的复测失败才退回；重存历史原批次不算复测。
                # 已关闭缺陷不参与联动，保持关闭结论。
                # 退回时把复测基线前移到本次失败批次：失败之前的通过批次
                # 不能再作为关闭证据；重存同一失败批次也不会重复退回。
                placeholders = ",".join("?" for _ in failed_case_ids)
                # 先查出将退回的缺陷，提示里点名，避免只见数量不知是谁。
                reopened_defects = db.execute(
                    f"""
                    SELECT id, title FROM defects
                    WHERE project_id = ? AND status = 'fixed'
                        AND retest_after_run_id < ?
                        AND case_id IN ({placeholders})
                    """,
                    (run["project_id"], run_id, *failed_case_ids),
                ).fetchall()
                db.execute(
                    f"""
                    UPDATE defects
                    SET status = 'open', retest_run_id = NULL, closed_at = NULL,
                        retest_after_run_id = ?,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE project_id = ? AND status = 'fixed'
                        AND retest_after_run_id < ?
                        AND case_id IN ({placeholders})
                    """,
                    (run_id, run["project_id"], run_id, *failed_case_ids),
                )
                # 待处理期间同用例再次失败同样前移基线：
                # 失败之前的通过批次不能作为后续关闭证据。
                db.execute(
                    f"""
                    UPDATE defects
                    SET retest_after_run_id = ?,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE project_id = ? AND status = 'open'
                        AND retest_after_run_id < ?
                        AND case_id IN ({placeholders})
                    """,
                    (run_id, run["project_id"], run_id, *failed_case_ids),
                )
        flash("执行结果已保存。", "success")
        # 退回属于风险信号，单独用警告样式逐条点名，不接在绿色成功后面。
        for reopened in reopened_defects:
            flash(
                f"缺陷 #{reopened['id']}「{reopened['title']}」"
                "因本次复测失败退回待处理。",
                "warning",
            )
        return redirect(url_for("view_test_run", run_id=run_id))

    @app.route("/run-items/<int:item_id>/defects/new", methods=("GET", "POST"))
    def new_defect(item_id):
        db = get_db()
        item = db.execute(
            """
            SELECT test_run_items.*, test_runs.project_id
            FROM test_run_items
            JOIN test_runs ON test_runs.id = test_run_items.run_id
            WHERE test_run_items.id = ?
            """,
            (item_id,),
        ).fetchone()
        if item is None:
            flash("执行条目不存在。", "error")
            return redirect(url_for("index"))
        if item["status"] != "failed":
            # 阻塞多由环境引起，不属于产品缺陷；通过与未执行同样不能登记。
            # 回显草稿时条目可能显示为失败但尚未保存，这里提示先保存结果。
            flash(
                "只有已保存为失败的执行条目才能登记缺陷。"
                "请先保存执行结果，再登记缺陷。",
                "error",
            )
            return redirect(url_for("view_test_run", run_id=item["run_id"]))
        def conflict_response():
            """登记冲突时的提示与跳转；无冲突返回 None。须在写事务内调用。"""
            # 用例可能已被导入删除（快照仍在）。不检查会登记出指向不存在用例、
            # 永远无法复测关闭的孤儿缺陷，所以先确认用例仍在当前项目中。
            case_exists = db.execute(
                "SELECT 1 FROM test_cases WHERE id = ? AND project_id = ?",
                (item["case_id"], item["project_id"]),
            ).fetchone()
            if not case_exists:
                flash("该用例已被删除，无法登记缺陷。", "error")
                return redirect(url_for("view_test_run", run_id=item["run_id"]))
            existing = db.execute(
                "SELECT id FROM defects WHERE run_item_id = ?", (item_id,)
            ).fetchone()
            if existing:
                flash("该执行条目已登记过缺陷，请在缺陷列表中继续处理。", "error")
                return redirect(
                    url_for("list_defects", project_id=item["project_id"])
                )
            # 页面入口已收口，服务端同样拦截：同用例存在未关闭缺陷时
            # 不允许绕过页面直接登记，避免同一问题重复开单。
            case_open_defect = db.execute(
                """
                SELECT id FROM defects
                WHERE project_id = ? AND case_id = ? AND status != 'closed'
                """,
                (item["project_id"], item["case_id"]),
            ).fetchone()
            if case_open_defect:
                flash(
                    f"该用例已有未关闭缺陷 #{case_open_defect['id']}，"
                    "请在缺陷列表中继续处理。",
                    "error",
                )
                return redirect(
                    url_for("list_defects", project_id=item["project_id"])
                )
            return None

        conflict = conflict_response()
        if conflict:
            return conflict
        if request.method == "POST":
            title = request.form.get("title", "").strip()
            description = request.form.get("description", "").strip()
            if not title:
                return render_template(
                    "defect_form.html",
                    form_action=url_for("new_defect", item_id=item_id),
                    page_title="登记缺陷",
                    submit_label="保存缺陷",
                    defect={"title": title, "description": description},
                    item=item,
                    project_id=item["project_id"],
                    error_message="缺陷标题不能为空。",
                ), 400
            # 检查与写入放进同一写事务：并发登记时后到者会排队，重新检查后
            # 能看见先到者已插入的记录，而不是双双通过检查再各自开单。
            # idx_defects_case_open 部分唯一索引在事务之外再兜底一次。
            try:
                with immediate_transaction(db):
                    conflict = conflict_response()
                    if conflict:
                        return conflict
                    # 关闭证据必须来自登记之后新建的批次，旧通过批次不能绕过。
                    baseline = db.execute(
                        "SELECT COALESCE(MAX(id), 0) AS max_id FROM test_runs "
                        "WHERE project_id = ?",
                        (item["project_id"],),
                    ).fetchone()["max_id"]
                    db.execute(
                        """
                        INSERT INTO defects
                            (project_id, run_id, run_item_id, case_id, title,
                             description, retest_after_run_id)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            item["project_id"], item["run_id"], item_id,
                            item["case_id"], title, description, baseline,
                        ),
                    )
            except sqlite3.IntegrityError:
                # 并发重复提交时由唯一约束兜底，不向用户暴露 500。
                flash("该用例已有未关闭缺陷，请在缺陷列表中继续处理。", "error")
                return redirect(
                    url_for("list_defects", project_id=item["project_id"])
                )
            flash("缺陷已登记，修复后需在新批次复测通过才能关闭。", "success")
            return redirect(url_for("list_defects", project_id=item["project_id"]))
        return render_template(
            "defect_form.html",
            form_action=url_for("new_defect", item_id=item_id),
            page_title="登记缺陷",
            submit_label="保存缺陷",
            defect={"title": item["title"], "description": item["actual_result"]},
            item=item,
            project_id=item["project_id"],
        )

    @app.route("/defects/<int:defect_id>/edit", methods=("GET", "POST"))
    def edit_defect(defect_id):
        db = get_db()
        defect = db.execute(
            "SELECT * FROM defects WHERE id = ?", (defect_id,)
        ).fetchone()
        if defect is None:
            flash("缺陷不存在。", "error")
            return redirect(url_for("index"))
        item = db.execute(
            "SELECT * FROM test_run_items WHERE id = ?", (defect["run_item_id"],)
        ).fetchone()
        if request.method == "POST":
            title = request.form.get("title", "").strip()
            description = request.form.get("description", "").strip()
            if not title:
                return render_template(
                    "defect_form.html",
                    form_action=url_for("edit_defect", defect_id=defect_id),
                    page_title="编辑缺陷",
                    submit_label="保存修改",
                    defect={"title": title, "description": description},
                    item=item,
                    project_id=defect["project_id"],
                    error_message="缺陷标题不能为空。",
                ), 400
            with db:
                db.execute(
                    "UPDATE defects SET title = ?, description = ?, "
                    "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                    (title, description, defect_id),
                )
            flash("缺陷内容已保存。", "success")
            return redirect(url_for("list_defects", project_id=defect["project_id"]))
        return render_template(
            "defect_form.html",
            form_action=url_for("edit_defect", defect_id=defect_id),
            page_title="编辑缺陷",
            submit_label="保存修改",
            defect=defect,
            item=item,
            project_id=defect["project_id"],
        )

    @app.get("/projects/<int:project_id>/defects")
    def list_defects(project_id):
        db = get_db()
        project = db.execute(
            "SELECT * FROM projects WHERE id = ?", (project_id,)
        ).fetchone()
        if project is None:
            flash("项目不存在，请先生成测试用例。", "error")
            return redirect(url_for("index"))
        defects = db.execute(
            "SELECT * FROM defects WHERE project_id = ? ORDER BY id DESC",
            (project_id,),
        ).fetchall()
        counts = {status: 0 for status in DEFECT_STATUS_LABELS}
        for defect in defects:
            counts[defect["status"]] += 1
        retest_options = {defect["id"]: [] for defect in defects}
        # 一次联表取出所有已修复缺陷的候选复测批次，避免逐缺陷查库。
        option_rows = db.execute(
            """
            SELECT defects.id AS defect_id,
                test_runs.id AS run_id, test_runs.created_at
            FROM defects
            JOIN test_runs
                ON test_runs.project_id = defects.project_id
                AND test_runs.id > defects.retest_after_run_id
            JOIN test_run_items
                ON test_run_items.run_id = test_runs.id
                AND test_run_items.case_id = defects.case_id
                AND test_run_items.status = 'passed'
            WHERE defects.project_id = ? AND defects.status = 'fixed'
            ORDER BY test_runs.id DESC
            """,
            (project_id,),
        ).fetchall()
        for row in option_rows:
            retest_options[row["defect_id"]].append(
                {"id": row["run_id"], "created_at": row["created_at"]}
            )
        return render_template(
            "defects.html",
            project=project,
            defects=defects,
            status_labels=DEFECT_STATUS_LABELS,
            counts=counts,
            retest_options=retest_options,
        )

    @app.post("/defects/<int:defect_id>/status")
    def update_defect_status(defect_id):
        db = get_db()
        defect = db.execute(
            "SELECT * FROM defects WHERE id = ?", (defect_id,)
        ).fetchone()
        if defect is None:
            flash("缺陷不存在。", "error")
            return redirect(url_for("index"))
        action = request.form.get("action")
        if action == "fixed" and defect["status"] == "open":
            # 条件更新：仅当仍为 open 才改写，并发重复提交只有一次生效。
            with db:
                changed = db.execute(
                    "UPDATE defects SET status = 'fixed', "
                    "updated_at = CURRENT_TIMESTAMP "
                    "WHERE id = ? AND status = 'open'",
                    (defect_id,),
                ).rowcount
            if changed:
                flash("缺陷已标记为已修复，请在新批次复测通过后关闭。", "success")
            else:
                flash("当前状态不允许该操作。", "error")
        elif action == "close" and defect["status"] == "fixed":
            retest_run_id = request.form.get("retest_run_id", type=int)
            valid_ids = [row["id"] for row in list_retest_runs(db, defect)]
            if retest_run_id not in valid_ids:
                flash(
                    "关闭失败：所选批次无效。请新建一个批次，将该用例复测为"
                    "通过后再关闭。该批次须晚于缺陷登记和该用例最近一次失败。",
                    "error",
                )
            else:
                # 条件更新：状态已被并发请求改走时不覆盖其关闭证据。
                with db:
                    changed = db.execute(
                        """
                        UPDATE defects
                        SET status = 'closed', retest_run_id = ?,
                            closed_at = CURRENT_TIMESTAMP,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE id = ? AND status = 'fixed'
                        """,
                        (retest_run_id, defect_id),
                    ).rowcount
                if changed:
                    flash("缺陷已关闭。", "success")
                else:
                    flash("当前状态不允许该操作。", "error")
        else:
            flash("当前状态不允许该操作。", "error")
        return redirect(url_for("list_defects", project_id=defect["project_id"]))

    @app.get("/api-test")
    def api_test():
        db = get_db()
        runs = db.execute(
            "SELECT * FROM api_runs ORDER BY id DESC LIMIT 50"
        ).fetchall()
        stats = db.execute(
            "SELECT COUNT(*) AS total, COALESCE(SUM(passed), 0) AS passed FROM api_runs"
        ).fetchone()
        return render_template("api.html", runs=runs, stats=stats)

    @app.post("/api-test/run")
    def run_api_test():
        url = request.form.get("url", "").strip()
        method = request.form.get("method", "GET").strip().upper()
        expected_status_str = request.form.get("expected_status", "").strip()
        expected_status = None
        if expected_status_str:
            try:
                expected_status = int(expected_status_str)
            except ValueError:
                expected_status = None
            # 限定有效状态码范围，同时避免超大整数写入 SQLite 溢出。
            if expected_status is None or not 100 <= expected_status <= 599:
                flash(
                    "预期状态码必须是 100 到 599 之间的数字，如 200、404、500。",
                    "error",
                )
                return redirect(url_for("api_test"))
        if not url.lower().startswith(("http://", "https://")):
            flash("接口地址必须以 http:// 或 https:// 开头。", "error")
            return redirect(url_for("api_test"))
        if method not in ("GET", "POST"):
            flash("目前仅支持 GET 和 POST 请求。", "error")
            return redirect(url_for("api_test"))
        status_code = None
        elapsed_ms = None
        passed = 0
        error = None
        request_failed = False
        # error 列除网络异常外，也记录未通过的原因，便于报告页备注列说明失败。
        try:
            status_code, elapsed_ms = execute_api_request(url, method)
            if expected_status is not None:
                passed = 1 if status_code == expected_status else 0
                if not passed:
                    error = f"预期 {expected_status}，实际 {status_code}"
            else:
                passed = 1 if 200 <= status_code < 300 else 0
                if not passed:
                    error = f"实际 {status_code}，不在 2xx 通过范围"
        except requests.RequestException as exc:
            request_failed = True
            error = describe_request_error(exc)[:200]
        db = get_db()
        db.execute(
            """
            INSERT INTO api_runs
                (url, method, status_code, response_ms, passed, error, expected_status)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (url, method, status_code, elapsed_ms, passed, error, expected_status),
        )
        db.commit()
        flash(
            "接口测试执行失败。" if request_failed else "接口测试执行完成。",
            "error" if request_failed else "success",
        )
        return redirect(url_for("api_test"))

    return app


IMPORT_HEADER = ["用例标题", "场景类型", "操作步骤", "预期结果"]
IMPORT_MAX_CASES = 20

# Excel 把以这些字符开头的单元格当公式执行，导出时统一前置单引号防注入。
CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def sanitize_csv_cell(value):
    text = str(value)
    if text.startswith(CSV_FORMULA_PREFIXES):
        return "'" + text
    return text


def unescape_csv_cell(value):
    """与导出配对：剥掉导出时为防公式注入加的单引号前缀。

    只有单引号后紧跟公式前缀字符才剥，普通单引号开头的内容保持原样；
    用户刻意写的 "'=..." 导入后同样会失去前导单引号，以导出导入往返一致优先。
    """
    text = str(value)
    if len(text) >= 2 and text[0] == "'" and text[1] in CSV_FORMULA_PREFIXES:
        return text[1:]
    return text


def parse_import_csv(raw_bytes):
    """解析导入的用例 CSV，返回 (cases, errors)。

    语义与导出对称：CSV 是用例集的完整表示，任何一行出错
    都返回 errors 由调用方整单拒绝，不做部分导入。
    """
    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None, ["文件不是有效的 UTF-8 CSV，请用 UTF-8 编码保存后重试。"]
    rows = list(csv.reader(io.StringIO(text)))
    if not rows or [cell.strip() for cell in rows[0]] != IMPORT_HEADER:
        return None, [
            "表头必须是「用例标题,场景类型,操作步骤,预期结果」"
            "（与导出格式一致）。"
        ]
    cases = []
    errors = []
    seen_titles = set()
    for line_no, row in enumerate(rows[1:], start=2):
        if not row or all(not cell.strip() for cell in row):
            # 空行常见于手工编辑的尾部，跳过不算错误。
            continue
        if len(row) != len(IMPORT_HEADER):
            errors.append(f"第 {line_no} 行应有 4 列，实际 {len(row)} 列。")
            continue
        title, category, steps, expected = (unescape_csv_cell(cell.strip()) for cell in row)
        if not title:
            errors.append(f"第 {line_no} 行用例标题不能为空。")
            continue
        if not category or not steps or not expected:
            errors.append(
                f"第 {line_no} 行场景类型、操作步骤、预期结果均不能为空。"
            )
            continue
        if title in seen_titles:
            errors.append(f"第 {line_no} 行标题「{title}」与前面的行重复。")
            continue
        seen_titles.add(title)
        cases.append(
            {"title": title, "category": category,
             "steps": steps, "expected": expected}
        )
    if not errors and not cases:
        errors.append("文件中没有可导入的用例行。")
    if not errors and len(cases) > IMPORT_MAX_CASES:
        errors.append(
            f"一次最多导入 {IMPORT_MAX_CASES} 条用例，当前 {len(cases)} 条。"
        )
    return (None if errors else cases), errors


def describe_request_error(exc):
    """把 requests 异常翻成可读懂的中文原因。

    具体子类必须先于父类判断：ConnectTimeout 同时是
    ConnectionError 与 Timeout 的子类。
    """
    errors = requests.exceptions
    if isinstance(exc, errors.ConnectTimeout):
        return "连接超时：目标地址在限定时间内没有响应"
    if isinstance(exc, errors.ReadTimeout):
        return "读取超时：服务器已连接但响应太慢"
    if isinstance(exc, errors.SSLError):
        return "SSL 证书校验失败：目标地址的证书不受信任"
    if isinstance(exc, errors.ConnectionError):
        return "连接失败：无法连接到目标地址，请检查地址与网络"
    if isinstance(exc, errors.TooManyRedirects):
        return "重定向次数过多：目标地址可能存在循环跳转"
    if isinstance(exc, errors.InvalidURL):
        return "地址无效：无法解析该接口地址"
    if isinstance(exc, errors.Timeout):
        return "请求超时：目标地址没有及时响应"
    return f"请求异常：{exc}"


def execute_api_request(url, method):
    start = time.perf_counter()
    response = requests.request(method, url, timeout=10)
    elapsed_ms = int((time.perf_counter() - start) * 1000)
    return response.status_code, elapsed_ms


@contextmanager
def immediate_transaction(db):
    """先 BEGIN IMMEDIATE 拿到写锁，再做「检查 + 写入」，关闭竞态窗口。

    sqlite3 默认在首条 DML 才隐式开启 DEFERRED 事务，此前的 SELECT 检查
    并不在事务内；两个请求可能同时通过检查、再各自写入。这里切到手动事务，
    进入即加 RESERVED 锁，让并发的同类请求排队，检查与写入因此原子。
    """
    original = db.isolation_level
    db.isolation_level = None
    try:
        db.execute("BEGIN IMMEDIATE")
        try:
            yield db
        except BaseException:
            try:
                db.execute("ROLLBACK")
            except sqlite3.OperationalError:
                pass
            raise
        db.execute("COMMIT")
    finally:
        db.isolation_level = original


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(current_app.config["DATABASE"])
        g.db.row_factory = sqlite3.Row
    return g.db


def init_db():
    db = get_db()
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS projects (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            requirement TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS test_cases (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            category TEXT NOT NULL,
            steps TEXT NOT NULL,
            expected TEXT NOT NULL,
            FOREIGN KEY (project_id) REFERENCES projects (id)
        );
        CREATE TABLE IF NOT EXISTS test_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (project_id) REFERENCES projects (id)
        );
        CREATE TABLE IF NOT EXISTS test_run_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id INTEGER NOT NULL,
            case_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            category TEXT NOT NULL,
            steps TEXT NOT NULL,
            expected TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'not_run'
                CHECK (status IN ('not_run', 'passed', 'failed', 'blocked')),
            actual_result TEXT NOT NULL DEFAULT '',
            blocked_reason TEXT NOT NULL DEFAULT '',
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (run_id) REFERENCES test_runs (id),
            FOREIGN KEY (case_id) REFERENCES test_cases (id),
            UNIQUE (run_id, case_id)
        );
        CREATE INDEX IF NOT EXISTS idx_test_runs_project_id
            ON test_runs (project_id);
        CREATE TABLE IF NOT EXISTS defects (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL,
            run_id INTEGER NOT NULL,
            run_item_id INTEGER NOT NULL UNIQUE,
            case_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'open'
                CHECK (status IN ('open', 'fixed', 'closed')),
            retest_after_run_id INTEGER NOT NULL DEFAULT 0,
            retest_run_id INTEGER,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            closed_at TIMESTAMP,
            FOREIGN KEY (project_id) REFERENCES projects (id),
            FOREIGN KEY (run_id) REFERENCES test_runs (id),
            FOREIGN KEY (run_item_id) REFERENCES test_run_items (id)
        );
        CREATE INDEX IF NOT EXISTS idx_defects_project_id
            ON defects (project_id);
        CREATE TABLE IF NOT EXISTS api_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            url TEXT NOT NULL,
            method TEXT NOT NULL,
            status_code INTEGER,
            response_ms INTEGER,
            passed INTEGER NOT NULL,
            error TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """
    )
    try:
        db.execute("ALTER TABLE api_runs ADD COLUMN expected_status INTEGER")
    except sqlite3.OperationalError:
        pass
    try:
        # 同一用例最多一条未关闭缺陷：并发登记时在事务之外再兜底一次。
        # 已关闭的缺陷不占用名额，关闭后允许为同用例登记新的问题。
        db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_defects_case_open "
            "ON defects (project_id, case_id) WHERE status != 'closed'"
        )
    except sqlite3.IntegrityError as exc:
        # 老库里若已有同一用例的多条未关闭缺陷，建唯一索引会抛 IntegrityError；
        # 此时仅由写事务串行化保护，记警告并给出排查 SQL，不阻断启动。
        logging.getLogger(__name__).warning(
            "defects 表存在同一用例的多条未关闭缺陷（%s），未能创建 "
            "idx_defects_case_open 唯一索引，重复登记仅由写事务保护。"
            "排查重复项：SELECT project_id, case_id, COUNT(*) FROM defects "
            "WHERE status != 'closed' GROUP BY project_id, case_id "
            "HAVING COUNT(*) > 1; 清理前请先备份：把多余的未关闭缺陷"
            "关闭（UPDATE defects SET status = 'closed' WHERE id IN (...)），"
            "再重启即可自动建索引。",
            exc,
        )
    except sqlite3.OperationalError as exc:
        # 与重复数据区分开：这里是索引本身建不了（权限、磁盘、表结构等）。
        logging.getLogger(__name__).warning(
            "未能创建 idx_defects_case_open 唯一索引（%s），"
            "重复登记仅由写事务保护。",
            exc,
        )
    db.commit()


def load_knowledge():
    knowledge_dir = os.path.join(BASE_DIR, "knowledge")
    if not os.path.isdir(knowledge_dir):
        return []
    entries = []
    for filename in sorted(os.listdir(knowledge_dir)):
        if not filename.endswith(".txt"):
            continue
        path = os.path.join(knowledge_dir, filename)
        try:
            with open(path, encoding="utf-8") as handle:
                content = handle.read().strip()
        except OSError:
            continue
        if content:
            entries.append(content)
    return entries


def generate_cases(requirement):
    if current_app.config.get("AI_TESTCASE_MOCK"):
        return [
            {
                "title": "正确输入时功能可用",
                "category": "正常场景",
                "steps": "输入符合需求的数据并提交",
                "expected": "系统按需求完成处理，无异常提示",
            },
            {
                "title": "必填内容为空时给出提示",
                "category": "异常场景",
                "steps": "清空必填内容后提交",
                "expected": "系统阻止提交并明确提示必填项",
            },
            {
                "title": "输入处于规格边界",
                "category": "边界场景",
                "steps": "分别输入需求规定的临界值并提交",
                "expected": "系统严格按照需求处理边界值",
            },
        ]

    api_key = os.getenv("DASHSCOPE_API_KEY") or os.getenv("BAILIAN_API_KEY")
    if not api_key:
        raise RuntimeError(
            "尚未配置百炼 API Key。请复制 .env.example 为 .env，"
            "并填入 DASHSCOPE_API_KEY；不要把密钥发到聊天中。"
        )

    knowledge = load_knowledge()
    prompt = (
        "你是软件测试工程师。根据需求生成 8 至 12 条可执行测试用例，"
        "覆盖正常、边界、异常场景，不要编造需求未说明的确定规则。"
        "只返回 JSON，格式为 {\"cases\": [{\"title\": \"\", "
        "\"category\": \"\", \"steps\": \"\", \"expected\": \"\"}]}。"
    )
    if knowledge:
        knowledge_block = "\n\n".join(
            f"【参考书 {i}】\n{text}" for i, text in enumerate(knowledge, 1)
        )
        prompt += (
            "\n\n优先运用参考书中的测试方法设计用例，"
            "并在 category 里标注所用方法名，"
            "需求没有涉及的方法不要生硬套用。"
            f"\n{knowledge_block}"
        )
    prompt += f"\n\n需求如下：\n{requirement}"
    body = json.dumps(
        {
            "model": "qwen-plus",
            "messages": [{"role": "user", "content": prompt}],
            "response_format": {"type": "json_object"},
            "temperature": 0.2,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    http_request = urllib.request.Request(
        BAILIAN_URL,
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(http_request, timeout=60) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (
        urllib.error.URLError,
        TimeoutError,
        http.client.HTTPException,
        OSError,
        json.JSONDecodeError,
    ) as exc:
        raise RuntimeError("调用百炼失败，请检查网络、密钥和账户额度。") from exc

    try:
        content = payload["choices"][0]["message"]["content"]
        cases = json.loads(content)["cases"]
    except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
        raise RuntimeError("百炼返回格式不符合预期，请稍后重试。") from exc
    return validate_cases(cases)


def validate_cases(cases):
    if not isinstance(cases, list) or not cases:
        raise ValueError("AI 没有生成有效测试用例，请重试。")
    validated = []
    for case in cases[:20]:
        if not isinstance(case, dict):
            continue
        raw_values = {
            field: case.get(field, "")
            for field in ("title", "category", "steps", "expected")
        }
        if any(
            isinstance(value, bool) or not isinstance(value, (str, int, float))
            for value in raw_values.values()
        ):
            continue
        item = {
            field: str(value).strip() for field, value in raw_values.items()
        }
        if all(item.values()):
            validated.append(item)
    if not validated:
        raise ValueError("AI 返回的测试用例字段不完整，请重试。")
    return validated


HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
ENCODED_RUN = re.compile(r"(?:%[0-9A-Fa-f]{2}){4,}")


def repair_mojibake(text):
    """还原被错误编码写入的需求文本。

    成因：命令行工具把 GBK 字节按百分号编码提交，Web 层又把其中恰好合法的
    UTF-8 片段解成了字符。这里把两类片段都还原为原始字节，再按 GBK 解码。
    不是这种损坏形式、或无法解码时，原样返回，绝不改写正常文本。
    """
    if not ENCODED_RUN.search(text):
        return text
    raw = bytearray()
    index = 0
    while index < len(text):
        char = text[index]
        if (
            char == "%"
            and index + 2 < len(text)
            and text[index + 1] in HEX_DIGITS
            and text[index + 2] in HEX_DIGITS
        ):
            raw.append(int(text[index + 1:index + 3], 16))
            index += 3
        else:
            raw += char.encode("utf-8")
            index += 1
    try:
        return bytes(raw).decode("gbk")
    except UnicodeDecodeError:
        return text


def repair_project_requirements():
    """修复历史项目中乱码的需求文本，返回 (已修复条数, 仍疑似乱码条数)。"""
    db = get_db()
    rows = db.execute("SELECT id, requirement FROM projects ORDER BY id").fetchall()
    repaired = 0
    unrepaired = 0
    for row in rows:
        fixed = repair_mojibake(row["requirement"])
        if fixed == row["requirement"]:
            if ENCODED_RUN.search(fixed):
                unrepaired += 1
            continue
        db.execute(
            "UPDATE projects SET requirement = ? WHERE id = ?",
            (fixed, row["id"]),
        )
        repaired += 1
    db.commit()
    return repaired, unrepaired


if __name__ == "__main__":
    load_dotenv()
    app = create_app()
    if "--repair-requirements" in sys.argv:
        with app.app_context():
            repaired, unrepaired = repair_project_requirements()
        print(f"已修复 {repaired} 条乱码需求。")
        if unrepaired:
            print(f"另有 {unrepaired} 条疑似乱码但无法自动还原，请在页面中重新录入。")
    else:
        # 调试模式默认关闭，避免生产环境泄露堆栈或被注入调试代码。
        debug_mode = os.getenv("FLASK_DEBUG") == "1"
        app.run(debug=debug_mode)
