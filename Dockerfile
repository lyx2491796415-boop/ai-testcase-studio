FROM python:3.14-slim

WORKDIR /app

COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt gunicorn

COPY app.py ./
COPY templates/ templates/
COPY static/ static/
COPY knowledge/ knowledge/

ENV PYTHONDONTWRITEBYTECODE=1

EXPOSE 8000

# 单用户门禁：运行时用 -e APP_USERNAME / -e APP_PASSWORD 传入
CMD ["gunicorn", "--workers", "2", "--bind", "0.0.0.0:8000", "app:create_app()"]
