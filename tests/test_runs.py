import pytest

from app import build_run_summary, create_app, get_db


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


def get_run_items(app, run_id):
    with app.app_context():
        return get_db().execute(
            "SELECT * FROM test_run_items WHERE run_id = ? ORDER BY id", (run_id,)
        ).fetchall()


def build_result_data(items, statuses, actual_results=None, blocked_reasons=None):
    actual_results = actual_results or {}
    blocked_reasons = blocked_reasons or {}
    data = {}
    for index, (item, status) in enumerate(zip(items, statuses)):
        item_id = item["id"]
        data[f"status-{item_id}"] = status
        data[f"actual_result-{item_id}"] = actual_results.get(index, "")
        data[f"blocked_reason-{item_id}"] = blocked_reasons.get(index, "")
    return data


def test_create_run_snapshots_cases_and_displays_items(app, client):
    project_id = create_project(client)
    index_body = client.get(f"/?project_id={project_id}").get_data(as_text=True)
    assert f'action="/projects/{project_id}/runs"' in index_body
    assert 'class="secondary" type="submit">创建执行批次' in index_body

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
    assert "（UTC）" in body
    assert 'class="active"' not in body
    assert body.count("未执行") >= len(cases)
    assert body.count('name="status-') == len(cases)
    assert "保存执行结果" in body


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

def test_save_run_results_updates_statuses_and_release_summary(app, client):
    project_id = create_project(client)
    run_id = create_run(client, project_id)
    items_before = get_run_items(app, run_id)
    data = build_result_data(
        items_before,
        ["passed", "failed", "blocked"],
        actual_results={1: "实际返回 500"},
        blocked_reasons={1: "失败状态不应保留此字段", 2: "测试环境不可用"},
    )

    response = client.post(f"/runs/{run_id}/results", data=data)

    assert response.status_code == 302
    assert response.headers["Location"].endswith(f"/runs/{run_id}")
    items_after = get_run_items(app, run_id)
    assert [item["status"] for item in items_after] == ["passed", "failed", "blocked"]
    assert items_after[1]["actual_result"] == "实际返回 500"
    assert items_after[1]["blocked_reason"] == ""
    assert items_after[2]["blocked_reason"] == "测试环境不可用"
    assert [item["title"] for item in items_after] == [
        item["title"] for item in items_before
    ]

    body = client.get(f"/runs/{run_id}").get_data(as_text=True)
    assert "存在失败或阻塞用例，不建议发布。" in body
    assert "33%" in body
    assert "执行结果已保存。" in body


def test_save_run_all_passed_shows_release_review_message(app, client):
    project_id = create_project(client)
    run_id = create_run(client, project_id)
    items = get_run_items(app, run_id)
    data = build_result_data(items, ["passed", "passed", "passed"])

    response = client.post(f"/runs/{run_id}/results", data=data)

    assert response.status_code == 302
    body = client.get(f"/runs/{run_id}").get_data(as_text=True)
    assert "全部用例已通过，可以进入发布复核。" in body
    assert "100%" in body
    assert all(item["status"] == "passed" for item in get_run_items(app, run_id))


@pytest.mark.parametrize(
    ("status", "message"),
    [
        ("failed", "必须填写实际结果"),
        ("blocked", "必须填写阻塞原因"),
    ],
)
def test_save_run_requires_evidence_and_avoids_partial_updates(
    app, client, status, message
):
    project_id = create_project(client)
    run_id = create_run(client, project_id)
    items = get_run_items(app, run_id)
    data = build_result_data(items, ["passed", status, "passed"])

    response = client.post(f"/runs/{run_id}/results", data=data)

    body = response.get_data(as_text=True)
    assert response.status_code == 400
    assert "CASE 02" in body
    assert message in body
    assert "本次修改尚未保存" in body
    assert all(item["status"] == "not_run" for item in get_run_items(app, run_id))


def test_save_run_validation_preserves_draft_inputs(app, client):
    project_id = create_project(client)
    run_id = create_run(client, project_id)
    items = get_run_items(app, run_id)
    data = build_result_data(
        items,
        ["passed", "failed", "blocked"],
        actual_results={0: "CASE 01 的未保存草稿", 1: ""},
        blocked_reasons={2: "短信网关超时"},
    )

    response = client.post(f"/runs/{run_id}/results", data=data)

    body = response.get_data(as_text=True)
    assert response.status_code == 400
    # 校验失败不再 302，其他用例的草稿与选中状态都要留在表单里。
    assert "CASE 01 的未保存草稿" in body
    assert "短信网关超时" in body
    assert '<option value="passed" selected>' in body
    assert '<option value="failed" selected>' in body
    assert '<option value="blocked" selected>' in body
    assert all(item["status"] == "not_run" for item in get_run_items(app, run_id))


def test_save_run_rejects_invalid_status_without_partial_updates(app, client):
    project_id = create_project(client)
    run_id = create_run(client, project_id)
    items = get_run_items(app, run_id)
    data = build_result_data(items, ["passed", "invalid", "passed"])

    response = client.post(f"/runs/{run_id}/results", data=data)

    assert response.status_code == 400
    assert "执行状态无效" in response.get_data(as_text=True)
    assert all(item["status"] == "not_run" for item in get_run_items(app, run_id))


