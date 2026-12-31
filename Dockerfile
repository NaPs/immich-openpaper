# Cloudron base image for Python apps: pinned by dated tag and digest (Dependabot keeps it current).
# Its layers are shared with other apps on a Cloudron server; the image also runs with plain Docker.
FROM cloudron/python-base:3.14-20261023@sha256:764b53a556b9c899a051cdb34cd984539454e6f17545ca01b72f7b187553b09d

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
      org.opencontainers.image.description="Immich photos on a paperlesspaper OpenPaper E Ink frame: a new photo at every pull, or daily at CHANGE_TIME" \
      org.opencontainers.image.licenses="MIT"

EXPOSE 8000
CMD ["/app/code/start.sh"]
