import csv
import io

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


def test_history_list_shows_past_projects(client):
    project_id = create_project(client)
    page = client.get("/")
    assert "历史项目" in page.get_data(as_text=True)
    assert "正确手机号和密码可以登录" in page.get_data(as_text=True)
    assert f"/?project_id={project_id}" in page.get_data(as_text=True)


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