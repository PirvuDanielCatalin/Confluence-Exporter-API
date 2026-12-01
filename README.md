<p align="center">
  <img src="logo.png" alt="Confluence Export API Logo" width="120" height="120" />
</p>

<h1 align="center">Confluence Export API</h1>

<p align="center">
  <strong>FastAPI service for exporting Confluence pages to S3 or local storage</strong> — a read-only Confluence REST API wrapper with archiving capabilities.
</p>

<p align="center">
  <a href="https://github.com/PirvuDanielCatalin/Confluence-Exporter-API">
    <img alt="GitHub" src="https://img.shields.io/badge/GitHub-PirvuDanielCatalin-3d9b91?style=for-the-badge&logo=github" />
  </a>
  <img alt="Python" src="https://img.shields.io/badge/Python-3.14-3d9b91?style=for-the-badge&logo=python" />
  <img alt="FastAPI" src="https://img.shields.io/badge/FastAPI-0.115-3d9b91?style=for-the-badge&logo=fastapi" />
  <img alt="Docker" src="https://img.shields.io/badge/Docker-✓-3d9b91?style=for-the-badge&logo=docker" />
  <img alt="Tests" src="https://img.shields.io/badge/tests-passing-3d9b91?style=for-the-badge&logo=vitest" />
</p>

---

## ✨ Features

Export API provides a FastAPI service that exposes Confluence read operations and page archiving over HTTP:

- **Confluence Queries**: pages, trees, versions, comments, attachments
- **Archival Export**: S3-compatible or local directory storage
- **Complete State Tracking**: progress, retry, resumable exports
- **Markdown Rendering**: best-effort conversion from Confluence storage format
- **Interactive Documentation**: Swagger UI, ReDoc, OpenAPI JSON at `/docs`, `/redoc`, `/openapi.json`

---

## 🚀 Quick Start

### Local (Linux/macOS/Windows WSL)

```bash
./start.sh
```

Or manually:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
uvicorn api:app --host 0.0.0.0 --port 8000 --reload
```

The API is available at `http://localhost:8000`. Swagger UI at `/docs`, ReDoc at `/redoc`.

### With Docker Compose

```bash
docker compose up --build -d
docker compose ps
docker compose logs -f api
```

Stop with `docker compose down`.

---

## ⚙️ Configuration

Copy `.env.example` to `.env` and fill in the values:

```dotenv
CONFLUENCE_BASE_URL=https://your-confluence-instance.atlassian.net
CONFLUENCE_TOKEN=your_confluence_api_token_here
AWS_ENDPOINT_URL=http://localhost:4566  # For LocalStack/MinIO
AWS_ACCESS_KEY_ID=your_access_key
AWS_SECRET_ACCESS_KEY=your_secret_key
AWS_DEFAULT_REGION=us-east-1
```

| Variable | Required | Description |
|---|---|---|
| `CONFLUENCE_BASE_URL` | ✅ | Confluence base URL (no trailing slash) |
| `CONFLUENCE_TOKEN` | ✅ | API token for REST requests |
| `AWS_ENDPOINT_URL` | ✅ | S3-compatible endpoint URL |
| `AWS_ACCESS_KEY_ID` | ✅ | S3 access key |
| `AWS_SECRET_ACCESS_KEY` | ✅ | S3 secret key |
| `AWS_DEFAULT_REGION` | ❌ | S3 region (default: `us-east-1`) |

---

## 📚 API Reference

All routes are relative to the API base URL. The OpenAPI schema (`/openapi.json`) is the source of truth for request/response models.

### Health Check

| Method | Route | Purpose |
|---|---|---|
| `GET` | `/` | Service info, version, docs URL |
| `GET` | `/healthz` | Check application, Confluence, and S3 health |
| `GET` | `/health/confluence` | Check Confluence connectivity |
| `GET` | `/health/s3` | Check S3 access |

### Confluence Queries

| Method | Route | Purpose |
|---|---|---|
| `GET` | `/get/page/{page_id}` | Title, version, counts, parent |
| `GET` | `/get/page/{page_id}/tree` | Page and all descendants |
| `GET` | `/get/page/{page_id}/versions` | Page version history |
| `GET` | `/get/page/{page_id}/comments` | Footer and inline comments |
| `GET` | `/get/page/{page_id}/attachments` | Attachment metadata |

### Export Endpoints

| Method | Route | Purpose |
|---|---|---|
| `POST` | `/export/page/{page_id}/s3?bucket=...` | Export page to S3 |
| `POST` | `/export/page/{page_id}/local?local_directory_path=...` | Export page locally |
| `POST` | `/export/space/{space_name}/s3?bucket=...` | Export space to S3 |
| `POST` | `/export/space/all/s3?bucket=...` | Export all spaces |

Each export stores JSON and Markdown files in `pages/{page_id}/versions/{n}.{json|md}`.

---

## 🧪 Testing

Unit tests use mocks and don't require `.env`, Confluence, or S3:

```bash
python -m unittest discover -s tests -p "test_*.py" -v
```

---

## 🔒 Security & Operations

- No built-in auth — protect through gateway or trusted network
- Keep `.env`, Confluence token, and S3 credentials secret
- Avoid concurrent exports to same bucket/directory (shares `export_state.json`)
- Delete routes are irreversible

---

## 🐳 CI/CD

GitHub Actions pipeline includes:
- **Tests**: unit tests, flake8, bandit, gitleaks
- **Build**: Docker image with Trivy scan
- **Release**: patch version bump, push to ghcr.io, git tag, GitHub Release

---
