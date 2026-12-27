"""自动化回归测试：validate_cases、接口执行与 AI 调用的正常 / 异常路径。

约束：
- 只新增本文件，不修改产品代码与 tests/test_app.py；
- 所有外部请求均以 unittest.mock 替身，不访问真实百炼或任何第三方接口；
- 密钥一律使用占位值，不读取 .env。
"""
import http.client
import json
import socket
import urllib.error
import urllib.request
from unittest import mock

import pytest
import requests as requests_lib

import app as app_module
from app import BAILIAN_URL, create_app, generate_cases, get_db, validate_cases

AI_KEY_ENV = ("DASHSCOPE_API_KEY", "BAILIAN_API_KEY")
DUMMY_KEY = "regression-test-dummy-key"
REQUIREMENT = "用户输入手机号和密码登录"
VALID_CASE = {
    "title": "正确输入时功能可用",
    "category": "正常场景",
    "steps": "输入有效数据",
    "expected": "处理成功",
}
POST_ONLY_ROUTES = ("/generate", "/api-test/run")


@pytest.fixture()
def app(tmp_path):
    return create_app(
        {
            "TESTING": True,
            "DATABASE": str(tmp_path / "regression.db"),
            "SECRET_KEY": "test-only",
            "AI_TESTCASE_MOCK": True,
        }
    )


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture(autouse=True)
def block_real_network(monkeypatch):
    """兜底：任何未被替身覆盖的外部请求都会让用例立即失败，绝不发出真实请求。"""

    def refuse(*args, **kwargs):
        raise AssertionError("测试中尝试发起真实网络请求")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    monkeypatch.setattr(requests_lib, "request", refuse)


@pytest.fixture()
def ai_mode(app, monkeypatch):
    """关闭内置 mock，让 generate_cases 走真实的百炼调用分支（请求本身仍被替身）。

    generate_cases 依赖 current_app，因此整个用例期间保持应用上下文。
    """
    app.config["AI_TESTCASE_MOCK"] = False
    for name in AI_KEY_ENV:
        monkeypatch.setenv(name, DUMMY_KEY)
    with app.app_context():
        yield app


def fake_response(payload):
    """构造 urlopen 返回的响应；payload 为 bytes 时原样作为响应体。"""
    if isinstance(payload, bytes):
        raw = payload
    else:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    response = mock.MagicMock()
    response.__enter__.return_value = response
    response.read.return_value = raw
    return response


def ai_payload(cases):
    """构造百炼正常返回：choices[0].message.content 是 {"cases": [...]} 的 JSON 字符串。"""
    content = json.dumps({"cases": cases}, ensure_ascii=False)
    return {"choices": [{"message": {"content": content}}]}


def count_rows(app, sql):
    with app.app_context():
        return get_db().execute(sql).fetchone()["c"]


def complete_cases(count):
    return [dict(VALID_CASE, title=f"用例{index}") for index in range(count)]


# ---------------------------------------------------------------------------
# validate_cases()：正常数据
# ---------------------------------------------------------------------------


def test_validate_cases_accepts_complete_cases():
    cases = complete_cases(3)
    result = validate_cases(cases)
    assert result == cases
    assert set(result[0]) == {"title", "category", "steps", "expected"}
    assert all(isinstance(value, str) for case in result for value in case.values())
    # 不修改入参
    assert cases[0]["title"] == "用例0"


def test_validate_cases_strips_whitespace_and_ignores_unknown_fields():
    case = {
        "title": "  标题  ",
        "category": " 正常场景\t",
        "steps": "\n步骤 ",
        "expected": "结果\r\n",
        "extra": "未知字段应被忽略",
    }
    assert validate_cases([case]) == [
        {"title": "标题", "category": "正常场景", "steps": "步骤", "expected": "结果"}
    ]


def test_validate_cases_keeps_at_most_twenty_cases():
    result = validate_cases(complete_cases(25))
    assert len(result) == 20
    assert [case["title"] for case in result] == [f"用例{index}" for index in range(20)]


def test_validate_cases_coerces_numeric_field_value_to_text():
    result = validate_cases([dict(VALID_CASE, expected=200)])
    assert result[0]["expected"] == "200"


# ---------------------------------------------------------------------------
# validate_cases()：非列表 / 空列表
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [None, "", "用例", 3.14, True, {"cases": [VALID_CASE]}, (VALID_CASE,)],
    ids=["None", "空字符串", "字符串", "数字", "布尔", "字典", "元组"],
)
def test_validate_cases_rejects_non_list(bad):
    with pytest.raises(ValueError, match="AI 没有生成有效测试用例，请重试"):
        validate_cases(bad)


def test_validate_cases_rejects_empty_list():
    with pytest.raises(ValueError, match="AI 没有生成有效测试用例，请重试"):
        validate_cases([])


