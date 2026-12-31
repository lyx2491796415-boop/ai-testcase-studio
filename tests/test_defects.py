import io
import logging
import sqlite3
from contextlib import contextmanager

import pytest

from app import create_app, get_db, init_db


@pytest.fixture()
def app(tmp_path):
    return create_app(
        {
            "TESTING": True,
            "DATABASE": str(tmp_path / "test-defects.db"),
            "SECRET_KEY": "test-only",
            "AI_TESTCASE_MOCK": True,
        }
    )


@pytest.fixture()
def client(app):
    return app.test_client()


def create_project(client):
    response = client.post("/generate", data={"requirement": "密码错误5次后锁定"})
    return response.headers["Location"].split("project_id=")[-1]


MOCK_TITLES = ("正确输入时功能可用", "必填内容为空时给出提示", "输入处于规格边界")


def mock_rows():
    return [(title, "正常场景", "步骤", "预期") for title in MOCK_TITLES]


def import_csv(client, project_id, rows):
    header = "用例标题,场景类型,操作步骤,预期结果"
    text = "\n".join([header] + [",".join(row) for row in rows]) + "\n"
    data = {"file": (io.BytesIO(text.encode("utf-8-sig")), "cases.csv")}
    return client.post(
        f"/projects/{project_id}/cases/import",
        data=data,
        content_type="multipart/form-data",
    )


def test_import_same_titles_keeps_case_ids_and_defect_closable(app, client):
    project_id = create_project(client)
    defect = create_defect(app, client, project_id)
    with app.app_context():
        ids_before = [
            row["id"] for row in get_db().execute(
                "SELECT id FROM test_cases WHERE project_id = ? ORDER BY id",
                (project_id,),
            ).fetchall()
        ]
    response = import_csv(client, project_id, mock_rows())
    assert response.status_code == 302
    body = client.get(f"/?project_id={project_id}").get_data(as_text=True)
    assert "导入完成：更新 3 条、新增 0 条、删除 0 条。" in body
    with app.app_context():
        ids_after = [
            row["id"] for row in get_db().execute(
                "SELECT id FROM test_cases WHERE project_id = ? ORDER BY id",
                (project_id,),
            ).fetchall()
        ]
    assert ids_after == ids_before
    # 缺陷经新批次复测通过后仍可正常关闭。
    mark_fixed(client, defect)
    new_run_id = create_run(client, project_id)
    save_results(app, client, new_run_id, ["passed", "passed", "passed"])
    close_defect(client, defect, new_run_id)
    assert get_defect(app, defect["id"])["status"] == "closed"


def test_import_blocked_when_deleting_case_with_open_defect(app, client):
    project_id = create_project(client)
    defect = create_defect(app, client, project_id)
    # 只保留后两条，删掉带待处理缺陷的第一条用例。
    rows = [(title, "正常场景", "步骤", "预期") for title in MOCK_TITLES[1:]]
    response = import_csv(client, project_id, rows)
    assert response.status_code == 302
    body = client.get(f"/?project_id={project_id}").get_data(as_text=True)
    assert "仍关联未关闭缺陷" in body
    assert "导入已取消，原有用例未被修改。" in body
    with app.app_context():
        count = get_db().execute(
            "SELECT COUNT(*) AS c FROM test_cases WHERE project_id = ?",
            (project_id,),
        ).fetchone()["c"]
    assert count == 3
    assert get_defect(app, defect["id"])["status"] == "open"


def test_import_blocked_when_renaming_case_with_open_defect(app, client):
    project_id = create_project(client)
    defect = create_defect(app, client, project_id)
    rows = [(MOCK_TITLES[0] + "_改名", "正常场景", "步骤", "预期")]
    rows += [(title, "正常场景", "步骤", "预期") for title in MOCK_TITLES[1:]]
    response = import_csv(client, project_id, rows)
    assert response.status_code == 302
    body = client.get(f"/?project_id={project_id}").get_data(as_text=True)
    assert "仍关联未关闭缺陷" in body
    with app.app_context():
        count = get_db().execute(
            "SELECT COUNT(*) AS c FROM test_cases WHERE project_id = ?",
            (project_id,),
        ).fetchone()["c"]
    assert count == 3
    assert get_defect(app, defect["id"])["status"] == "open"


def test_import_blocked_when_deleting_case_with_fixed_defect(app, client):
    project_id = create_project(client)
    defect = create_defect(app, client, project_id)
    mark_fixed(client, defect)
    rows = [(title, "正常场景", "步骤", "预期") for title in MOCK_TITLES[1:]]
    response = import_csv(client, project_id, rows)
    assert response.status_code == 302
    body = client.get(f"/?project_id={project_id}").get_data(as_text=True)
    assert "仍关联未关闭缺陷" in body
    assert get_defect(app, defect["id"])["status"] == "fixed"


