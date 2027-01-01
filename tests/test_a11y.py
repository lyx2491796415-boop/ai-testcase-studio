from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).parent.parent
TEMPLATES = ROOT / "templates"
STYLE = ROOT / "static" / "style.css"

TEMPLATES_LIST = [
    "index.html",
    "run.html",
    "defects.html",
    "api.html",
    "defect_form.html",
    "report.html",
    "404.html",
]

FOCUS_TEMPLATES = [
    "index.html",
    "run.html",
    "defects.html",
    "api.html",
    "defect_form.html",
]


def _read(path):
    return Path(path).read_text(encoding="utf-8")


class _MainStructureParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_main = False
        self.hero_in_main = False
        self.footer_in_main = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "main" and attrs.get("id") == "main-content":
            self.in_main = True
        if not self.in_main:
            return
        if tag == "header" and "hero" in (attrs.get("class") or "").split():
            self.hero_in_main = True
        if tag == "footer":
            self.footer_in_main = True

    def handle_endtag(self, tag):
        if tag == "main":
            self.in_main = False


def test_focus_border_is_solid_dark():
    css = _read(STYLE)
    assert "border-color: #a63a1c;" in css
    assert "border-color: rgba(200, 75, 38, 0.55)" not in css


def test_375px_targets_meet_24px():
    css = _read(STYLE)
    assert css.count("min-width: 24px") >= 2
    assert css.count("min-height: 24px") >= 2
    assert ".run-link" in css and ".defect-action a" in css


def test_skip_link_and_main_target_in_all_templates():
    for name in TEMPLATES_LIST:
        html = _read(TEMPLATES / name)
        assert 'class="skip-link"' in html, f"{name} 缺少 skip link"
        assert 'id="main-content" tabindex="-1"' in html, f"{name} 缺少 main 目标"
        nav_pos = html.find("</nav>")
        main_pos = html.find('id="main-content" tabindex="-1"')
        assert nav_pos != -1 and main_pos != -1, f"{name} 结构缺失"
        assert main_pos > nav_pos, f"{name} main 目标不在导航之后"


def test_404_main_contains_hero_not_footer():
    html = _read(TEMPLATES / "404.html")
    parser = _MainStructureParser()
    parser.feed(html)
    assert parser.hero_in_main, "404 标题应在 main 内"
    assert not parser.footer_in_main, "404 页脚应在 main 外"


def test_run_page_focus_selects_only_alert():
    html = _read(TEMPLATES / "run.html")
    assert '.notice[role="alert"]' in html
    assert '.notice[role="status"]' not in html
    assert "document.querySelector('.notice')" not in html
    # 发布结论是常驻说明，改成 note，不会被焦点脚本选中
    assert 'role="status"' not in html


def test_submit_focuses_notice():
    for name in FOCUS_TEMPLATES:
        html = _read(TEMPLATES / name)
        assert "notices[0].focus()" in html, f"{name} 提交后未聚焦提示"
        assert '.notice[role="alert"]' in html, f"{name} 选择器错误"
        assert '.notice[role="status"]' not in html, f"{name} 仍选中 status"


def test_multiple_notices_describedby():
    for name in FOCUS_TEMPLATES:
        html = _read(TEMPLATES / name)
        assert "aria-describedby" in html, f"{name} 多条提示未加 aria-describedby"
        assert "notice-extra-" in html, f"{name} 缺少动态 id"


def test_fixed_status_is_blue():
    css = _read(STYLE)
    assert ".tag-fixed" in css
    assert ".stat-fixed" in css
    assert "#1f5370" in css
    defects = _read(TEMPLATES / "defects.html")
    assert "'fixed': 'tag-fixed'" in defects
    report = _read(TEMPLATES / "report.html")
    assert "stat-fixed" in report


def test_print_hides_skip_link_and_focus():
    css = _read(STYLE)
    print_block = css.split("@media print")[1]
    assert ".skip-link { display: none !important; }" in print_block
    assert ".notice:focus, .notice:focus-visible { outline: none !important; box-shadow: none !important; }" in print_block
    assert "*:focus, *:focus-visible { outline: none !important; box-shadow: none !important; }" in print_block
    assert "textarea:focus, input:focus, select:focus" in print_block
    assert "border-color: rgba(22, 36, 45, 0.55) !important;" in print_block
    assert "background: rgba(255, 255, 255, 0.56) !important;" in print_block
    assert "box-shadow: inset 0 1px 2px rgba(24, 42, 58, 0.06), 0 1px 0 rgba(255, 255, 255, 0.7) !important;" in print_block


def test_main_content_has_no_focus_ring():
    css = _read(STYLE)
    assert "#main-content:focus" in css
    assert "#main-content:focus-visible { outline: none; }" in css