import io
from pathlib import Path

import pytest

from app import create_app, get_db

ROOT = Path(__file__).parent.parent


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


def test_export_csv_neutralizes_at_prefix(app, client):
    project_id = create_project(client)
    with app.app_context():
        db = get_db()
        db.execute(
            "UPDATE test_cases SET steps = '@高危操作' WHERE project_id = ?",
            (project_id,),
        )
        db.commit()
    text = client.get(f"/projects/{project_id}/export").get_data(as_text=True)
    assert "'@高危操作" in text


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


def test_narrow_screen_scroll_hint_exists():
    css = (ROOT / "static" / "style.css").read_text(encoding="utf-8")
    assert ".table-wrap::after" in css
    assert "可左右滑动查看" in css


def test_import_confirm_warns_about_blocked_import():
    html = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
    assert "即使导入被拦截也无法恢复" in html
    assert "即使导入被拦截，未保存的修改也不会恢复" in html
