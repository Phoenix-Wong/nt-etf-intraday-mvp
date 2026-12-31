FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    MONITOR_HOST=0.0.0.0 \
    MONITOR_PORT=8765 \
    MONITOR_INTERVAL=15 \
    MONITOR_NO_BROWSER=1

WORKDIR /app
RUN mkdir -p /app/data
COPY config.py fetcher.py analyzer.py summary.py db.py monitor.py server.py ./
COPY static/ ./static/

EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 CMD ["python3", "-c", "import os, urllib.request; port = os.environ.get('MONITOR_PORT', '8765'); urllib.request.urlopen(f'http://127.0.0.1:{port}/healthz', timeout=3)"]
CMD ["python3", "server.py"]
