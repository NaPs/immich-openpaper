# Cloudron base image for Python apps: pinned by dated tag and digest (Dependabot keeps it current).
# Its layers are shared with other apps on a Cloudron server; the image also runs with plain Docker.
FROM cloudron/python-base:3.14-20261218@sha256:3e564b00d599101a4e66d41aad89fa11fb6c61355754bbd111ecc8ff92d80309

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PATH=/app/code/.venv/bin:$PATH

WORKDIR /app/code

COPY requirements.txt .
RUN python3 -m venv /app/code/.venv && pip install -r requirements.txt

COPY app ./app
COPY start.sh .
# Byte-code compiled at build time: the root filesystem is read-only at run time
RUN chmod +x start.sh && python -m compileall -q app

LABEL org.opencontainers.image.title="immich-openpaper" \
      org.opencontainers.image.description="One photo a day from Immich, pre-dithered for paperlesspaper OpenPaper E Ink frames" \
      org.opencontainers.image.licenses="MIT"

EXPOSE 8000
CMD ["/app/code/start.sh"]
