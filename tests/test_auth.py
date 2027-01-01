import pytest

from app import create_app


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
    response = secured_client.post(
        "/login", data={"username": "admin", "password": "wrong"}
    )
    assert "账号或密码不正确" in response.get_data(as_text=True)


def test_wrong_user_rejected_even_with_right_password(secured_client):
    response = secured_client.post(
        "/login", data={"username": "root", "password": "secret123"}
    )
    assert "账号或密码不正确" in response.get_data(as_text=True)


def test_login_success_and_access(secured_client):
    login = secured_client.post(
        "/login?next=/", data={"username": "admin", "password": "secret123"}
    )
    assert login.status_code == 302
    assert login.headers["Location"].endswith("/")
    assert secured_client.get("/").status_code == 200


def test_open_redirect_rejected(secured_client):
    response = secured_client.post(
        "/login?next=//evil.example.com",
        data={"username": "admin", "password": "secret123"},
    )
    location = response.headers["Location"]
    assert "evil.example.com" not in location


def test_logout_clears_session(secured_client):
    secured_client.post(
        "/login", data={"username": "admin", "password": "secret123"}
    )
    assert secured_client.get("/").status_code == 200
    assert secured_client.get("/logout").status_code == 302
    assert secured_client.get("/").status_code == 302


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
            "SECRET_KEY": "test-only",
            "AI_TESTCASE_MOCK": True,
            "APP_PASSWORD": "pw",
        }
    )
    assert app.config["SECRET_KEY"] != "local-development-only"
    from pathlib import Path

    assert Path(app.instance_path, "secret_key").exists()
