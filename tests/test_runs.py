import pytest

from app import create_app, get_db


@pytest.fixture()
def app(tmp_path):
    return create_app(
        {
            "TESTING": True,
            "DATABASE": str(tmp_path / "test-runs.db"),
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


def create_run(client, project_id):
    response = client.post(f"/projects/{project_id}/runs")
    assert response.status_code == 302
    return response.headers["Location"].rstrip("/").rsplit("/", 1)[-1]


def count_rows(app, table):
    with app.app_context():
        return get_db().execute(f"SELECT COUNT(*) AS c FROM {table}").fetchone()["c"]


def test_create_run_snapshots_cases_and_displays_readonly_items(app, client):
    project_id = create_project(client)
    index_body = client.get(f"/?project_id={project_id}").get_data(as_text=True)
    assert f'action="/projects/{project_id}/runs"' in index_body

    run_id = create_run(client, project_id)

    with app.app_context():
        db = get_db()
        cases = db.execute(
            """
            SELECT id, title, category, steps, expected
            FROM test_cases WHERE project_id = ? ORDER BY id
            """,
            (project_id,),
        ).fetchall()
        items = db.execute(
            "SELECT * FROM test_run_items WHERE run_id = ? ORDER BY id", (run_id,)
        ).fetchall()
    assert len(items) == len(cases) == 3
    assert [item["case_id"] for item in items] == [case["id"] for case in cases]
    assert [item["title"] for item in items] == [case["title"] for case in cases]
    assert [item["category"] for item in items] == [case["category"] for case in cases]
    assert [item["steps"] for item in items] == [case["steps"] for case in cases]
    assert [item["expected"] for item in items] == [case["expected"] for case in cases]
    assert all(item["status"] == "not_run" for item in items)
    assert all(item["actual_result"] == "" for item in items)
    assert all(item["blocked_reason"] == "" for item in items)

    body = client.get(f"/runs/{run_id}").get_data(as_text=True)
    assert "执行批次" in body
    assert "只读用例快照" in body
    assert body.count("未执行") >= len(cases)
    assert 'name="status"' not in body


def test_run_snapshots_survive_case_edits_and_new_run_uses_new_text(app, client):
    project_id = create_project(client)
    first_run_id = create_run(client, project_id)

    with app.app_context():
        db = get_db()
        first_case = db.execute(
            "SELECT id FROM test_cases WHERE project_id = ? ORDER BY id LIMIT 1",
            (project_id,),
        ).fetchone()
        db.execute(
            "UPDATE test_cases SET title = ? WHERE id = ?",
            ("修改后的用例标题", first_case["id"]),
        )
        db.commit()

    second_run_id = create_run(client, project_id)

    with app.app_context():
        db = get_db()
        first_title = db.execute(
            """
            SELECT title FROM test_run_items
            WHERE run_id = ? AND case_id = ?
            """,
            (first_run_id, first_case["id"]),
        ).fetchone()["title"]
        second_title = db.execute(
            """
            SELECT title FROM test_run_items
            WHERE run_id = ? AND case_id = ?
            """,
            (second_run_id, first_case["id"]),
        ).fetchone()["title"]
    assert first_title == "正确输入时功能可用"
    assert second_title == "修改后的用例标题"
    assert count_rows(app, "test_runs") == 2
    assert count_rows(app, "test_run_items") == 6


def test_create_run_rejects_project_without_cases(app, client):
    with app.app_context():
        db = get_db()
        cursor = db.execute(
            "INSERT INTO projects (requirement) VALUES (?)", ("空项目",)
        )
        project_id = cursor.lastrowid
        db.commit()

    response = client.post(f"/projects/{project_id}/runs", follow_redirects=True)

    assert response.status_code == 200
    assert "该项目还没有测试用例" in response.get_data(as_text=True)
    assert count_rows(app, "test_runs") == 0
    assert count_rows(app, "test_run_items") == 0


def test_create_run_rejects_missing_project(app, client):
    response = client.post("/projects/999/runs", follow_redirects=True)

    assert response.status_code == 200
    assert "项目不存在" in response.get_data(as_text=True)
    assert count_rows(app, "test_runs") == 0


def test_view_missing_run_redirects_with_readable_error(client):
    response = client.get("/runs/999", follow_redirects=True)

    assert response.status_code == 200
    assert "执行批次不存在" in response.get_data(as_text=True)