def test_import_allowed_when_deleting_case_with_closed_defect(app, client):
    project_id = create_project(client)
    defect = create_defect(app, client, project_id)
    mark_fixed(client, defect)
    retest_run_id = create_run(client, project_id)
    save_results(app, client, retest_run_id, ["passed", "passed", "passed"])
    close_defect(client, defect, retest_run_id)
    assert get_defect(app, defect["id"])["status"] == "closed"
    rows = [(title, "正常场景", "步骤", "预期") for title in MOCK_TITLES[1:]]
    response = import_csv(client, project_id, rows)
    assert response.status_code == 302
    body = client.get(f"/?project_id={project_id}").get_data(as_text=True)
    assert "导入完成：更新 2 条、新增 0 条、删除 1 条。" in body
    with app.app_context():
        count = get_db().execute(
            "SELECT COUNT(*) AS c FROM test_cases WHERE project_id = ?",
            (project_id,),
        ).fetchone()["c"]
    assert count == 2
    assert get_defect(app, defect["id"])["status"] == "closed"


def test_import_blocked_when_duplicate_title_holds_open_defect(app, client):
    project_id = create_project(client)
    # 造重名旧数据：复制第 0 条为新用例（id 更大），缺陷将挂在这条上。
    with app.app_context():
        db = get_db()
        first = db.execute(
            "SELECT title, category, steps, expected FROM test_cases "
            "WHERE project_id = ? ORDER BY id LIMIT 1",
            (project_id,),
        ).fetchone()
        db.execute(
            "INSERT INTO test_cases (project_id, title, category, steps, expected) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                project_id, first["title"], first["category"],
                first["steps"], first["expected"],
            ),
        )
        db.commit()
    run_id = create_run(client, project_id)
    save_results(
        app, client, run_id,
        ["passed", "passed", "passed", "failed"], {3: "重名用例失败"},
    )
    item = get_run_items(app, run_id)[3]
    client.post(
        f"/run-items/{item['id']}/defects/new",
        data={"title": "重名缺陷", "description": "x"},
    )
    rows = [(title, "正常场景", "步骤", "预期") for title in MOCK_TITLES]
    response = import_csv(client, project_id, rows)
    assert response.status_code == 302
    body = client.get(f"/?project_id={project_id}").get_data(as_text=True)
    assert "仍关联未关闭缺陷" in body
    with app.app_context():
        count = get_db().execute(
            "SELECT COUNT(*) AS c FROM test_cases WHERE project_id = ?",
            (project_id,),
        ).fetchone()["c"]
    assert count == 4


def test_close_does_not_overwrite_when_status_changed(app, client, monkeypatch):
    import app as app_module

    project_id = create_project(client)
    defect = create_defect(app, client, project_id)
    mark_fixed(client, defect)
    new_run_id = create_run(client, project_id)
    save_results(app, client, new_run_id, ["passed", "passed", "passed"])
    original = app_module.list_retest_runs

    def close_then_list(db, current):
        # 模拟并发请求在「校验通过」与「写入」之间先把缺陷关闭。
        db.execute(
            "UPDATE defects SET status = 'closed' WHERE id = ?", (current["id"],)
        )
        db.commit()
        return original(db, current)

    monkeypatch.setattr(app_module, "list_retest_runs", close_then_list)
    response = close_defect(client, defect, new_run_id)
    assert "当前状态不允许该操作" in response.get_data(as_text=True)
    # 后到的关单请求不得覆盖先到者的关闭证据。
    assert get_defect(app, defect["id"])["retest_run_id"] is None


def test_second_open_defect_on_same_case_rejected_by_index(app, client):
    project_id = create_project(client)
    defect = create_defect(app, client, project_id)
    with app.app_context():
        with pytest.raises(sqlite3.IntegrityError):
            get_db().execute(
                "INSERT INTO defects "
                "(project_id, run_id, run_item_id, case_id, title) "
                "VALUES (?, ?, ?, ?, '跨批次重复')",
                (
                    defect["project_id"], defect["run_id"],
                    defect["run_item_id"] + 1000, defect["case_id"],
                ),
            )


def test_register_same_case_in_new_run_is_blocked(app, client):
    project_id = create_project(client)
    defect = create_defect(app, client, project_id)
    new_run_id = create_run(client, project_id)
    save_results(
        app, client, new_run_id, ["failed", "passed", "passed"], {0: "再次失败"}
    )
    item = get_run_items(app, new_run_id)[0]
    response = client.post(
        f"/run-items/{item['id']}/defects/new",
        data={"title": "再次登记", "description": "跨批次"},
        follow_redirects=True,
    )
    assert "该用例已有未关闭缺陷" in response.get_data(as_text=True)
    with app.app_context():
        count = get_db().execute(
            "SELECT COUNT(*) AS c FROM defects WHERE case_id = ?",
            (defect["case_id"],),
        ).fetchone()["c"]
    assert count == 1


