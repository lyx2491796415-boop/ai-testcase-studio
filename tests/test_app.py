import csv
import io
import re
import sqlite3
from pathlib import Path

import pytest

from app import create_app, get_db, load_knowledge


@pytest.fixture()
def app(tmp_path):
    return create_app(
        {
            "TESTING": True,
            "DATABASE": str(tmp_path / "test.db"),
            "SECRET_KEY": "test-only",
            "AI_TESTCASE_MOCK": True,
        }
    )


@pytest.fixture()
def client(app):
    return app.test_client()


def create_project(client):
    response = client.post(
        "/generate", data={"requirement": "正确手机号和密码可以登录"}
    )
    assert response.status_code == 302
    return response.headers["Location"].split("project_id=")[-1]


def test_home_page(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "测例工坊" in response.get_data(as_text=True)


def test_empty_requirement_is_rejected(client):
    response = client.post("/generate", data={"requirement": "  "})
    assert response.status_code == 400
    assert "请先输入" in response.get_data(as_text=True)


def test_generate_and_edit_cases(app, client):
    project_id = create_project(client)
    page = client.get(f"/?project_id={project_id}")
    assert "正确输入时功能可用" in page.get_data(as_text=True)

    with app.app_context():
        row = get_db().execute(
            "SELECT id FROM test_cases WHERE project_id = ?", (project_id,)
        ).fetchone()
    response = client.post(
        f"/projects/{project_id}/cases",
        data={
            "case_id": [str(row["id"])],
            "title": ["修改后的用例标题"],
            "category": ["正常场景"],
            "steps": ["输入有效数据"],
            "expected": ["登录成功"],
        },
    )
    assert response.status_code == 302
    page = client.get(f"/?project_id={project_id}")
    assert "修改后的用例标题" in page.get_data(as_text=True)


def test_export_csv(client):
    project_id = create_project(client)
    response = client.get(f"/projects/{project_id}/export")
    assert response.status_code == 200
    assert response.mimetype == "text/csv"
    content = response.get_data(as_text=True).lstrip("\ufeff")
    rows = list(csv.reader(io.StringIO(content)))
    assert rows[0] == ["用例标题", "场景类型", "操作步骤", "预期结果"]
    assert len(rows) == 4


def test_export_link_warns_old_data_but_keeps_unsaved_guard(client):
    project_id = create_project(client)
    page = client.get(f"/?project_id={project_id}").get_data(as_text=True)
    # 导出是下载不跳页，链接带 download 属性，前端据此改走「旧数据提示」
    # 分支：确认后下载且保留脏标记，取消则不下载，均不影响后续离开提醒。
    assert re.search(
        r'<a[^>]*href="/projects/%s/export"[^>]*download' % project_id, page
    )
    assert "导出的将是上次保存的内容" in page


def test_history_list_shows_past_projects(client):
    project_id = create_project(client)
    page = client.get("/")
    assert "历史项目" in page.get_data(as_text=True)
    assert "正确手机号和密码可以登录" in page.get_data(as_text=True)
    assert f"/?project_id={project_id}" in page.get_data(as_text=True)


def test_api_test_page(client):
    response = client.get("/api-test")
    assert response.status_code == 200
    assert "接口测试" in response.get_data(as_text=True)


def test_run_api_success(client, monkeypatch):
    import app as app_module

    monkeypatch.setattr(
        app_module, "execute_api_request", lambda url, method: (200, 123)
    )
    response = client.post(
        "/api-test/run",
        data={"url": "https://example.com/api", "method": "GET"},
    )
    assert response.status_code == 302
    body = client.get("/api-test").get_data(as_text=True)
    assert "example.com/api" in body
    assert "通过" in body


def test_run_api_connection_error(client, monkeypatch):
    import app as app_module
    import requests as requests_lib

    def fail(url, method):
        raise requests_lib.exceptions.ConnectionError("connection refused")

    monkeypatch.setattr(app_module, "execute_api_request", fail)
    response = client.post(
        "/api-test/run",
        data={"url": "https://example.com/api", "method": "POST"},
    )
    assert response.status_code == 302
    body = client.get("/api-test").get_data(as_text=True)
    assert "接口测试执行失败。" in body
    assert 'class="notice error"' in body
    # 异常备注翻成中文，结果列与状态码不符的「失败」区分开。
    assert "连接失败：无法连接到目标地址" in body
    assert "connection refused" not in body
    assert '<span class="tag-error">异常</span>' in body


def test_describe_request_error_maps_common_exceptions():
    import requests as requests_lib

    from app import describe_request_error

    cases = [
        (requests_lib.exceptions.ConnectTimeout(), "连接超时"),
        (requests_lib.exceptions.ReadTimeout(), "读取超时"),
        (requests_lib.exceptions.SSLError(), "SSL 证书校验失败"),
        (requests_lib.exceptions.ConnectionError(), "连接失败"),
        (requests_lib.exceptions.TooManyRedirects(), "重定向次数过多"),
        (requests_lib.exceptions.InvalidURL(), "地址无效"),
        (requests_lib.exceptions.Timeout(), "请求超时"),
    ]
    for exc, keyword in cases:
        assert describe_request_error(exc).startswith(keyword)


def test_api_page_marks_utc_and_hides_form_in_print(app, client):
    # 表头只在有执行记录时渲染，先造一条。
    with app.app_context():
        get_db().execute(
            "INSERT INTO api_runs "
            "(url, method, status_code, response_ms, passed, error) "
            "VALUES ('https://example.com/api', 'GET', 200, 10, 1, NULL)"
        )
        get_db().commit()
    body = client.get("/api-test").get_data(as_text=True)
    assert "<th>时间（UTC）</th>" in body
    assert '<nav class="main-nav print-hidden">' in body
    assert 'class="api-form print-hidden"' in body


def test_unknown_route_shows_chinese_404(client):
    response = client.get("/runs/abc")
    assert response.status_code == 404
    body = response.get_data(as_text=True)
    assert "页面不存在或地址有误" in body


def test_invalid_api_url_rejected(client):
    response = client.post(
        "/api-test/run", data={"url": "ftp://bad", "method": "GET"}
    )
    assert response.status_code == 302
    assert "/api-test" in response.headers["Location"]


def test_report_page_shows_summary(app, client):
    project_id = create_project(client)
    with app.app_context():
        db = get_db()
        db.execute(
            """
            INSERT INTO api_runs (url, method, status_code, response_ms, passed, error)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            ("https://example.com/api", "GET", None, None, 0, "connection refused"),
        )
        db.commit()
    response = client.get(f"/projects/{project_id}/report")
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "测试报告" in body
    assert "正确手机号和密码可以登录" in body
    assert "正确输入时功能可用" in body
    assert "用例总数" in body
    assert "全站接口执行记录" in body
    assert "<th>备注</th>" in body
    assert "connection refused" in body
    assert body.count('onclick="window.print()"') == 2


def import_csv(client, project_id, content, filename="cases.csv"):
    return client.post(
        f"/projects/{project_id}/cases/import",
        data={"file": (io.BytesIO(content), filename)},
        content_type="multipart/form-data",
    )


def csv_bytes(rows, header="用例标题,场景类型,操作步骤,预期结果", bom=False):
    lines = [header] + [",".join(row) for row in rows]
    text = "\n".join(lines) + "\n"
    if bom:
        return text.encode("utf-8-sig")
    return text.encode("utf-8")


VALID_ROW = ("登录成功跳转首页", "正常场景", "输入有效账号密码", "进入首页")


def test_import_cases_replaces_existing(app, client):
    project_id = create_project(client)
    content = csv_bytes([VALID_ROW, ("密码错误锁定", "异常场景", "连错5次", "账号锁定")])
    response = import_csv(client, project_id, content)

    assert response.status_code == 302
    body = client.get(f"/?project_id={project_id}").get_data(as_text=True)
    assert "导入完成：更新 0 条、新增 2 条、删除 3 条。" in body
    assert "登录成功跳转首页" in body
    with app.app_context():
        rows = get_db().execute(
            "SELECT title, category FROM test_cases WHERE project_id = ? "
            "ORDER BY id",
            (project_id,),
        ).fetchall()
    assert [row["title"] for row in rows] == ["登录成功跳转首页", "密码错误锁定"]
    assert rows[1]["category"] == "异常场景"


def test_import_accepts_utf8_bom(client):
    project_id = create_project(client)
    response = import_csv(client, project_id, csv_bytes([VALID_ROW], bom=True))
    assert response.status_code == 302
    body = client.get(f"/?project_id={project_id}").get_data(as_text=True)
    assert "导入完成：更新 0 条、新增 1 条、删除 3 条。" in body


def test_import_rejects_bad_header(app, client):
    project_id = create_project(client)
    content = csv_bytes([VALID_ROW], header="title,category,steps,expected")
    response = import_csv(client, project_id, content)
    assert response.status_code == 302
    body = client.get(f"/?project_id={project_id}").get_data(as_text=True)
    assert "表头必须是" in body
    assert "导入已取消，原有用例未被修改。" in body
    with app.app_context():
        count = get_db().execute(
            "SELECT COUNT(*) AS c FROM test_cases WHERE project_id = ?",
            (project_id,),
        ).fetchone()["c"]
    assert count == 3


@pytest.mark.parametrize(
    "rows,keyword",
    [
        ([("标题", "正常场景", "步骤")], "第 2 行应有 4 列，实际 3 列。"),
        ([("", "正常场景", "步骤", "结果")], "第 2 行用例标题不能为空。"),
        ([("标题", "", "步骤", "结果")], "第 2 行场景类型、操作步骤、预期结果均不能为空。"),
        ([VALID_ROW, VALID_ROW], "第 3 行标题「登录成功跳转首页」与前面的行重复。"),
    ],
)
def test_import_reports_row_errors(app, client, rows, keyword):
    project_id = create_project(client)
    response = import_csv(client, project_id, csv_bytes(rows))
    assert response.status_code == 302
    body = client.get(f"/?project_id={project_id}").get_data(as_text=True)
    assert keyword in body
    # 原子性：任何一行出错，原有用例一条不动。
    with app.app_context():
        count = get_db().execute(
            "SELECT COUNT(*) AS c FROM test_cases WHERE project_id = ?",
            (project_id,),
        ).fetchone()["c"]
    assert count == 3


def test_import_rejects_over_twenty_rows(client):
    project_id = create_project(client)
    rows = [(f"标题{i}", "正常场景", "步骤", "结果") for i in range(21)]
    response = import_csv(client, project_id, csv_bytes(rows))
    assert response.status_code == 302
    body = client.get(f"/?project_id={project_id}").get_data(as_text=True)
    assert "一次最多导入 20 条用例，当前 21 条。" in body


def test_import_rejects_header_only_file(client):
    project_id = create_project(client)
    response = import_csv(client, project_id, csv_bytes([]))
    assert response.status_code == 302
    body = client.get(f"/?project_id={project_id}").get_data(as_text=True)
    assert "文件中没有可导入的用例行。" in body


def test_index_unsaved_guard_binds_save_form(client):
    project_id = create_project(client)
    html = client.get(f"/?project_id={project_id}").get_data(as_text=True)
    # 脏标记必须绑定保存表单（action 以 /cases 结尾），而非用例区首个筛选表单。
    assert 'form[action$="/cases"]' in html


def test_save_cases_rejects_mismatched_field_counts(app, client):
    project_id = create_project(client)
    with app.app_context():
        ids = [
            str(row["id"]) for row in get_db().execute(
                "SELECT id FROM test_cases WHERE project_id = ? ORDER BY id",
                (project_id,),
            ).fetchall()
        ]
    response = client.post(
        f"/projects/{project_id}/cases",
        data={
            "case_id": ids, "title": ["只有一个标题"],
            "category": ["正常场景"], "steps": ["步骤"], "expected": ["预期"],
        },
    )
    assert response.status_code == 302
    body = client.get(f"/?project_id={project_id}").get_data(as_text=True)
    assert "提交的用例数据不完整" in body
    # 被拒绝的请求不能留下写锁：随后的正常保存仍然成功。
    response = client.post(
        f"/projects/{project_id}/cases",
        data={
            "case_id": ids, "title": ["标题"] * len(ids),
            "category": ["正常场景"] * len(ids), "steps": ["步骤"] * len(ids),
            "expected": ["预期"] * len(ids),
        },
    )
    assert response.status_code == 302
    assert "测试用例已保存" in client.get(f"/?project_id={project_id}").get_data(as_text=True)


def test_save_cases_on_stale_page_reports_partial_save(app, client):
    project_id = create_project(client)
    with app.app_context():
        rows = get_db().execute(
            "SELECT id FROM test_cases WHERE project_id = ? ORDER BY id", (project_id,)
        ).fetchall()
    ids = [str(row["id"]) for row in rows]
    # 过期页面：提交前其中一条用例已被导入删除，其余用例仍然存在。
    with app.app_context():
        get_db().execute("DELETE FROM test_cases WHERE id = ?", (ids[0],))
        get_db().commit()

    response = client.post(
        f"/projects/{project_id}/cases",
        data={
            "case_id": ids,
            "title": [f"新标题{index}" for index in range(len(ids))],
            "category": ["正常场景"] * len(ids),
            "steps": ["步骤"] * len(ids),
            "expected": ["预期"] * len(ids),
        },
    )

    assert response.status_code == 302
    body = client.get(f"/?project_id={project_id}").get_data(as_text=True)
    # 提示如实说明存了几条、几条没存，不能笼统说「未完整保存」。
    saved = len(ids) - 1
    assert f"已保存 {saved} 条，1 条用例已被删除、对应修改未保存，请刷新页面后重试。" in body
    assert "未完整保存" not in body
    with app.app_context():
        titles = [
            row["title"]
            for row in get_db().execute(
                "SELECT title FROM test_cases WHERE project_id = ? ORDER BY id",
                (project_id,),
            ).fetchall()
        ]
    assert titles == [f"新标题{index}" for index in range(1, len(ids))]


def test_request_closes_db_connection(app, client, monkeypatch):
    created = []
    real_connect = sqlite3.connect

    def spy(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        created.append(conn)
        return conn

    monkeypatch.setattr(sqlite3, "connect", spy)
    client.get("/")
    assert created
    with pytest.raises(sqlite3.ProgrammingError):
        created[-1].execute("SELECT 1")


def test_immediate_transaction_blocks_concurrent_writer(app):
    from app import immediate_transaction

    with app.app_context():
        db = get_db()
        with immediate_transaction(db):
            other = sqlite3.connect(app.config["DATABASE"], timeout=0.1)
            try:
                with pytest.raises(sqlite3.OperationalError):
                    other.execute("BEGIN IMMEDIATE")
            finally:
                other.close()
        # 事务结束后写锁释放，其他连接可以再次拿到。
        other = sqlite3.connect(app.config["DATABASE"], timeout=0.1)
        try:
            other.execute("BEGIN IMMEDIATE")
            other.execute("ROLLBACK")
        finally:
            other.close()


def test_writes_work_after_a_500(app, client):
    @app.route("/boom")
    def boom():
        db = get_db()
        db.execute("INSERT INTO projects (requirement) VALUES ('未提交')")
        raise RuntimeError("模拟 500")

    app.config["TESTING"] = False
    assert client.get("/boom").status_code == 500
    project_id = create_project(client)
    with app.app_context():
        rows = get_db().execute("SELECT requirement FROM projects").fetchall()
    requirements = [row["requirement"] for row in rows]
    assert "未提交" not in requirements
    assert len(requirements) == 1



def test_import_rejects_non_utf8_file(client):
    project_id = create_project(client)
    content = "用例标题,场景类型,操作步骤,预期结果\n标题,正常,步骤,结果\n".encode(
        "gbk"
    )
    response = import_csv(client, project_id, content)
    assert response.status_code == 302
    body = client.get(f"/?project_id={project_id}").get_data(as_text=True)
    assert "文件不是有效的 UTF-8 CSV" in body


def test_import_without_file_rejected(client):
    project_id = create_project(client)
    response = client.post(
        f"/projects/{project_id}/cases/import",
        data={},
        content_type="multipart/form-data",
    )
    assert response.status_code == 302
    body = client.get(f"/?project_id={project_id}").get_data(as_text=True)
    assert "请先选择要导入的 CSV 文件。" in body


def test_import_missing_project_redirects(client):
    response = client.post(
        "/projects/99999/cases/import",
        data={"file": (io.BytesIO(csv_bytes([VALID_ROW])), "cases.csv")},
        content_type="multipart/form-data",
    )
    assert response.status_code == 302
    body = client.get("/").get_data(as_text=True)
    assert "项目不存在" in body


def test_index_page_shows_import_form(client):
    project_id = create_project(client)
    page = client.get(f"/?project_id={project_id}").get_data(as_text=True)
    assert 'class="import-form"' in page
    assert 'accept=".csv,text/csv"' in page
    assert "整单替换导入" in page


def filtered_project(client):
    project_id = create_project(client)
    rows = [
        ("登录成功跳转首页", "正常场景", "输入有效账号密码", "进入首页"),
        ("密码错误锁定", "异常场景", "连错5次", "账号锁定"),
        ("超长密码截断", "边界场景", "输入200位密码", "截断到128位"),
        ("空密码提交", "异常场景", "不输密码点提交", "提示必填"),
    ]
    import_csv(client, project_id, csv_bytes(rows))
    return project_id


def case_titles(body):
    return re.findall(r'class="case-title" name="title" value="([^"]+)"', body)


def test_filter_cases_by_keyword_in_title(app, client):
    project_id = filtered_project(client)
    body = client.get(
        f"/?project_id={project_id}&keyword=锁定"
    ).get_data(as_text=True)
    assert case_titles(body) == ["密码错误锁定"]


def test_filter_cases_by_keyword_in_steps(app, client):
    project_id = filtered_project(client)
    body = client.get(
        f"/?project_id={project_id}&keyword=200位"
    ).get_data(as_text=True)
    assert case_titles(body) == ["超长密码截断"]


def test_filter_cases_by_category(app, client):
    project_id = filtered_project(client)
    body = client.get(
        f"/?project_id={project_id}&category=异常场景"
    ).get_data(as_text=True)
    assert case_titles(body) == ["密码错误锁定", "空密码提交"]


def test_filter_cases_by_keyword_and_category(app, client):
    project_id = filtered_project(client)
    body = client.get(
        f"/?project_id={project_id}&keyword=密码&category=异常场景"
    ).get_data(as_text=True)
    assert case_titles(body) == ["密码错误锁定", "空密码提交"]


def test_filter_cases_no_match_shows_empty(app, client):
    project_id = filtered_project(client)
    body = client.get(
        f"/?project_id={project_id}&keyword=不存在的用例"
    ).get_data(as_text=True)
    assert case_titles(body) == []
    assert "没有符合筛选条件的用例。" in body


def test_filter_cases_no_params_shows_all(app, client):
    project_id = filtered_project(client)
    body = client.get(f"/?project_id={project_id}").get_data(as_text=True)
    assert case_titles(body) == [
        "登录成功跳转首页", "密码错误锁定", "超长密码截断", "空密码提交",
    ]


def test_filter_page_structure_and_options(client):
    project_id = filtered_project(client)
    body = client.get(f"/?project_id={project_id}").get_data(as_text=True)
    assert 'class="case-filter"' in body
    assert 'name="keyword"' in body
    assert 'name="category"' in body
    assert "清除筛选" not in body  # 无筛选条件时不出清除入口
    assert "正常场景" in body and "边界场景" in body and "异常场景" in body


def create_run_and_save(client, project_id, statuses):
    """test_app.py 内联辅助：建批次并按 statuses 保存结果。"""
    response = client.post(f"/projects/{project_id}/runs")
    run_id = response.headers["Location"].rstrip("/").rsplit("/", 1)[-1]
    page = client.get(f"/runs/{run_id}").get_data(as_text=True)
    item_ids = re.findall(r'name="status-(\d+)"', page)
    data = {}
    for i, iid in enumerate(item_ids):
        data[f"status-{iid}"] = statuses[i]
        data[f"actual_result-{iid}"] = "实际结果" if statuses[i] == "failed" else ""
        data[f"blocked_reason-{iid}"] = ""
    client.post(f"/runs/{run_id}/results", data=data)
    return run_id


def test_report_trend_block_lists_runs_chronologically(app, client):
    project_id = create_project(client)
    # 两个批次：先全通过（100%），后 2/3 通过（66%），验证趋势按时间正序。
    create_run_and_save(client, project_id, ["passed", "passed", "passed"])
    create_run_and_save(client, project_id, ["failed", "passed", "passed"])
    body = client.get(f"/projects/{project_id}/report").get_data(as_text=True)

    assert "通过率趋势（最早 → 最新）" in body
    # 两个批次都出现，且最早批次排在前面（reverse 后正序）。
    first = body.index("批次 #1")
    second = body.index("批次 #2")
    assert first < second
    assert 'style="width: 100%"' in body
    assert 'style="width: 66%"' in body
    assert "trend-bar success" in body
    assert "trend-bar error" in body


def test_report_trend_block_hidden_with_single_run(client):
    project_id = create_project(client)
    create_run_and_save(client, project_id, ["passed", "passed", "passed"])
    body = client.get(f"/projects/{project_id}/report").get_data(as_text=True)
    # 单批次无趋势可言，不渲染趋势区，避免误导。
    assert "通过率趋势" not in body


def test_filter_clear_link_appears_when_filtered(client):
    project_id = filtered_project(client)
    body = client.get(
        f"/?project_id={project_id}&keyword=锁定"
    ).get_data(as_text=True)
    assert "清除筛选" in body
    assert "已筛选" in body


def test_report_notes_api_table_shows_only_latest_ten(app, client):
    project_id = create_project(client)
    with app.app_context():
        db = get_db()
        for index in range(11):
            db.execute(
                "INSERT INTO api_runs "
                "(url, method, status_code, response_ms, passed, error) "
                "VALUES (?, 'GET', 200, 10, 1, NULL)",
                (f"https://example.com/api/{index}",),
            )
        db.commit()

    body = client.get(f"/projects/{project_id}/report").get_data(as_text=True)

    assert "共 11 条，这里仅显示最近 10 条。接口测试页可查看最近 50 条。" in body
    # 汇总显示全部 11 次，明细表只渲染最近 10 行。
    assert "<b>11</b><span>总执行次数</span>" in body
    assert body.count("<td class=\"url-cell\">") == 10
    assert "example.com/api/0" not in body


def test_report_omits_latest_ten_note_when_total_within_limit(app, client):
    project_id = create_project(client)
    with app.app_context():
        db = get_db()
        for index in range(3):
            db.execute(
                "INSERT INTO api_runs "
                "(url, method, status_code, response_ms, passed, error) "
                "VALUES (?, 'GET', 200, 10, 1, NULL)",
                (f"https://example.com/api/{index}",),
            )
        db.commit()

    body = client.get(f"/projects/{project_id}/report").get_data(as_text=True)

    # 总数不超过 10 时不显示截断提示，避免误以为还有记录没列出。
    assert "这里仅显示最近 10 条" not in body
    assert body.count("<td class=\"url-cell\">") == 3


def test_report_missing_project_redirects(client):
    response = client.get("/projects/999/report")
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/")


def test_error_flash_is_rendered_with_error_style(client):
    response = client.get("/projects/999/report")
    assert response.status_code == 302
    body = client.get("/").get_data(as_text=True)
    assert 'class="notice error"' in body
    assert "项目不存在" in body


def test_api_validation_error_flash_uses_error_style(client):
    response = client.post(
        "/api-test/run", data={"url": "ftp://bad", "method": "GET"}
    )
    assert response.status_code == 302
    body = client.get("/api-test").get_data(as_text=True)
    assert 'class="notice error"' in body


def test_success_flash_keeps_success_style(app, client):
    project_id = create_project(client)
    with app.app_context():
        row = get_db().execute(
            "SELECT id FROM test_cases WHERE project_id = ?", (project_id,)
        ).fetchone()
    client.post(
        f"/projects/{project_id}/cases",
        data={
            "case_id": [str(row["id"])],
            "title": ["标题"],
            "category": ["正常场景"],
            "steps": ["步骤"],
            "expected": ["结果"],
        },
    )
    body = client.get(f"/?project_id={project_id}").get_data(as_text=True)
    assert 'class="notice success"' in body
    assert 'class="notice error"' not in body


def test_repair_mojibake_restores_gbk_percent_encoded_text():
    from app import repair_mojibake

    broken = "%D5%FD\u0237%CA\u05bb%FA%BA\u017a%CD%C3%DC%C2%EB%BF%C9%D2\u0535%C7\xbc"
    assert repair_mojibake(broken) == "正确手机号和密码可以登录"


def test_repair_mojibake_leaves_normal_text_untouched():
    from app import repair_mojibake

    normal = "温湿度传感器每 60 秒上报一次，湿度超过 80% 时告警。"
    assert repair_mojibake(normal) == normal


def test_repair_mojibake_keeps_text_it_cannot_decode():
    from app import repair_mojibake

    undecodable = "%FF%FE%FD%FC"
    assert repair_mojibake(undecodable) == undecodable


def test_repair_project_requirements_fixes_only_broken_rows(app):
    from app import repair_project_requirements

    broken = "%D3\xfb%A7%CA%E4%C8%EB%CA\u05bb%FA%BA\u017a%CD%C3%DC%C2%EB"
    with app.app_context():
        db = get_db()
        db.execute("INSERT INTO projects (requirement) VALUES (?)", (broken,))
        db.execute("INSERT INTO projects (requirement) VALUES (?)", ("正常需求",))
        db.commit()
        assert repair_project_requirements() == (1, 0)
        rows = db.execute("SELECT requirement FROM projects ORDER BY id").fetchall()
    assert [row["requirement"] for row in rows] == ["用户输入手机号和密码", "正常需求"]


def test_api_form_has_visible_labels(client):
    body = client.get("/api-test").get_data(as_text=True)
    assert '<label class="api-field method-field">' in body
    assert '<label class="api-field url-field">' in body
    assert '<label class="api-field expected-field">' in body
    assert "<span>接口地址</span>" in body


def _contrast(fg, bg):
    def luminance(color):
        channels = [int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        linear = [
            c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
            for c in channels
        ]
        return sum(w * c for w, c in zip((0.2126, 0.7152, 0.0722), linear))

    light, dark = sorted((luminance(fg), luminance(bg)), reverse=True)
    return (light + 0.05) / (dark + 0.05)


def test_key_color_pairs_meet_wcag_aa():
    css = (Path(__file__).resolve().parents[1] / "static" / "style.css").read_text(
        encoding="utf-8"
    )

    def css_var(name):
        return re.search(name + r":\s*(#[0-9a-fA-F]{6})", css).group(1)

    # 主色既用于按钮底（配白字），也用于面板上的文字色。
    assert _contrast(css_var("--accent"), "#ffffff") >= 4.5
    assert _contrast(css_var("--accent"), css_var("--panel")) >= 4.5
    assert _contrast(css_var("--muted"), "#f8f8f3") >= 4.5
    assert _contrast(css_var("--accent-dark"), css_var("--panel")) >= 4.5
    assert ".eyebrow { color: var(--accent-dark)" in css
    assert ":focus-visible" in css


def _stylesheet():
    return (Path(__file__).resolve().parents[1] / "static" / "style.css").read_text(
        encoding="utf-8"
    )


def _css_rule(css, selector):
    # 锚定行首且后面紧跟「{」；前一行以逗号结尾说明只是分组里的一员，跳过。
    pattern = r"(?m)(?<!,\n)^" + re.escape(selector) + r"\s*\{([^}]*)\}"
    match = re.search(pattern, css)
    assert match, f"样式表里找不到规则 {selector}"
    return match.group(1)


def test_gradient_faces_keep_white_text_at_aa():
    # 渐变按钮的白字压在最亮的一段色标上，每一段都要单独达到 4.5:1。
    css = _stylesheet()
    variables = dict(re.findall(r"(--[\w-]+):\s*(#[0-9a-fA-F]{6})", css))
    for selector in (".primary", ".primary:hover", ".main-nav a.active"):
        background = re.search(r"background:\s*([^;]+);", _css_rule(css, selector))
        assert background and "linear-gradient" in background.group(1), selector
        stops = [
            variables.get(token[4:-1], token) if token.startswith("var(") else token
            for token in re.findall(r"var\(--[\w-]+\)|#[0-9a-fA-F]{6}", background.group(1))
        ]
        assert stops, selector
        for stop in stops:
            assert _contrast(stop, "#ffffff") >= 4.5, (selector, stop)


def test_form_control_border_reaches_non_text_contrast():
    # 控件边界按 WCAG 1.4.11 与面板底色至少 3:1，半透明描边先合成再算。
    css = _stylesheet()
    panel = re.search(r"--panel:\s*(#[0-9a-fA-F]{6})", css).group(1)
    block = re.search(r"input,\s*select\s*\{([^}]*)\}", css).group(1)
    border = re.search(r"border:\s*1px solid rgba\(([^)]*)\)", block).group(1)
    red, green, blue, alpha = (float(value) for value in border.split(","))
    backdrop = (int(panel[index:index + 2], 16) for index in (1, 3, 5))
    blended = "#%02x%02x%02x" % tuple(
        round(foreground * alpha + behind * (1 - alpha))
        for foreground, behind in zip((red, green, blue), backdrop)
    )
    assert _contrast(blended, panel) >= 3.0


def test_blocked_and_error_tags_use_different_colors():
    # 「阻塞」与「请求异常」含义不同，不能只靠文字区分。
    css = _stylesheet()
    blocked = re.search(r"color:\s*([^;]+)", _css_rule(css, ".tag-blocked")).group(1)
    error = re.search(r"color:\s*([^;]+)", _css_rule(css, ".tag-error")).group(1)
    assert blocked != error


def test_favicon_is_served(client):
    response = client.get("/favicon.ico")
    assert response.status_code == 200
    assert response.mimetype == "image/svg+xml"


def test_case_category_offers_suggestions(client):
    project_id = create_project(client)
    body = client.get(f"/?project_id={project_id}").get_data(as_text=True)
    assert 'list="category-options"' in body
    assert "<option>边界值分析</option>" in body


def test_api_page_uses_plain_wording(client):
    body = client.get("/api-test").get_data(as_text=True)
    assert "后厨" not in body


def test_load_knowledge_reads_reference_books():
    entries = load_knowledge()
    assert len(entries) >= 1
    assert any("边界值分析" in entry for entry in entries)


def test_missing_api_key_returns_clear_error(app, client, monkeypatch):
    app.config["AI_TESTCASE_MOCK"] = False
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    monkeypatch.delenv("BAILIAN_API_KEY", raising=False)
    response = client.post("/generate", data={"requirement": "测试登录"})
    assert response.status_code == 400
    assert "尚未配置百炼 API Key" in response.get_data(as_text=True)

def test_run_api_expected_status_match(client, monkeypatch):
    import app as app_module

    monkeypatch.setattr(
        app_module, "execute_api_request", lambda url, method: (404, 88)
    )
    response = client.post(
        "/api-test/run",
        data={
            "url": "https://example.com/api",
            "method": "GET",
            "expected_status": "404",
        },
    )
    assert response.status_code == 302
    body = client.get("/api-test").get_data(as_text=True)
    assert "tag-pass" in body
    assert "404" in body


def test_run_api_expected_status_mismatch(client, monkeypatch):
    import app as app_module

    monkeypatch.setattr(
        app_module, "execute_api_request", lambda url, method: (500, 60)
    )
    response = client.post(
        "/api-test/run",
        data={
            "url": "https://example.com/api",
            "method": "GET",
            "expected_status": "200",
        },
    )
    assert response.status_code == 302
    body = client.get("/api-test").get_data(as_text=True)
    assert "tag-fail" in body
    assert "200" in body
    assert "预期 200，实际 500" in body
    assert "接口测试执行完成。" in body
    assert 'class="notice success"' in body
    assert 'class="notice error"' not in body


def test_run_api_non_2xx_without_expected_records_note(client, monkeypatch):
    import app as app_module

    monkeypatch.setattr(
        app_module, "execute_api_request", lambda url, method: (404, 30)
    )
    response = client.post(
        "/api-test/run", data={"url": "https://example.com/api", "method": "GET"}
    )
    assert response.status_code == 302
    body = client.get("/api-test").get_data(as_text=True)
    assert "实际 404，不在 2xx 通过范围" in body
    assert "接口测试执行完成。" in body
    assert 'class="notice success"' in body


@pytest.mark.parametrize(
    "bad",
    # 非数字、越界值与超大整数（避免 SQLite 溢出）统一拒绝。
    ["abc", "99", "600", "999", "-5", "9" * 30],
)
def test_run_api_expected_status_out_of_range_rejected(app, client, bad):
    response = client.post(
        "/api-test/run",
        data={
            "url": "https://example.com/api",
            "method": "GET",
            "expected_status": bad,
        },
    )
    assert response.status_code == 302
    assert "/api-test" in response.headers["Location"]
    body = client.get("/api-test").get_data(as_text=True)
    assert "预期状态码必须是 100 到 599 之间的数字" in body
    with app.app_context():
        count = get_db().execute(
            "SELECT COUNT(*) AS c FROM api_runs"
        ).fetchone()["c"]
    assert count == 0


def test_save_cases_missing_project_redirects(app, client):
    response = client.post(
        "/projects/99999/cases",
        data={
            "case_id": ["1"],
            "title": ["标题"],
            "category": ["正常场景"],
            "steps": ["步骤"],
            "expected": ["结果"],
        },
    )
    assert response.status_code == 302
    body = client.get("/").get_data(as_text=True)
    assert "项目不存在" in body
    assert 'class="notice error"' in body
    with app.app_context():
        count = get_db().execute(
            "SELECT COUNT(*) AS c FROM test_cases"
        ).fetchone()["c"]
    assert count == 0


def test_export_missing_project_redirects(client):
    response = client.get("/projects/99999/export")
    assert response.status_code == 302
    body = client.get("/").get_data(as_text=True)
    assert "项目不存在" in body