# syntax=docker/dockerfile:1
FROM python:3.14-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# CA certificates are required by truststore for TLS connections to
# Confluence and SeaweedFS (S3). dist-upgrade pulls the latest Debian security
# fixes so the image does not ship outdated base packages.
RUN apt-get update \
    && apt-get dist-upgrade -y \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
# pip and setuptools are build tools, not runtime dependencies. The base image
# versions bundle vendored libraries (msgpack, urllib3, pkg_resources) with
# known CVEs, so remove them from the final image after installing the
# application dependencies.
RUN pip install --no-cache-dir --retries 5 --timeout 120 -r requirements.txt \
    && SITE_PACKAGES="$(python -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')" \
    && rm -rf \
        "$SITE_PACKAGES"/pip \
        "$SITE_PACKAGES"/pip-*.dist-info \
        "$SITE_PACKAGES"/setuptools \
        "$SITE_PACKAGES"/setuptools-*.dist-info \
        "$SITE_PACKAGES"/wheel \
        "$SITE_PACKAGES"/wheel-*.dist-info

COPY api.py clients.py confluence_client.py confluence_s3_config.py \
     confluence_to_markdown.py export_confluence.py healthcheck.py state.py storage.py VERSION ./
COPY static ./static

EXPOSE 8000

# A container is healthy only when the application and its integrations pass.
HEALTHCHECK --interval=30s --timeout=70s --start-period=60s --retries=3 \
    CMD ["python", "-c", "import urllib.request; r = urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=65); exit(0 if r.status == 200 and r.read() == b'OK' else 1)"]

# The application runs continuously and waits for HTTP requests (FastAPI/uvicorn).
# Secrets (Confluence + SeaweedFS) are provided through .env at runtime and
# are not included in the image.
CMD ["uvicorn", "api:app", "--host", "0.0.0.0", "--port", "8000"]
