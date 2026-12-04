FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

# Tesseract OCR (Apache-2.0) with Hindi and English data, so scanned deeds are read on this
# server and never sent to a third-party OCR service.
RUN apt-get update \
 && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-hin tesseract-ocr-eng \
 && rm -rf /var/lib/apt/lists/*
RUN useradd --create-home --uid 10001 app
COPY pyproject.toml alembic.ini ./
COPY src ./src
COPY migrations ./migrations
COPY config ./config
COPY data ./data
RUN pip install --no-cache-dir .
# Encrypted retention archives (property-check privacy retention). Mount a volume here.
RUN mkdir -p /app/archives && chown app /app/archives && chmod 700 /app/archives
ENV PC_ARCHIVE_DIR=/app/archives

USER app
EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=3s --retries=5 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2)"
CMD ["sh", "-c", "property-check migrate && property-check serve --host 0.0.0.0 --port 8000"]