def create_run(client, project_id):
    response = client.post(f"/projects/{project_id}/runs")
    return response.headers["Location"].rstrip("/").rsplit("/", 1)[-1]


def get_run_items(app, run_id):
    with app.app_context():
        return get_db().execute(
            "SELECT * FROM test_run_items WHERE run_id = ? ORDER BY id", (run_id,)
        ).fetchall()


def get_defect(app, defect_id):
    with app.app_context():
        return get_db().execute(
            "SELECT * FROM defects WHERE id = ?", (defect_id,)
        ).fetchone()


def save_results(app, client, run_id, statuses, actual_results=None):
    items = get_run_items(app, run_id)
    data = {}
    for index, (item, status) in enumerate(zip(items, statuses)):
        item_id = item["id"]
        data[f"status-{item_id}"] = status
        data[f"actual_result-{item_id}"] = (actual_results or {}).get(index, "")
        data[f"blocked_reason-{item_id}"] = (
            "测试环境不可用" if status == "blocked" else ""
        )
    response = client.post(f"/runs/{run_id}/results", data=data)
    assert response.status_code == 302


def create_defect(app, client, project_id, title="密码错误后未锁定",
                  item_index=0):
    """登记一个缺陷，item_index 指定失败的是快照中第几条用例。"""
    run_id = create_run(client, project_id)
    statuses = ["passed", "passed", "passed"]
    statuses[item_index] = "failed"
    save_results(app, client, run_id, statuses, {item_index: "实际仍可登录"})
    item = get_run_items(app, run_id)[item_index]
    response = client.post(
        f"/run-items/{item['id']}/defects/new",
        data={"title": title, "description": "连续输错后仍可登录"},
    )
    assert response.status_code == 302
    with app.app_context():
        defect = get_db().execute(
            "SELECT * FROM defects WHERE run_item_id = ?", (item["id"],)
        ).fetchone()
    return defect


def test_failed_item_registers_defect_and_run_page_links_it(app, client):
    project_id = create_project(client)
    run_id = create_run(client, project_id)
    save_results(
        app, client, run_id, ["failed", "passed", "passed"], {0: "实际仍可登录"}
    )
    item = get_run_items(app, run_id)[0]

    form = client.get(f"/run-items/{item['id']}/defects/new")
    assert form.status_code == 200
    assert "实际仍可登录" in form.get_data(as_text=True)

    response = client.post(
        f"/run-items/{item['id']}/defects/new",
        data={"title": "  密码错误后未锁定  ", "description": "存在暴力破解风险"},
    )
    assert response.status_code == 302
    defect = get_defect(app, 1)
    assert defect["title"] == "密码错误后未锁定"
    assert defect["description"] == "存在暴力破解风险"
    assert defect["status"] == "open"
    assert defect["run_id"] == int(run_id)
    assert defect["case_id"] == item["case_id"]
    assert defect["retest_after_run_id"] == int(run_id)

    body = client.get(f"/runs/{run_id}").get_data(as_text=True)
    assert "已登记缺陷 #1" in body
    list_body = client.get(f"/projects/{project_id}/defects").get_data(as_text=True)
    assert "密码错误后未锁定" in list_body
    assert "待处理" in list_body


@pytest.mark.parametrize("status", ["passed", "blocked", "not_run"])
def test_only_failed_items_can_register_defect(app, client, status):
    project_id = create_project(client)
    run_id = create_run(client, project_id)
    save_results(app, client, run_id, [status, "passed", "passed"])
    item = get_run_items(app, run_id)[0]

    for method in (client.get, client.post):
        response = method(
            f"/run-items/{item['id']}/defects/new", follow_redirects=True
        )
        assert "请先保存执行结果，再登记缺陷" in response.get_data(as_text=True)
    with app.app_context():
        count = get_db().execute("SELECT COUNT(*) AS c FROM defects").fetchone()["c"]
    assert count == 0


def test_duplicate_registration_is_rejected(app, client):
    project_id = create_project(client)
    defect = create_defect(app, client, project_id)

    response = client.post(
        f"/run-items/{defect['run_item_id']}/defects/new",
        data={"title": "重复登记"},
        follow_redirects=True,
    )

    assert "已登记过缺陷" in response.get_data(as_text=True)
    with app.app_context():
        count = get_db().execute("SELECT COUNT(*) AS c FROM defects").fetchone()["c"]
    assert count == 1


