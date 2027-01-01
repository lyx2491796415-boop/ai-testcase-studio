FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    AI_TESTCASE_MOCK=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt "gunicorn==27.0.1"

COPY . .
RUN groupadd --system app && useradd --system --gid app --no-create-home app \
    && mkdir -p /app/instance && chown -R app:app /app/instance
USER app

EXPOSE 8000

CMD exec gunicorn --workers 1 --threads 4 --timeout 90 --bind "0.0.0.0:${PORT:-8000}" app:app
