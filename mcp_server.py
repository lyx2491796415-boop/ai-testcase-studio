"""测例工坊 MCP Server：把核心测试管理能力暴露为 MCP 工具。

供支持 MCP 的 AI 客户端（Claude、Cursor 等）直接调用：生成用例、查项目、
查用例明细、查缺陷、拿执行报告。独立进程直读同一 SQLite，与网页版互不依赖。

启动：python mcp_server.py（stdio 传输）；客户端配置示例见 README「MCP 接入」。
"""
import os

from dotenv import load_dotenv

load_dotenv()

from mcp.server.fastmcp import FastMCP

from app import build_run_summary, create_app, generate_cases, get_db

mcp = FastMCP("testcase-studio")

_app = None


def get_app():
    """惰性创建应用：保持模块导入无副作用；数据库路径可用 MCP_DATABASE 覆盖。"""
    global _app
    if _app is None:
        test_config = {}
        if os.getenv("MCP_DATABASE"):
            test_config["DATABASE"] = os.getenv("MCP_DATABASE")
        _app = create_app(test_config or None)
    return _app


def _generate_testcases(requirement):
    requirement = (requirement or "").strip()
    if not requirement:
        return "请提供要测试的功能需求。"
    app = get_app()
    with app.app_context():
        # generate_cases 读取 current_app 的 mock 配置，必须在应用上下文内调用。
        try:
            cases = generate_cases(requirement)
        except (RuntimeError, ValueError) as exc:
            return f"生成失败：{exc}"
        db = get_db()
        cursor = db.execute(
            "INSERT INTO projects (requirement) VALUES (?)", (requirement,)
        )
        project_id = cursor.lastrowid
        for case in cases:
            db.execute(
                "INSERT INTO test_cases (project_id, title, category, steps, expected)"
                " VALUES (?, ?, ?, ?, ?)",
                (
                    project_id,
                    case["title"],
                    case["category"],
                    case["steps"],
                    case["expected"],
                ),
            )
        db.commit()
    lines = [f"项目 #{project_id} 已创建，共 {len(cases)} 条用例："]
    for index, case in enumerate(cases, start=1):
        lines.append(f"{index}. [{case['category']}] {case['title']}")
    return "\n".join(lines)


def _list_projects():
    app = get_app()
    with app.app_context():
        db = get_db()
        rows = db.execute(
            "SELECT p.id, p.requirement, COUNT(c.id) AS case_count"
            " FROM projects p LEFT JOIN test_cases c ON c.project_id = p.id"
            " GROUP BY p.id ORDER BY p.id DESC"
        ).fetchall()
        if not rows:
            return "还没有项目。"
        return "\n".join(
            f"#{row['id']}（{row['case_count']} 条用例）{row['requirement'][:40]}"
            for row in rows
        )


def _get_project_cases(project_id):
    app = get_app()
    with app.app_context():
        db = get_db()
        project = db.execute(
            "SELECT id FROM projects WHERE id = ?", (project_id,)
        ).fetchone()
        if project is None:
            return f"项目 #{project_id} 不存在。"
        cases = db.execute(
            "SELECT title, category, steps, expected FROM test_cases"
            " WHERE project_id = ? ORDER BY id",
            (project_id,),
        ).fetchall()
        if not cases:
            return f"项目 #{project_id} 还没有用例。"
        lines = [f"项目 #{project_id} 共 {len(cases)} 条用例："]
        for index, case in enumerate(cases, start=1):
            lines.append(
                f"{index}. [{case['category']}] {case['title']}\n"
                f"   步骤：{case['steps']}\n   预期：{case['expected']}"
            )
        return "\n".join(lines)


def _list_defects(project_id):
    app = get_app()
    with app.app_context():
        db = get_db()
        project = db.execute(
            "SELECT id FROM projects WHERE id = ?", (project_id,)
        ).fetchone()
        if project is None:
            return f"项目 #{project_id} 不存在。"
        status_labels = {"open": "待处理", "fixed": "已修复", "closed": "已关闭"}
        defects = db.execute(
            "SELECT id, title, status FROM defects WHERE project_id = ? ORDER BY id DESC",
            (project_id,),
        ).fetchall()
        if not defects:
            return f"项目 #{project_id} 还没有缺陷。"
        return "\n".join(
            f"缺陷 #{row['id']}（{status_labels.get(row['status'], row['status'])}）{row['title']}"
            for row in defects
        )


def _get_run_report(project_id):
    app = get_app()
    with app.app_context():
        db = get_db()
        project = db.execute(
            "SELECT id FROM projects WHERE id = ?", (project_id,)
        ).fetchone()
        if project is None:
            return f"项目 #{project_id} 不存在。"
        defect_counts = {"open": 0, "fixed": 0, "closed": 0}
        for row in db.execute(
            "SELECT status, COUNT(*) AS c FROM defects WHERE project_id = ? GROUP BY status",
            (project_id,),
        ):
            defect_counts[row["status"]] = row["c"]
        runs = db.execute(
            "SELECT id FROM test_runs WHERE project_id = ? ORDER BY id", (project_id,)
        ).fetchall()
        if not runs:
            return (
                f"项目 #{project_id} 还没有执行批次；"
                f"缺陷：待处理 {defect_counts['open']}、"
                f"已修复 {defect_counts['fixed']}、已关闭 {defect_counts['closed']}。"
            )
        lines = [f"项目 #{project_id} 共 {len(runs)} 个执行批次："]
        for run in runs:
            counts = {"passed": 0, "failed": 0, "blocked": 0, "not_run": 0}
            total = 0
            for item in db.execute(
                "SELECT status FROM test_run_items WHERE run_id = ?", (run["id"],)
            ):
                counts[item["status"]] = counts.get(item["status"], 0) + 1
                total += 1
            summary = build_run_summary(
                total, counts["passed"], counts["failed"], counts["blocked"], counts["not_run"]
            )
            lines.append(
                f"批次 #{run['id']}：{summary['pass_rate']}%"
                f"（通过 {counts['passed']} / 失败 {counts['failed']} /"
                f" 阻塞 {counts['blocked']} / 未执行 {counts['not_run']}）"
            )
        lines.append(
            f"缺陷：待处理 {defect_counts['open']}、"
            f"已修复 {defect_counts['fixed']}、已关闭 {defect_counts['closed']}。"
        )
        return "\n".join(lines)


@mcp.tool()
def generate_testcases(requirement: str = "") -> str:
    """按功能需求生成测试用例并保存为新项目。返回项目编号与用例清单。"""
    return _generate_testcases(requirement)


@mcp.tool()
def list_projects() -> str:
    """列出全部测试项目（编号、需求摘要、用例数）。"""
    return _list_projects()


@mcp.tool()
def get_project_cases(project_id: int) -> str:
    """返回指定项目的全部测试用例明细（标题、场景、步骤、预期）。"""
    return _get_project_cases(project_id)


@mcp.tool()
def list_defects(project_id: int) -> str:
    """返回指定项目的缺陷列表（编号、状态、标题）。"""
    return _list_defects(project_id)


@mcp.tool()
def get_run_report(project_id: int) -> str:
    """返回指定项目的执行批次通过率与缺陷统计。"""
    return _get_run_report(project_id)


if __name__ == "__main__":
    mcp.run()