def test_blank_title_returns_400_and_preserves_description(app, client):
    project_id = create_project(client)
    run_id = create_run(client, project_id)
    save_results(
        app, client, run_id, ["failed", "passed", "passed"], {0: "实际仍可登录"}
    )
    item = get_run_items(app, run_id)[0]

    response = client.post(
        f"/run-items/{item['id']}/defects/new",
        data={"title": "   ", "description": "这段描述不能丢"},
    )

    assert response.status_code == 400
    body = response.get_data(as_text=True)
    assert "缺陷标题不能为空" in body
    assert "这段描述不能丢" in body
    with app.app_context():
        count = get_db().execute("SELECT COUNT(*) AS c FROM defects").fetchone()["c"]
    assert count == 0


def test_edit_defect_does_not_rewrite_snapshot_and_escapes_html(app, client):
    project_id = create_project(client)
    defect = create_defect(app, client, project_id)
    item_before = get_run_items(app, defect["run_id"])[0]

    response = client.post(
        f"/defects/{defect['id']}/edit",
        data={"title": "<script>alert(1)</script>", "description": "改写后的描述"},
    )

    assert response.status_code == 302
    updated = get_defect(app, defect["id"])
    assert updated["title"] == "<script>alert(1)</script>"
    assert updated["description"] == "改写后的描述"
    item_after = get_run_items(app, defect["run_id"])[0]
    assert item_after["title"] == item_before["title"]
    assert item_after["actual_result"] == item_before["actual_result"]
    body = client.get(f"/projects/{project_id}/defects").get_data(as_text=True)
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body
    assert "<script>alert(1)</script>" not in body


def mark_fixed(client, defect):
    response = client.post(
        f"/defects/{defect['id']}/status", data={"action": "fixed"}
    )
    assert response.status_code == 302


def close_defect(client, defect, run_id):
    return client.post(
        f"/defects/{defect['id']}/status",
        data={"action": "close", "retest_run_id": run_id},
        follow_redirects=True,
    )


def test_close_requires_new_passed_retest_run(app, client):
    project_id = create_project(client)
    defect = create_defect(app, client, project_id)
    mark_fixed(client, defect)

    # 原发现批次与登记前旧批次都不能作为关闭证据。
    response = close_defect(client, defect, defect["run_id"])
    assert "关闭失败" in response.get_data(as_text=True)
    assert get_defect(app, defect["id"])["status"] == "fixed"

    new_run_id = create_run(client, project_id)
    # 新批次同用例尚未通过时同样不能关闭。
    response = close_defect(client, defect, new_run_id)
    assert "关闭失败" in response.get_data(as_text=True)
    assert get_defect(app, defect["id"])["status"] == "fixed"

    save_results(app, client, new_run_id, ["passed", "passed", "passed"])
    response = close_defect(client, defect, new_run_id)
    assert "缺陷已关闭" in response.get_data(as_text=True)
    closed = get_defect(app, defect["id"])
    assert closed["status"] == "closed"
    assert closed["retest_run_id"] == int(new_run_id)
    assert closed["closed_at"] is not None

    # 已关闭缺陷后续再失败不重开，保持关闭结论。
    third_run_id = create_run(client, project_id)
    save_results(
        app, client, third_run_id, ["failed", "passed", "passed"], {0: "又失败"}
    )
    assert get_defect(app, defect["id"])["status"] == "closed"


def test_fixed_defect_reopens_only_when_same_case_fails(app, client):
    project_id = create_project(client)
    defect = create_defect(app, client, project_id)
    mark_fixed(client, defect)

    other_run_id = create_run(client, project_id)
    # 无关用例失败不影响该缺陷。
    save_results(
        app, client, other_run_id, ["passed", "failed", "passed"], {1: "其他失败"}
    )
    assert get_defect(app, defect["id"])["status"] == "fixed"

    retest_run_id = create_run(client, project_id)
    save_results(
        app, client, retest_run_id, ["failed", "passed", "passed"], {0: "复测仍失败"}
    )
    reopened = get_defect(app, defect["id"])
    assert reopened["status"] == "open"
    assert reopened["retest_run_id"] is None


def test_report_and_list_share_defect_counts(app, client):
    project_id = create_project(client)
    defect = create_defect(app, client, project_id)
    mark_fixed(client, defect)

    report = client.get(f"/projects/{project_id}/report").get_data(as_text=True)
    assert "缺陷汇总" in report
    assert "查看缺陷列表" in report
    list_body = client.get(f"/projects/{project_id}/defects").get_data(as_text=True)
    assert "暂无有效复测批次" in list_body
    assert "已修复" in list_body


def test_get_results_redirects_back_to_run(app, client):
    project_id = create_project(client)
    run_id = create_run(client, project_id)

    response = client.get(f"/runs/{run_id}/results")

    assert response.status_code == 302
    assert response.headers["Location"].endswith(f"/runs/{run_id}")

