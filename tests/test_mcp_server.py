import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
import mcp_server


@pytest.fixture()
def isolated_env(tmp_path, monkeypatch):
    db_path = tmp_path / "mcp.db"
    monkeypatch.setenv("MCP_DATABASE", str(db_path))
    monkeypatch.setenv("AI_TESTCASE_MOCK", "1")
    monkeypatch.setattr(mcp_server, "_app", None)
    yield db_path
    monkeypatch.setattr(mcp_server, "_app", None)


def test_generate_creates_project_and_list_roundtrip(isolated_env):
    result = mcp_server._generate_testcases("正确手机号和密码可以登录")
    assert "已创建" in result
    listing = mcp_server._list_projects()
    assert "#1" in listing
    assert "正确手机号和密码可以登录" in listing
    cases = mcp_server._get_project_cases(1)
    assert "[正常场景]" in cases
    assert "步骤：" in cases and "预期：" in cases


def test_missing_project_and_empty_lists(isolated_env):
    assert "不存在" in mcp_server._get_project_cases(99)
    assert "还没有缺陷" in mcp_server._list_defects(99)
    assert "还没有项目" in mcp_server._list_projects()


def test_missing_project_report(isolated_env):
    assert "不存在" in mcp_server._get_run_report(99)


def test_generate_rejects_empty_requirement(isolated_env):
    assert "请提供" in mcp_server._generate_testcases("  ")


def test_generate_error_without_key(monkeypatch, isolated_env):
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    monkeypatch.delenv("BAILIAN_API_KEY", raising=False)
    monkeypatch.delenv("AI_TESTCASE_MOCK", raising=False)
    result = mcp_server._generate_testcases("某需求")
    assert "生成失败" in result


def test_report_after_run_flow(isolated_env, tmp_path):
    # 用 Flask test client 走一遍建批次录结果，再验 MCP 报告汇总
    mcp_server._generate_testcases("登录功能测试")
    app = mcp_server.get_app()
    client = app.test_client()
    client.post("/projects/1/runs")
    with app.app_context():
        from app import get_db

        items = get_db().execute(
            "SELECT id, status FROM test_run_items WHERE run_id = 1 ORDER BY id"
        ).fetchall()
    data = {}
    for item in items:
        data[f"status-{item['id']}"] = "passed"
        data[f"actual_result-{item['id']}"] = ""
        data[f"blocked_reason-{item['id']}"] = ""
    client.post("/runs/1/results", data=data)
    report = mcp_server._get_run_report(1)
    assert "批次 #1" in report
    assert "100%" in report
    assert "待处理 0" in report
