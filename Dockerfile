FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py .
COPY templates ./templates
COPY static ./static

# /app/data is the mounted volume (DB + uploads live there). Runs as root:
# NAS hosts (ZimaOS) create the bind-mounted data dir owned by root, and a
# non-root container user cannot write to it (PermissionError on first run).
RUN mkdir -p /app/data/uploads

ENV PORT=8080 DATA_DIR=/app/data
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8080/health')"

CMD ["sh", "-c", "gunicorn --bind 0.0.0.0:${PORT:-8080} --workers 1 app:app"]