def test_resaving_original_run_does_not_reopen_fixed_defect(app, client):
    project_id = create_project(client)
    defect = create_defect(app, client, project_id)
    mark_fixed(client, defect)

    # 重存原发现批次（含原失败条目）只是补录历史，不算复测，不能退回。
    save_results(
        app, client, defect["run_id"],
        ["failed", "passed", "passed"], {0: "原批次补录"},
    )
    assert get_defect(app, defect["id"])["status"] == "fixed"

    new_run_id = create_run(client, project_id)
    save_results(
        app, client, new_run_id, ["failed", "passed", "passed"], {0: "复测仍失败"}
    )
    assert get_defect(app, defect["id"])["status"] == "open"
    body = client.get(f"/runs/{new_run_id}").get_data(as_text=True)
    # 退回提示单独用警告样式并点名缺陷，不接在绿色成功消息后面。
    assert 'class="notice warning"' in body
    assert f"缺陷 #{defect['id']}「密码错误后未锁定」因本次复测失败退回待处理" in body
    # 退回后同用例已有未关闭缺陷，新批次失败条目不再提供重复登记入口。
    assert "已登记缺陷 #" in body
    assert ">登记缺陷</a>" not in body


def test_reopened_defect_blocks_duplicate_registration(app, client):
    project_id = create_project(client)
    defect = create_defect(app, client, project_id)
    mark_fixed(client, defect)

    # 复测失败退回后，新批次同用例失败条目应识别为已登记。
    retest_run_id = create_run(client, project_id)
    save_results(
        app, client, retest_run_id,
        ["failed", "passed", "passed"], {0: "复测仍失败"},
    )
    body = client.get(f"/runs/{retest_run_id}").get_data(as_text=True)
    assert f"已登记缺陷 #{defect['id']}" in body
    assert "去缺陷列表处理" in body
    assert ">登记缺陷</a>" not in body

    # 已关闭缺陷不再占用映射，新批次失败可以重新登记。
    fixed_run_id = create_run(client, project_id)
    save_results(app, client, fixed_run_id, ["passed", "passed", "passed"])
    mark_fixed(client, defect)
    response = close_defect(client, defect, fixed_run_id)
    assert "缺陷已关闭" in response.get_data(as_text=True)
    third_run_id = create_run(client, project_id)
    save_results(
        app, client, third_run_id,
        ["failed", "passed", "passed"], {0: "新的失败"},
    )
    body = client.get(f"/runs/{third_run_id}").get_data(as_text=True)
    assert ">登记缺陷</a>" in body


def test_close_rejects_passed_run_created_before_registration(app, client):
    project_id = create_project(client)
    old_run_id = create_run(client, project_id)
    save_results(app, client, old_run_id, ["passed", "passed", "passed"])
    defect = create_defect(app, client, project_id)
    mark_fixed(client, defect)

    response = close_defect(client, defect, old_run_id)

    assert "关闭失败" in response.get_data(as_text=True)
    assert get_defect(app, defect["id"])["status"] == "fixed"


def test_close_rejects_run_from_another_project(app, client):
    project_id = create_project(client)
    defect = create_defect(app, client, project_id)
    mark_fixed(client, defect)
    other_project_id = create_project(client)
    other_run_id = create_run(client, other_project_id)
    save_results(app, client, other_run_id, ["passed", "passed", "passed"])

    response = close_defect(client, defect, other_run_id)

    assert "关闭失败" in response.get_data(as_text=True)
    assert get_defect(app, defect["id"])["status"] == "fixed"


def test_invalid_transitions_and_missing_defect_are_handled(app, client):
    project_id = create_project(client)
    defect = create_defect(app, client, project_id)

    # open 不能直接关闭，非法 action 也不能改变状态。
    response = close_defect(client, defect, defect["run_id"])
    assert "当前状态不允许该操作" in response.get_data(as_text=True)
    response = client.post(
        f"/defects/{defect['id']}/status",
        data={"action": "destroy"},
        follow_redirects=True,
    )
    assert "当前状态不允许该操作" in response.get_data(as_text=True)
    assert get_defect(app, defect["id"])["status"] == "open"

    response = client.post(
        "/defects/999/status", data={"action": "fixed"}, follow_redirects=True
    )
    assert "缺陷不存在" in response.get_data(as_text=True)

    # 已关闭后不能退回已修复。
    mark_fixed(client, defect)
    new_run_id = create_run(client, project_id)
    save_results(app, client, new_run_id, ["passed", "passed", "passed"])
    close_defect(client, defect, new_run_id)
    response = client.post(
        f"/defects/{defect['id']}/status",
        data={"action": "fixed"},
        follow_redirects=True,
    )
    assert "当前状态不允许该操作" in response.get_data(as_text=True)
    assert get_defect(app, defect["id"])["status"] == "closed"