# ---------------------------------------------------------------------------
# validate_cases()：缺字段
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("missing", ["title", "category", "steps", "expected"])
def test_validate_cases_rejects_when_field_missing_in_every_case(missing):
    case = {key: value for key, value in VALID_CASE.items() if key != missing}
    with pytest.raises(ValueError, match="AI 返回的测试用例字段不完整，请重试"):
        validate_cases([case])


def test_validate_cases_drops_incomplete_items_and_keeps_complete_ones():
    items = [
        {"title": "只有标题"},
        dict(VALID_CASE, expected="   "),
        "不是字典的元素",
        42,
        None,
    ]
    assert validate_cases(items + [VALID_CASE]) == [VALID_CASE]


def test_validate_cases_rejects_when_no_item_is_a_dict():
    with pytest.raises(ValueError, match="AI 返回的测试用例字段不完整，请重试"):
        validate_cases(["用例", 1, None, ["x"]])


# ---------------------------------------------------------------------------
# validate_cases()：字段类型错误
# ---------------------------------------------------------------------------



@pytest.mark.parametrize(
    "value",
    [None, ["打开登录页", "输入账号密码"]],
    ids=["字段为 None", "字段为列表"],
)
def test_validate_cases_rejects_wrong_field_type(value):
    case = dict(VALID_CASE, steps=value)
    with pytest.raises(ValueError):
        validate_cases([case])


# ---------------------------------------------------------------------------
# 接口执行：非法 HTTP method
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "method",
    ["DELETE", "PUT", "PATCH", "HEAD", "OPTIONS", "TRACE", "delete", "", "   "],
)
def test_run_api_rejects_unsupported_method(app, client, method):
    with mock.patch.object(app_module, "execute_api_request") as execute:
        response = client.post(
            "/api-test/run",
            data={"url": "https://example.com/api", "method": method},
        )
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/api-test")
    execute.assert_not_called()
    body = client.get("/api-test").get_data(as_text=True)
    assert "目前仅支持 GET 和 POST 请求" in body
    assert 'class="notice error"' in body
    assert count_rows(app, "SELECT COUNT(*) AS c FROM api_runs") == 0


@pytest.mark.parametrize(
    ("method", "normalized"),
    [("get", "GET"), ("post", "POST"), ("  Post  ", "POST")],
)
def test_run_api_normalizes_method(client, method, normalized):
    with mock.patch.object(
        app_module, "execute_api_request", return_value=(200, 50)
    ) as execute:
        response = client.post(
            "/api-test/run",
            data={"url": "https://example.com/api", "method": method},
        )
    assert response.status_code == 302
    execute.assert_called_once_with("https://example.com/api", normalized)


def test_run_api_defaults_to_get_when_method_missing(client):
    with mock.patch.object(
        app_module, "execute_api_request", return_value=(200, 5)
    ) as execute:
        response = client.post("/api-test/run", data={"url": "https://example.com/api"})
    assert response.status_code == 302
    execute.assert_called_once_with("https://example.com/api", "GET")


def test_execute_api_request_uses_requests_with_timeout():
    upstream = mock.Mock(status_code=201)
    with mock.patch("requests.request", return_value=upstream) as request_mock:
        status_code, elapsed_ms = app_module.execute_api_request(
            "https://example.com/api", "POST"
        )
    request_mock.assert_called_once_with(
        "POST", "https://example.com/api", timeout=10
    )
    assert status_code == 201
    assert isinstance(elapsed_ms, int)
    assert elapsed_ms >= 0


@pytest.mark.parametrize(
    ("path", "method", "allowed"),
    [
        ("/api-test/run", "GET", "POST"),
        ("/api-test/run", "HEAD", "POST"),
        ("/api-test/run", "PUT", "POST"),
        ("/api-test/run", "DELETE", "POST"),
        ("/api-test/run", "PATCH", "POST"),
        ("/generate", "GET", "POST"),
        ("/generate", "DELETE", "POST"),
        ("/favicon.ico", "POST", "GET"),
    ],
)
def test_routes_reject_wrong_http_method(app, client, path, method, allowed):
    response = client.open(path, method=method)
    assert response.status_code == 405
    assert allowed in response.headers["Allow"]
    assert count_rows(app, "SELECT COUNT(*) AS c FROM api_runs") == 0
    assert count_rows(app, "SELECT COUNT(*) AS c FROM projects") == 0


def test_options_on_api_run_route_reports_allowed_methods(client):
    response = client.open("/api-test/run", method="OPTIONS")
    assert response.status_code == 200
    allow = response.headers["Allow"]
    assert "POST" in allow
    assert "OPTIONS" in allow
    assert "GET" not in allow


