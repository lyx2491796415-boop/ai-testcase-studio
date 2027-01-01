import re
from pathlib import Path

import pytest

from app import create_app

ROOT = Path(__file__).parent.parent


@pytest.fixture()
def secured_app(tmp_path):
    return create_app(
        {
            "TESTING": True,
            "DATABASE": str(tmp_path / "test.db"),
            "SECRET_KEY": "test-only",
            "AI_TESTCASE_MOCK": True,
            "APP_USERNAME": "admin",
            "APP_PASSWORD": "secret123",
        }
    )


@pytest.fixture()
def secured_client(secured_app):
    return secured_app.test_client()


def _csrf_token(client):
    page = client.get("/login")
    match = re.search(r'name="csrf_token" value="([^"]+)"', page.get_data(as_text=True))
    return match.group(1) if match else ""


def _login(client, username="admin", password="secret123", next_url="/"):
    return client.post(
        f"/login?next={next_url}",
        data={
            "username": username,
            "password": password,
            "csrf_token": _csrf_token(client),
        },
    )


def test_open_access_without_password(tmp_path):
    app = create_app(
        {
            "TESTING": True,
            "DATABASE": str(tmp_path / "test.db"),
            "SECRET_KEY": "test-only",
            "AI_TESTCASE_MOCK": True,
        }
    )
    assert app.test_client().get("/").status_code == 200


def test_redirects_to_login_when_secured(secured_client):
    response = secured_client.get("/")
    assert response.status_code == 302
    assert "/login" in response.headers["Location"]


def test_wrong_password_rejected(secured_client):
    response = _login(secured_client, password="wrong")
    assert "账号或密码不正确" in response.get_data(as_text=True)


def test_wrong_user_rejected_even_with_right_password(secured_client):
    response = _login(secured_client, username="root")
    assert "账号或密码不正确" in response.get_data(as_text=True)


def test_login_success_and_access(secured_client):
    login = _login(secured_client)
    assert login.status_code == 302
    assert login.headers["Location"].endswith("/")
    assert secured_client.get("/").status_code == 200


def test_open_redirect_rejected(secured_client):
    response = _login(secured_client, next_url="//evil.example.com")
    assert "evil.example.com" not in response.headers["Location"]


def test_non_ascii_credentials_not_500(secured_client):
    # compare_digest 需要先编码成字节串：非 ASCII 账号密码不能返回 500。
    response = _login(secured_client, username="管理员", password="密码１２３")
    assert response.status_code == 200
    assert "账号或密码不正确" in response.get_data(as_text=True)


def test_login_csrf_rejected(secured_client):
    # 外站不带令牌直发 POST：拒绝校验，不泄露凭据是否正确。
    response = secured_client.post(
        "/login", data={"username": "admin", "password": "secret123"}
    )
    assert "页面已过期" in response.get_data(as_text=True)


def test_login_rate_limited(secured_client):
    for _ in range(5):
        response = _login(secured_client, password="wrong")
        assert "账号或密码不正确" in response.get_data(as_text=True)
    sixth = _login(secured_client)
    assert "尝试次数过多" in sixth.get_data(as_text=True)


def test_logout_clears_session(secured_client):
    assert _login(secured_client).status_code == 302
    assert secured_client.get("/").status_code == 200
    assert secured_client.get("/logout").status_code == 302
    assert secured_client.get("/").status_code == 302


def test_logout_revokes_old_session_cookie(secured_client):
    assert _login(secured_client).status_code == 302
    assert secured_client.get("/").status_code == 200
    old_cookie = secured_client.get_cookie("session")
    assert secured_client.get("/logout").status_code == 302
    # 模拟重放退出前的旧 Cookie：应当被吊销机制拦下。
    secured_client.set_cookie("session", old_cookie.value, domain="localhost")
    assert secured_client.get("/").status_code == 302


def test_relogin_after_logout_not_revoked(secured_client):
    # 回归：退出后同一瞬间的重新登录不被吊销机制误杀（浮点时钟同刻边界）。
    assert _login(secured_client).status_code == 302
    assert secured_client.get("/logout").status_code == 302
    assert _login(secured_client).status_code == 302
    assert secured_client.get("/").status_code == 200


def test_login_failures_capped(secured_client):
    # 回归：失败记录超过容量上限时自动清理最旧记录，防止长期运行内存膨胀。
    secured_app = secured_client.application
    secured_app.config["LOGIN_FAILURES"] = {
        f"user{i}": (1, 0.0) for i in range(1200)
    }
    response = _login(secured_client, username="probe", password="wrong")
    assert "账号或密码不正确" in response.get_data(as_text=True)
    assert len(secured_app.config["LOGIN_FAILURES"]) <= 1000


def test_login_sets_samesite_cookie(secured_client):
    response = secured_client.get("/login")
    set_cookie = response.headers.get("Set-Cookie", "")
    assert "SameSite=Lax" in set_cookie


def test_static_and_login_exempt_from_gate(secured_client):
    # 未登录也能拿到静态资源与登录页
    assert secured_client.get("/login").status_code == 200
    assert secured_client.get("/static/style.css").status_code == 200


def test_secret_key_generated_when_gate_enabled(tmp_path, monkeypatch):
    # 回归：全新环境（无 instance 目录、无 .env）启用门禁不应崩溃，
    # 且自动生成的密钥不落在公开默认值上（CI 曾因 instance 目录缺失而失败）。
    monkeypatch.delenv("FLASK_SECRET_KEY", raising=False)
    app = create_app(
        {
            "TESTING": True,
            "DATABASE": str(tmp_path / "test.db"),
            "AI_TESTCASE_MOCK": True,
            "APP_PASSWORD": "pw",
        }
    )
    assert app.config["SECRET_KEY"] != "local-development-only"
    assert Path(app.instance_path, "secret_key").exists()


def test_explicit_secret_key_not_overwritten(tmp_path, monkeypatch):
    # 显式传入的 SECRET_KEY 不能被自动生成的值覆盖。
    monkeypatch.delenv("FLASK_SECRET_KEY", raising=False)
    app = create_app(
        {
            "TESTING": True,
            "DATABASE": str(tmp_path / "test.db"),
            "SECRET_KEY": "custom-key",
            "AI_TESTCASE_MOCK": True,
            "APP_PASSWORD": "pw",
        }
    )
    assert app.config["SECRET_KEY"] == "custom-key"