def test_edit_blank_title_returns_400_without_overwriting(app, client):
    project_id = create_project(client)
    defect = create_defect(app, client, project_id, title="原标题")

    response = client.post(
        f"/defects/{defect['id']}/edit",
        data={"title": "   ", "description": "新描述"},
    )

    assert response.status_code == 400
    assert "缺陷标题不能为空" in response.get_data(as_text=True)
    assert "新描述" in response.get_data(as_text=True)
    unchanged = get_defect(app, defect["id"])
    assert unchanged["title"] == "原标题"
    assert unchanged["description"] == "连续输错后仍可登录"


def test_defect_counts_are_exact_with_mixed_statuses(app, client):
    project_id = create_project(client)
    # 同用例未关闭缺陷不允许重复登记，三个缺陷分别落在不同用例上。
    first = create_defect(app, client, project_id, title="缺陷一", item_index=0)
    second = create_defect(app, client, project_id, title="缺陷二", item_index=1)
    third = create_defect(app, client, project_id, title="缺陷三", item_index=2)
    # 先建完全部缺陷再标记，避免标记后新批次的失败触发正常退回。
    mark_fixed(client, second)
    mark_fixed(client, third)
    new_run_id = create_run(client, project_id)
    save_results(app, client, new_run_id, ["passed", "passed", "passed"])
    close_defect(client, third, new_run_id)
    assert get_defect(app, first["id"])["status"] == "open"

    for path in (f"/projects/{project_id}/defects", f"/projects/{project_id}/report"):
        body = client.get(path).get_data(as_text=True)
        assert "<b>3</b><span>缺陷总数</span>" in body
        assert "<b>1</b><span>待处理</span>" in body
        assert "<b>1</b><span>已修复</span>" in body
        assert "<b>1</b><span>已关闭</span>" in body


def test_register_rejected_when_case_has_open_defect(app, client):
    project_id = create_project(client)
    defect = create_defect(app, client, project_id)

    # 同用例在新批次再次失败，服务端同样拒绝重复登记（绕过页面入口）。
    run_id = create_run(client, project_id)
    save_results(
        app, client, run_id, ["failed", "passed", "passed"], {0: "再次失败"}
    )
    item = get_run_items(app, run_id)[0]
    response = client.post(
        f"/run-items/{item['id']}/defects/new",
        data={"title": "重复登记", "description": "绕过页面"},
        follow_redirects=True,
    )
    assert f"该用例已有未关闭缺陷 #{defect['id']}" in response.get_data(
        as_text=True
    )
    with app.app_context():
        count = get_db().execute(
            "SELECT COUNT(*) AS c FROM defects WHERE case_id = ?",
            (defect["case_id"],),
        ).fetchone()["c"]
    assert count == 1

    # GET 表单页同样被拦截，不给重复登记入口。
    response = client.get(
        f"/run-items/{item['id']}/defects/new", follow_redirects=True
    )
    assert "该用例已有未关闭缺陷" in response.get_data(as_text=True)


def test_close_rejects_passed_run_created_before_registration(app, client):
    project_id = create_project(client)
    # 先失败建发现批次，再建一个通过批次，最后才登记缺陷：
    # 登记时基线取当时最新批次，登记前建好的通过批次不能作为关闭证据。
    run_id = create_run(client, project_id)
    save_results(
        app, client, run_id, ["failed", "passed", "passed"], {0: "发现失败"}
    )
    item = get_run_items(app, run_id)[0]
    passed_run_id = create_run(client, project_id)
    save_results(app, client, passed_run_id, ["passed", "passed", "passed"])
    response = client.post(
        f"/run-items/{item['id']}/defects/new",
        data={"title": "发现后才登记", "description": "验证基线"},
    )
    assert response.status_code == 302
    defect = get_defect(app, 1)
    assert defect["retest_after_run_id"] == int(passed_run_id)

    mark_fixed(client, defect)
    response = close_defect(client, defect, passed_run_id)
    assert "关闭失败" in response.get_data(as_text=True)
    assert get_defect(app, defect["id"])["status"] == "fixed"


def test_retest_dropdown_lists_candidate_runs(app, client):
    project_id = create_project(client)
    defect = create_defect(app, client, project_id)
    mark_fixed(client, defect)

    new_run_id = create_run(client, project_id)
    save_results(app, client, new_run_id, ["passed", "passed", "passed"])
    body = client.get(f"/projects/{project_id}/defects").get_data(as_text=True)

    assert "暂无有效复测批次" not in body
    assert f'<option value="{new_run_id}">复测批次 #{new_run_id}' in body
    assert "（UTC）" in body