# ---------------------------------------------------------------------------
# AI 调用：正常路径
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("env_name", AI_KEY_ENV)
def test_generate_cases_calls_bailian_and_parses_cases(
    ai_mode, monkeypatch, env_name
):
    for name in AI_KEY_ENV:
        if name != env_name:
            monkeypatch.delenv(name, raising=False)
    knowledge = ["边界值分析：取上点、内点、离点。"]
    monkeypatch.setattr(app_module, "load_knowledge", lambda: knowledge)
    cases = complete_cases(8)

    with mock.patch(
        "urllib.request.urlopen", return_value=fake_response(ai_payload(cases))
    ) as urlopen:
        result = generate_cases(REQUIREMENT)

    assert result == cases
    assert urlopen.call_count == 1
    args, kwargs = urlopen.call_args
    http_request = args[0]
    assert http_request.full_url == BAILIAN_URL
    assert http_request.get_method() == "POST"
    assert http_request.get_header("Authorization") == f"Bearer {DUMMY_KEY}"
    assert http_request.get_header("Content-type") == "application/json"
    assert kwargs == {"timeout": 60}
    body = json.loads(http_request.data.decode("utf-8"))
    assert body["model"] == "qwen-plus"
    assert body["response_format"] == {"type": "json_object"}
    prompt = body["messages"][0]["content"]
    assert prompt.endswith(f"需求如下：\n{REQUIREMENT}")
    assert "【参考书 1】" in prompt
    assert knowledge[0] in prompt


def test_generate_cases_omits_knowledge_block_without_reference_books(
    ai_mode, monkeypatch
):
    monkeypatch.setattr(app_module, "load_knowledge", lambda: [])

    with mock.patch(
        "urllib.request.urlopen", return_value=fake_response(ai_payload([VALID_CASE]))
    ) as urlopen:
        generate_cases(REQUIREMENT)

    prompt = json.loads(urlopen.call_args.args[0].data)["messages"][0]["content"]
    assert "参考书" not in prompt
    assert prompt.endswith(f"需求如下：\n{REQUIREMENT}")


def test_generate_via_http_persists_ai_cases(app, ai_mode, client):
    cases = complete_cases(3)
    with mock.patch(
        "urllib.request.urlopen", return_value=fake_response(ai_payload(cases))
    ):
        response = client.post("/generate", data={"requirement": REQUIREMENT})

    assert response.status_code == 302
    assert "/?project_id=" in response.headers["Location"]
    project_id = response.headers["Location"].split("project_id=")[-1]
    with app.app_context():
        project = get_db().execute(
            "SELECT requirement FROM projects WHERE id = ?", (project_id,)
        ).fetchone()
        rows = get_db().execute(
            """
            SELECT title, category, steps, expected
            FROM test_cases WHERE project_id = ? ORDER BY id
            """,
            (project_id,),
        ).fetchall()
    assert project["requirement"] == REQUIREMENT
    assert [dict(row) for row in rows] == cases


# ---------------------------------------------------------------------------
# AI 调用：请求异常 / 超时
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "exc",
    [
        urllib.error.URLError("Name or service not known"),
        urllib.error.HTTPError(BAILIAN_URL, 429, "Too Many Requests", None, None),
        TimeoutError("timed out"),
        socket.timeout("timed out"),
        urllib.error.URLError(TimeoutError("timed out")),
    ],
    ids=["URLError", "HTTP 429", "TimeoutError", "socket.timeout", "URLError 包裹超时"],
)
def test_generate_cases_turns_request_failure_into_readable_error(ai_mode, exc):
    with mock.patch("urllib.request.urlopen", side_effect=exc):
        with pytest.raises(RuntimeError, match="调用百炼失败") as raised:
            generate_cases(REQUIREMENT)
    assert raised.value.__cause__ is exc


# ---------------------------------------------------------------------------
# AI 调用：malformed JSON
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [b"", b"<html>502 Bad Gateway</html>", b'{"choices": '],
    ids=["空响应体", "HTML 错误页", "JSON 被截断"],
)
def test_generate_cases_handles_non_json_response_body(ai_mode, raw):
    with mock.patch("urllib.request.urlopen", return_value=fake_response(raw)):
        with pytest.raises(RuntimeError, match="调用百炼失败"):
            generate_cases(REQUIREMENT)


@pytest.mark.parametrize(
    "content",
    ["抱歉，我无法完成该请求。", "", "{\"cases\": ", "null"],
    ids=["自然语言", "空字符串", "JSON 被截断", "JSON null"],
)
def test_generate_cases_handles_malformed_content(ai_mode, content):
    payload = {"choices": [{"message": {"content": content}}]}
    with mock.patch("urllib.request.urlopen", return_value=fake_response(payload)):
        with pytest.raises(RuntimeError, match="百炼返回格式不符合预期"):
            generate_cases(REQUIREMENT)


