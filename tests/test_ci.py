from pathlib import Path

ROOT = Path(__file__).parent.parent


def test_ci_workflow_exists_and_runs_pytest():
    workflow = (ROOT / ".github" / "workflows" / "test.yml").read_text(encoding="utf-8")
    # 关键步骤齐全：依赖安装、浏览器安装、全量测试
    assert "requirements-dev.txt" in workflow
    assert "playwright install" in workflow
    assert "python -m pytest" in workflow
    # 触发条件：push 到 main
    assert "branches: [main]" in workflow
