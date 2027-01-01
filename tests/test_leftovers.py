import io
from pathlib import Path

import pytest

from app import create_app, get_db, sanitize_csv_cell, unescape_csv_cell

ROOT = Path(__file__).parent.parent
TEMPLATES = ROOT / "templates"
STATIC = ROOT / "static"

TABLE_TEMPLATES = ["index.html", "defects.html", "api.html", "report.html"]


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


def _clear_cases(app, project_id):
    with app.app_context():
        db = get_db()
        db.execute("DELETE FROM test_cases WHERE project_id = ?", (project_id,))
        db.commit()


def test_sanitize_and_unescape_all_prefixes():
    for prefix in ["=", "+", "-", "@", "\t", "\r"]:
        raw = prefix + "内容"
        escaped = sanitize_csv_cell(raw)
        assert escaped == "'" + raw
        assert unescape_csv_cell(escaped) == raw
    # 普通内容不加前缀，普通单引号开头不剥
    assert sanitize_csv_cell("正常内容") == "正常内容"
    assert unescape_csv_cell("'普通引号") == "'普通引号"
    assert unescape_csv_cell("'") == "'"


def test_export_csv_neutralizes_formula_prefix(app, client):
    project_id = create_project(client)
    with app.app_context():
        db = get_db()
        db.execute(
            "UPDATE test_cases SET title = '=SUM(A1:A2)' WHERE project_id = ?",
            (project_id,),
        )
        db.commit()
    text = client.get(f"/projects/{project_id}/export").get_data(as_text=True)
    assert "'=SUM(A1:A2)" in text
    # 未被改写的列不加前缀
    assert "输入符合需求的数据并提交" in text


def test_export_import_roundtrip(app, client):
    project_id = create_project(client)
    with app.app_context():
        db = get_db()
        row = db.execute(
            "SELECT id FROM test_cases WHERE project_id = ? ORDER BY id LIMIT 1",
            (project_id,),
        ).fetchone()
        db.execute("UPDATE test_cases SET title = '=1+1' WHERE id = ?", (row["id"],))
        db.commit()
    exported = client.get(f"/projects/{project_id}/export").get_data(as_text=True)
    assert "'=1+1" in exported
    response = client.post(
        f"/projects/{project_id}/cases/import",
        data={"file": (io.BytesIO(exported.encode("utf-8")), "cases.csv")},
        content_type="multipart/form-data",
    )
    assert response.status_code == 302
    page = client.get(f"/?project_id={project_id}").get_data(as_text=True)
    # 往返后标题恢复原文，而不是多一层单引号
    assert "'=1+1" not in page
    assert "=1+1" in page


def test_empty_project_shows_import_entry(app, client):
    project_id = create_project(client)
    _clear_cases(app, project_id)
    html = client.get(f"/?project_id={project_id}").get_data(as_text=True)
    assert 'class="import-form"' in html


def test_empty_project_can_import(app, client):
    project_id = create_project(client)
    _clear_cases(app, project_id)
    content = "用例标题,场景类型,操作步骤,预期结果\n导入标题1,正常场景,步骤,预期\n"
    response = client.post(
        f"/projects/{project_id}/cases/import",
        data={"file": (io.BytesIO(content.encode("utf-8")), "cases.csv")},
        content_type="multipart/form-data",
    )
    assert response.status_code == 302
    page = client.get(f"/?project_id={project_id}").get_data(as_text=True)
    assert "导入标题1" in page


def test_500_page_renders(app, client):
    app.config["PROPAGATE_EXCEPTIONS"] = False

    @app.route("/__boom__")
    def boom():
        raise RuntimeError("boom")

    response = client.get("/__boom__")
    assert response.status_code == 500
    assert "页面出错了" in response.get_data(as_text=True)


def test_500_releases_write_lock(app, client):
    app.config["PROPAGATE_EXCEPTIONS"] = False

    @app.route("/__partial_write__")
    def partial_write():
        db = get_db()
        db.execute("INSERT INTO projects (requirement) VALUES ('未完成写入')")
        raise RuntimeError("boom")

    assert client.get("/__partial_write__").status_code == 500
    # 写事务已回滚、写锁已释放：随后能正常写入，半成品数据不在库里
    with app.app_context():
        db = get_db()
        db.execute("INSERT INTO projects (requirement) VALUES ('正常写入')")
        db.commit()
        assert (
            db.execute(
                "SELECT COUNT(*) AS c FROM projects WHERE requirement = '未完成写入'"
            ).fetchone()["c"]
            == 0
        )
        assert (
            db.execute(
                "SELECT COUNT(*) AS c FROM projects WHERE requirement = '正常写入'"
            ).fetchone()["c"]
            == 1
        )


def test_scroll_hint_uses_actual_overflow():
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    # 提示由 JS 检测实际溢出触发，不再按屏宽一刀切
    assert ".table-wrap.is-scrollable::after" in css
    assert "可左右滑动查看" in css
    js = (STATIC / "common.js").read_text(encoding="utf-8")
    assert "scrollWidth > wrap.clientWidth" in js
    assert "is-scrollable" in js
    for name in TABLE_TEMPLATES:
        html = (TEMPLATES / name).read_text(encoding="utf-8")
        assert "common.js" in html, f"{name} 未引入 common.js"


def test_print_hides_scroll_hint():
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    print_block = css.split("@media print")[1]
    assert ".table-wrap::after { display: none !important; }" in print_block


def test_import_confirm_warns_about_blocked_import():
    html = (TEMPLATES / "index.html").read_text(encoding="utf-8")
    assert "即使导入被拦截也无法恢复" in html
    assert "即使导入被拦截，未保存的修改也不会恢复" in html


def test_debug_mode_disabled_by_default():
    source = (ROOT / "app.py").read_text(encoding="utf-8")
    assert 'os.getenv("FLASK_DEBUG") == "1"' in source
    assert "app.run(debug=True)" not in source