# ---------------------------------------------------------------------------
# AI 调用：返回字段不完整
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"choices": []},
        {"choices": [None]},
        {"choices": ["x"]},
        {"choices": [{"text": "没有 message"}]},
        {"choices": [{"message": {}}]},
        {"choices": [{"message": {"content": None}}]},
        {"choices": [{"message": {"content": "[1, 2]"}}]},
        [],
        None,
    ],
    ids=[
        "缺 choices",
        "choices 为空",
        "choices 元素为 None",
        "choices 元素为字符串",
        "缺 message",
        "缺 content",
        "content 为 None",
        "content 不是 cases 结构",
        "顶层为数组",
        "顶层为 null",
    ],
)
def test_generate_cases_rejects_incomplete_payload(ai_mode, payload):
    with mock.patch("urllib.request.urlopen", return_value=fake_response(payload)):
        with pytest.raises(RuntimeError, match="百炼返回格式不符合预期，请稍后重试"):
            generate_cases(REQUIREMENT)


@pytest.mark.parametrize(
    "data",
    [{"cases": []}, {"cases": None}, {"cases": "不是列表"}, {"cases": {}}],
    ids=["cases 为空", "cases 为 null", "cases 为字符串", "cases 为对象"],
)
def test_generate_cases_reports_when_cases_are_missing(ai_mode, data):
    payload = {"choices": [{"message": {"content": json.dumps(data)}}]}
    with mock.patch("urllib.request.urlopen", return_value=fake_response(payload)):
        with pytest.raises(ValueError, match="AI 没有生成有效测试用例，请重试"):
            generate_cases(REQUIREMENT)


@pytest.mark.parametrize(
    "cases",
    [[{"title": "只有标题"}], [dict(VALID_CASE, expected="")]],
    ids=["只返回标题", "expected 为空"],
)
def test_generate_cases_reports_when_case_fields_incomplete(ai_mode, cases):
    with mock.patch(
        "urllib.request.urlopen", return_value=fake_response(ai_payload(cases))
    ):
        with pytest.raises(ValueError, match="AI 返回的测试用例字段不完整，请重试"):
            generate_cases(REQUIREMENT)


# ---------------------------------------------------------------------------
# AI 调用：经 /generate 接口的端到端异常反馈
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        (("raise", urllib.error.URLError("Name or service not known")), "调用百炼失败"),
        (("raise", TimeoutError("timed out")), "调用百炼失败"),
        (("return", b"<html>502 Bad Gateway</html>"), "调用百炼失败"),
        (("return", {"choices": []}), "百炼返回格式不符合预期"),
        (("return", {"choices": [{"message": {"content": "抱歉"}}]}), "百炼返回格式不符合预期"),
        (("return", ai_payload([])), "AI 没有生成有效测试用例"),
        (("return", ai_payload([{"title": "只有标题"}])), "AI 返回的测试用例字段不完整"),
    ],
    ids=[
        "URLError",
        "超时",
        "非 JSON 响应体",
        "缺 choices",
        "content 非 JSON",
        "cases 为空",
        "用例字段不完整",
    ],
)
def test_generate_via_http_shows_readable_error(ai_mode, app, client, failure, message):
    kind, value = failure
    if kind == "raise":
        patcher = mock.patch("urllib.request.urlopen", side_effect=value)
    else:
        patcher = mock.patch("urllib.request.urlopen", return_value=fake_response(value))
    with patcher:
        response = client.post("/generate", data={"requirement": REQUIREMENT})

    assert response.status_code == 400
    body = response.get_data(as_text=True)
    assert message in body
    assert 'class="notice error"' in body
    # 回显需求，方便用户直接重试
    assert REQUIREMENT in body
    assert count_rows(app, "SELECT COUNT(*) AS c FROM projects") == 0
    assert count_rows(app, "SELECT COUNT(*) AS c FROM test_cases") == 0


# ---------------------------------------------------------------------------
# 产品缺陷 D2：连接被对端关闭等异常未被捕获，/generate 返回 500
# ---------------------------------------------------------------------------



@pytest.mark.parametrize(
    "exc",
    [
        http.client.RemoteDisconnected(
            "Remote end closed connection without response"
        ),
        http.client.IncompleteRead(b"partial"),
    ],
    ids=["RemoteDisconnected", "IncompleteRead"],
)
def test_generate_survives_connection_closed_by_peer(ai_mode, app, client, exc):
    # 关闭测试模式的异常透传，观察产品在运行态下真实返回给用户的响应
    app.config["TESTING"] = False
    app.config["PROPAGATE_EXCEPTIONS"] = False
    with mock.patch("urllib.request.urlopen", side_effect=exc):
        response = client.post("/generate", data={"requirement": REQUIREMENT})
    assert response.status_code == 400
    assert "百炼" in response.get_data(as_text=True)
    assert count_rows(app, "SELECT COUNT(*) AS c FROM projects") == 0
