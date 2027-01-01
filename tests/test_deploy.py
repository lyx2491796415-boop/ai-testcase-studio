from pathlib import Path

ROOT = Path(__file__).parent.parent


def test_dockerfile_uses_gunicorn_factory():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "gunicorn" in dockerfile
    assert "app:create_app()" in dockerfile
    assert "python:3.14-slim" in dockerfile


def test_dockerignore_excludes_secrets_and_data():
    content = (ROOT / ".dockerignore").read_text(encoding="utf-8")
    assert ".env" in content
    assert "instance/" in content


def test_docker_image_installs_runtime_deps_only():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    # 生产镜像只装运行依赖，不装 pytest/playwright
    assert "requirements.txt" in dockerfile
    assert "requirements-dev" not in dockerfile
