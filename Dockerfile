FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

RUN useradd --create-home --uid 10001 app
COPY pyproject.toml alembic.ini ./
COPY src ./src
COPY migrations ./migrations
COPY data ./data
RUN pip install --no-cache-dir .

USER app
EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=3s --retries=5 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2)"
CMD ["sh", "-c", "property-check migrate && property-check serve --host 0.0.0.0 --port 8000"]