def test_save_run_rejects_incomplete_form_without_resetting_results(app, client):
    project_id = create_project(client)
    run_id = create_run(client, project_id)
    items = get_run_items(app, run_id)
    data = build_result_data(items, ["passed", "passed", "passed"])
    data.pop(f"status-{items[1]['id']}")

    response = client.post(f"/runs/{run_id}/results", data=data)

    assert response.status_code == 400
    assert "执行状态无效" in response.get_data(as_text=True)
    assert all(item["status"] == "not_run" for item in get_run_items(app, run_id))


def test_save_run_clears_irrelevant_result_fields(app, client):
    project_id = create_project(client)
    run_id = create_run(client, project_id)
    items = get_run_items(app, run_id)
    failed_data = build_result_data(
        items,
        ["failed", "not_run", "not_run"],
        actual_results={0: "实际失败"},
        blocked_reasons={0: "不应保留"},
    )
    client.post(f"/runs/{run_id}/results", data=failed_data)
    failed_item = get_run_items(app, run_id)[0]
    assert failed_item["actual_result"] == "实际失败"
    assert failed_item["blocked_reason"] == ""

    not_run_data = build_result_data(
        items,
        ["not_run", "not_run", "not_run"],
        actual_results={0: "不应保留"},
        blocked_reasons={0: "也不应保留"},
    )
    client.post(f"/runs/{run_id}/results", data=not_run_data)
    not_run_item = get_run_items(app, run_id)[0]
    assert not_run_item["actual_result"] == ""
    assert not_run_item["blocked_reason"] == ""


def test_save_run_does_not_touch_another_run(app, client):
    project_id = create_project(client)
    first_run_id = create_run(client, project_id)
    second_run_id = create_run(client, project_id)
    first_items = get_run_items(app, first_run_id)
    data = build_result_data(first_items, ["passed", "passed", "passed"])

    response = client.post(f"/runs/{first_run_id}/results", data=data)

    assert response.status_code == 302
    assert all(item["status"] == "passed" for item in get_run_items(app, first_run_id))
    assert all(item["status"] == "not_run" for item in get_run_items(app, second_run_id))


def test_save_results_for_missing_run_shows_readable_error(client):
    response = client.post("/runs/999/results", data={}, follow_redirects=True)

    assert response.status_code == 200
    assert "执行批次不存在" in response.get_data(as_text=True)

def test_pass_rate_rounds_down_and_caps_at_99_unless_all_passed():
    # 199/200 若四舍五入会显示 100%，与"不建议发布"结论冲突。
    summary = build_run_summary(200, 199, 1, 0, 0)
    assert summary["pass_rate"] == 99
    assert summary["release_message"] == "存在失败或阻塞用例，不建议发布。"
    assert build_run_summary(200, 200, 0, 0, 0)["pass_rate"] == 100
    # IEEE-754 下 29/100*100=28.999…，必须走整数运算，不能错算成 28。
    assert build_run_summary(100, 29, 0, 0, 71)["pass_rate"] == 29
    assert build_run_summary(100, 58, 0, 0, 42)["pass_rate"] == 58
    assert build_run_summary(3, 1, 1, 1, 0)["pass_rate"] == 33
    assert build_run_summary(3, 2, 0, 0, 1)["pass_rate"] == 66
    assert build_run_summary(0, 0, 0, 0, 0)["pass_rate"] == 0
    assert build_run_summary(3, 0, 0, 0, 3)["pass_rate"] == 0


def save_mixed_results(client, app, run_id):
    items = get_run_items(app, run_id)
    data = build_result_data(
        items,
        ["passed", "failed", "blocked"],
        actual_results={1: "实际返回 500"},
        blocked_reasons={2: "测试环境不可用"},
    )
    response = client.post(f"/runs/{run_id}/results", data=data)
    assert response.status_code == 302


def test_index_lists_run_history_with_progress_and_links(app, client):
    project_id = create_project(client)
    run_id = create_run(client, project_id)
    save_mixed_results(client, app, run_id)

    body = client.get(f"/?project_id={project_id}").get_data(as_text=True)

    assert "历史执行批次" in body
    assert f'href="/runs/{run_id}"' in body
    assert "存在失败或阻塞用例，不建议发布。" in body
    assert "33%" in body


def test_report_includes_manual_run_summary_and_release_conclusion(app, client):
    project_id = create_project(client)
    run_id = create_run(client, project_id)
    save_mixed_results(client, app, run_id)

    body = client.get(f"/projects/{project_id}/report").get_data(as_text=True)

    assert "手工执行汇总" in body
    assert f'href="/runs/{run_id}"' in body
    assert "存在失败或阻塞用例，不建议发布。" in body
    assert "33%" in body


def test_report_without_runs_shows_empty_tip(client):
    project_id = create_project(client)

    body = client.get(f"/projects/{project_id}/report").get_data(as_text=True)

    assert "手工执行汇总" in body
    assert "还没有执行批次" in body