def test_run_item_unique_constraint_blocks_double_insert(app, client):
    # 并发双击等极端场景由 run_item_id 唯一约束兜底，不产生双缺陷。
    project_id = create_project(client)
    defect = create_defect(app, client, project_id)
    with app.app_context():
        with pytest.raises(sqlite3.IntegrityError):
            get_db().execute(
                "INSERT INTO defects "
                "(project_id, run_id, run_item_id, case_id, title) "
                "VALUES (?, ?, ?, ?, '并发重复')",
                (
                    defect["project_id"], defect["run_id"],
                    defect["run_item_id"], defect["case_id"],
                ),
            )


def test_fixed_defect_not_reopened_by_blocked_or_not_run(app, client):
    project_id = create_project(client)
    defect = create_defect(app, client, project_id)
    mark_fixed(client, defect)

    new_run_id = create_run(client, project_id)
    save_results(app, client, new_run_id, ["blocked", "passed", "passed"])
    assert get_defect(app, defect["id"])["status"] == "fixed"
    save_results(app, client, new_run_id, ["not_run", "passed", "passed"])
    assert get_defect(app, defect["id"])["status"] == "fixed"

def test_open_defect_baseline_advances_on_new_failure(app, client):
    project_id = create_project(client)
    defect = create_defect(app, client, project_id)

    # 待处理期间先出现通过批次，随后同用例再次失败，基线应随之前移。
    passed_run_id = create_run(client, project_id)
    save_results(app, client, passed_run_id, ["passed", "passed", "passed"])
    failed_run_id = create_run(client, project_id)
    save_results(
        app, client, failed_run_id,
        ["failed", "passed", "passed"], {0: "问题复现"},
    )
    defect = get_defect(app, defect["id"])
    assert defect["status"] == "open"
    assert defect["retest_after_run_id"] == int(failed_run_id)

    # 标记已修复后，失败之前的通过批次不能作为关闭证据。
    mark_fixed(client, defect)
    response = close_defect(client, defect, passed_run_id)
    assert "关闭失败" in response.get_data(as_text=True)
    assert "所选批次无效" in response.get_data(as_text=True)
    assert get_defect(app, defect["id"])["status"] == "fixed"

    # 失败之后新建且同用例通过的批次可以关闭。
    new_run_id = create_run(client, project_id)
    save_results(app, client, new_run_id, ["passed", "passed", "passed"])
    response = close_defect(client, defect, new_run_id)
    assert "缺陷已关闭" in response.get_data(as_text=True)


def test_reopen_advances_retest_baseline(app, client):
    project_id = create_project(client)
    defect = create_defect(app, client, project_id)
    mark_fixed(client, defect)

    # 登记后先出现一次通过批次，随后新批次复测失败导致退回。
    passed_run_id = create_run(client, project_id)
    save_results(app, client, passed_run_id, ["passed", "passed", "passed"])
    failed_run_id = create_run(client, project_id)
    save_results(
        app, client, failed_run_id,
        ["failed", "passed", "passed"], {0: "复测仍失败"},
    )
    reopened = get_defect(app, defect["id"])
    assert reopened["status"] == "open"
    # 基线前移到失败批次：失败之前的通过批次不再能作为关闭证据。
    assert reopened["retest_after_run_id"] == int(failed_run_id)

    mark_fixed(client, reopened)
    response = close_defect(client, reopened, passed_run_id)
    assert "关闭失败" in response.get_data(as_text=True)
    assert get_defect(app, defect["id"])["status"] == "fixed"

    # 重存同一失败批次不重复退回（基线已等于该批次）。
    save_results(
        app, client, failed_run_id,
        ["failed", "passed", "passed"], {0: "重存仍失败"},
    )
    assert get_defect(app, defect["id"])["status"] == "fixed"

    # 只有失败之后新建且同用例通过的批次才能关闭。
    new_run_id = create_run(client, project_id)
    save_results(app, client, new_run_id, ["passed", "passed", "passed"])
    response = close_defect(client, reopened, new_run_id)
    assert "缺陷已关闭" in response.get_data(as_text=True)
    assert get_defect(app, defect["id"])["status"] == "closed"

def test_register_defect_blocked_after_case_deleted(app, client):
    project_id = create_project(client)
    run_id = create_run(client, project_id)
    save_results(app, client, run_id, ["failed", "passed", "passed"], {0: "失败"})
    item = get_run_items(app, run_id)[0]
    # 该用例当时没有缺陷，导入删掉它会放行。
    import_csv(
        client, project_id,
        [(title, "正常场景", "步骤", "预期") for title in MOCK_TITLES[1:]],
    )
    body = client.get(f"/runs/{run_id}").get_data(as_text=True)
    assert "该用例已被删除，无法登记缺陷。" in body
    assert "登记缺陷</a>" not in body
    response = client.post(
        f"/run-items/{item['id']}/defects/new",
        data={"title": "孤儿", "description": "快照仍在"},
        follow_redirects=True,
    )
    assert "该用例已被删除" in response.get_data(as_text=True)
    with app.app_context():
        count = get_db().execute("SELECT COUNT(*) AS c FROM defects").fetchone()["c"]
    assert count == 0


