FROM python:3.14-slim

WORKDIR /app

COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt gunicorn \
    && useradd -m appuser \
    && mkdir -p /app/instance \
    && chown -R appuser /app/instance

COPY app.py ./
COPY templates/ templates/
COPY static/ static/
COPY knowledge/ knowledge/

ENV PYTHONDONTWRITEBYTECODE=1

EXPOSE 8000

# 以非 root 运行；健康检查打到登录页（未登录重定向也算服务可用）。
USER appuser
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/login')" || exit 1

# 单用户门禁：运行时用 -e APP_USERNAME / -e APP_PASSWORD 传入。
# 单 worker 多线程：登录限频与会话吊销是进程内状态，多 worker 会跨进程失效。
CMD ["gunicorn", "--workers", "1", "--threads", "4", "--bind", "0.0.0.0:8000", "app:create_app()"]
