FROM python:3.12-slim

# Build metadata shown in the UI top bar (commit · build time).
# CI sets these via --build-arg; leave empty for a local `docker build`.
ARG STALKIT_COMMIT=
ARG STALKIT_BUILT_AT=
ENV STALKIT_COMMIT=${STALKIT_COMMIT} \
    STALKIT_BUILT_AT=${STALKIT_BUILT_AT}

WORKDIR /srv/stalkit

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    WATCHER_DATA_DIR=/data

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

RUN useradd -m -d /home/appuser appuser \
    && mkdir -p /data && chown -R appuser:appuser /data /srv/stalkit
USER appuser

VOLUME ["/data"]
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/api/health', timeout=4).status==200 else 1)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]
