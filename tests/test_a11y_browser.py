import os
import threading

import pytest

try:
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import sync_playwright
except ImportError:
    if os.getenv("CI"):
        raise ImportError(
            "CI 必须运行浏览器测试，请先安装 playwright：pip install playwright"
        )
    pytest.skip("未安装 playwright，本地跳过浏览器测试", allow_module_level=True)

from werkzeug.serving import make_server

from app import create_app


@pytest.fixture(scope="module")
def live_server(tmp_path_factory):
    db_path = tmp_path_factory.mktemp("browser_db") / "browser.db"
    app = create_app(
        {
            "TESTING": True,
            "DATABASE": str(db_path),
            "SECRET_KEY": "test-only",
            "AI_TESTCASE_MOCK": True,
        }
    )
    server = make_server("127.0.0.1", 0, app)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        if db_path.exists():
            db_path.unlink()


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except PlaywrightError as exc:
            message = "Playwright 浏览器未安装，请先运行：python -m playwright install chromium"
            if os.getenv("CI"):
                pytest.fail(f"{message}（CI 必须运行浏览器测试）：{exc}")
            pytest.skip(f"{message}（本地可跳过）")
        try:
            yield browser
        finally:
            browser.close()


@pytest.fixture()
def page(browser):
    context = browser.new_context()
    page = context.new_page()
    try:
        yield page
    finally:
        context.close()


def _create_project(page, base_url, requirement):
    page.goto(base_url + "/")
    page.fill("textarea[name='requirement']", requirement)
    page.get_by_role("button", name="生成测试用例").click()
    page.wait_for_load_state()


def test_single_notice_focus_and_no_describedby(live_server, page):
    _create_project(page, live_server, "单条提示测试")
    page.get_by_role("button", name="保存修改").click()
    page.wait_for_load_state()
    notices = page.locator(".notice[role='alert']")
    assert notices.count() == 1
    notice = notices.first
    assert notice.evaluate("el => el === document.activeElement") is True
    assert notice.get_attribute("aria-describedby") is None


def test_multiple_notices_describedby(live_server, page):
    _create_project(page, live_server, "多条提示测试")
    content = (
        "用例标题,场景类型,操作步骤,预期结果\n"
        ",正常场景,步骤1,预期1\n"
        "重复,正常场景,步骤1,预期1\n"
        "重复,正常场景,步骤2,预期2\n"
    )
    page.set_input_files(
        "input[type='file']",
        files=[{"name": "bad.csv", "mimeType": "text/csv", "buffer": content.encode("utf-8")}],
    )
    page.get_by_role("button", name="整单替换导入").click()
    page.wait_for_load_state()
    notices = page.locator(".notice[role='alert']")
    assert notices.count() >= 2
    first = notices.first
    describedby = first.get_attribute("aria-describedby")
    assert describedby is not None
    ids = describedby.split()
    assert len(ids) == notices.count() - 1
    for notice_id in ids:
        assert page.locator(f"#{notice_id}").count() == 1
    # 提示不进入 Tab 顺序
    for i in range(notices.count()):
        assert notices.nth(i).evaluate("el => el.tabIndex") == -1


def test_print_focus_control_matches_unfocused(live_server, page):
    page.goto(live_server + "/")
    textarea = page.locator("textarea[name='requirement']")
    page.emulate_media(media="print")
    unfocused = textarea.evaluate(
        "el => { const s = getComputedStyle(el); return [s.borderTopColor, s.backgroundColor, s.boxShadow]; }"
    )
    textarea.focus()
    page.wait_for_timeout(250)
    focused = textarea.evaluate(
        "el => { const s = getComputedStyle(el); return [s.borderTopColor, s.backgroundColor, s.boxShadow]; }"
    )
    assert focused == unfocused


def test_run_page_initial_focus_not_on_note(live_server, page):
    _create_project(page, live_server, "批次页焦点测试")
    page.get_by_role("button", name="创建执行批次").click()
    page.wait_for_load_state()
    run_url = page.url
    assert "/runs/" in run_url
    # 重新加载（无 flash），初始焦点应在页面本身而非常驻说明
    page.goto(run_url)
    active_class = page.evaluate("document.activeElement.className || ''")
    assert "notice" not in active_class
    # 第一次 Tab 落在 skip link
    page.keyboard.press("Tab")
    first_tab_class = page.evaluate("document.activeElement.className || ''")
    assert "skip-link" in first_tab_class