def test_register_defect_blocked_when_case_deleted_before_write(app, client, monkeypatch):
    import app as app_module

    project_id = create_project(client)
    run_id = create_run(client, project_id)
    save_results(app, client, run_id, ["failed", "passed", "passed"], {0: "失败"})
    item = get_run_items(app, run_id)[0]
    real_transaction = app_module.immediate_transaction

    @contextmanager
    def import_committed_first(db):
        # 登记请求拿到写锁时，导入已经把该用例删除并提交。
        with real_transaction(db) as tx:
            db.execute("DELETE FROM test_cases WHERE id = ?", (item["case_id"],))
            yield tx

    monkeypatch.setattr(app_module, "immediate_transaction", import_committed_first)
    response = client.post(
        f"/run-items/{item['id']}/defects/new",
        data={"title": "孤儿", "description": "并发交错"},
        follow_redirects=True,
    )
    assert "该用例已被删除" in response.get_data(as_text=True)
    with app.app_context():
        count = get_db().execute("SELECT COUNT(*) AS c FROM defects").fetchone()["c"]
    assert count == 0


def test_init_db_tolerates_duplicate_open_defects(app, client):
    project_id = create_project(client)
    defect = create_defect(app, client, project_id)
    with app.app_context():
        db = get_db()
        db.execute("DROP INDEX IF EXISTS idx_defects_case_open")
        # 老库里竞态遗留：同一用例两条未关闭缺陷。
        db.execute(
            "INSERT INTO defects "
            "(project_id, run_id, run_item_id, case_id, title) "
            "VALUES (?, ?, ?, ?, '旧库重复')",
            (
                defect["project_id"], defect["run_id"],
                defect["run_item_id"] + 1000, defect["case_id"],
            ),
        )
        db.commit()
        init_db()
        index = db.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'index' AND name = 'idx_defects_case_open'"
        ).fetchone()
    assert index is None


def test_init_db_duplicate_warning_names_cause_and_cleanup(app, client, caplog):
    project_id = create_project(client)
    defect = create_defect(app, client, project_id)
    with app.app_context():
        db = get_db()
        db.execute("DROP INDEX IF EXISTS idx_defects_case_open")
        db.execute(
            "INSERT INTO defects (project_id, run_id, run_item_id, case_id, title) "
            "VALUES (?, ?, ?, ?, '告警重复')",
            (
                defect["project_id"], defect["run_id"],
                defect["run_item_id"] + 1000, defect["case_id"],
            ),
        )
        db.commit()
        with caplog.at_level(logging.WARNING, logger="app"):
            init_db()

    # 重复数据的告警要带上异常原文和清理办法，运维才能照着处理。
    assert "多条未关闭缺陷" in caplog.text
    assert "UNIQUE" in caplog.text
    assert "清理前请先备份" in caplog.text


def test_init_db_index_failure_other_than_duplicates_is_distinguished(app, caplog, monkeypatch):
    import app as app_module

    with app.app_context():
        real_db = get_db()

        class FailingIndexConnection:
            """sqlite3.Connection 不可打补丁，用代理只让建索引这一步失败。"""

            def __getattr__(self, name):
                return getattr(real_db, name)

            def execute(self, sql, *args, **kwargs):
                if "idx_defects_case_open" in sql:
                    raise sqlite3.OperationalError("disk I/O error")
                return real_db.execute(sql, *args, **kwargs)

        monkeypatch.setattr(app_module, "get_db", lambda: FailingIndexConnection())
        with caplog.at_level(logging.WARNING, logger="app"):
            init_db()

    # 磁盘、权限等原因建不了索引时，不能被误报成「数据重复」。
    assert "disk I/O error" in caplog.text
    assert "多条未关闭缺陷" not in caplog.text


def test_immediate_transaction_rolls_back_on_error(app):
    from app import immediate_transaction

    with app.app_context():
        db = get_db()
        before = db.execute("SELECT COUNT(*) AS c FROM projects").fetchone()["c"]
        original_level = db.isolation_level
        with pytest.raises(RuntimeError):
            with immediate_transaction(db):
                db.execute("INSERT INTO projects (requirement) VALUES ('不应落库')")
                raise RuntimeError("模拟写入失败")
        after = db.execute("SELECT COUNT(*) AS c FROM projects").fetchone()["c"]
        assert after == before
        assert db.isolation_level == original_level