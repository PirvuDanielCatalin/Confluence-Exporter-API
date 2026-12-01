# Confluence Export API

FastAPI service that exposes Confluence read operations and page archiving over
HTTP. Pages can be archived to an S3-compatible bucket or to an existing local
directory. Each archived page version is stored as the original Confluence JSON
and a best-effort Markdown rendering. All operations are HTTP endpoints.

Interactive documentation is available at `/docs` (Swagger UI), `/redoc`, and
`/openapi.json`. The OpenAPI schema is the source of truth for request models
and parameters.

## Contents

- [Requirements and permissions](#requirements-and-permissions)
- [Configuration](#configuration)
- [Running the API](#running-the-api)
- [API reference](#api-reference)
- [Spaces](#spaces)
- [Markdown rendering](#markdown-rendering)
- [Errors and status codes](#errors-and-status-codes)
- [Security and operations](#security-and-operations)
- [Benchmarks](#benchmarks)
- [Tests](#tests)

## Requirements and permissions

- Python 3.14 for local use, or Docker with Docker Compose.
- Network access from the API to Confluence and to the S3-compatible endpoint.
- A Confluence token with read access to the pages, versions, comments, and
  attachments that will be queried or exported. Attachment downloads require
  permission to read the binary content.
- An existing S3-compatible bucket. The API never creates buckets. The
  credentials need list, read, and write permissions; delete routes also need
  delete permission.
- For local archives, an existing directory that is writable by the API process
  or container. The API never creates directories.

A page visible in a browser may still be inaccessible to the token used by the
API. Check the token permissions if `/health/confluence` succeeds but page
queries return an error.

## Configuration

Copy `.env.example` to `.env` and provide the values. Do not commit `.env` or
disclose tokens and keys.

```dotenv
CONFLUENCE_BASE_URL=https://confluence.example.com
CONFLUENCE_TOKEN=your_confluence_token

# Optional: comma-separated comment IDs that must not be archived.
EXCLUDED_COMMENT_IDS=

AWS_ENDPOINT_URL=http://localhost:4566
AWS_ACCESS_KEY_ID=test
AWS_SECRET_ACCESS_KEY=test
AWS_DEFAULT_REGION=us-east-1
```

| Variable | Required | Description |
|---|---:|---|
| `CONFLUENCE_BASE_URL` | Yes | Confluence base URL, without a trailing slash. |
| `CONFLUENCE_TOKEN` | Yes | Token used for Confluence REST API requests. |
| `AWS_ENDPOINT_URL` | Yes | S3-compatible endpoint URL. |
| `AWS_ACCESS_KEY_ID` | Yes | S3 access key. |
| `AWS_SECRET_ACCESS_KEY` | Yes | S3 secret key. |
| `AWS_DEFAULT_REGION` | No | Region used for S3 signing; defaults to `us-east-1`. |
| `EXCLUDED_COMMENT_IDS` | No | Comma-separated comment IDs to omit from exports. |

The page ID, bucket, and local directory are request-scoped values, not service
configuration:

- Page IDs are path parameters on the page, export, and delete routes.
- S3 buckets are path parameters on read and delete routes, and the required
  `bucket` query parameter on the S3 export route.
- Local directories are path parameters on the local read and delete routes, and
  the required `local_directory_path` query parameter on the local export route.
- A local directory may be any existing, writable path visible to the API
  process: absolute or relative, POSIX or Windows. It is never created by the
  API. A missing directory returns `404`, a non-writable directory returns
  `403`, and an empty path returns `422`.

### S3 endpoint selection

- API on the host, S3 on the same host: `AWS_ENDPOINT_URL=http://localhost:4566`.
- API in Docker Compose, S3 published on the host: use a hostname reachable from
  the container, for example `http://host.docker.internal:4566`.
- API and S3 on the same Docker network: use the service or container name and
  the internal port.

Inside a container, `localhost` refers to the API container, not the host.

## Running the API

### Locally in PowerShell

```powershell
Copy-Item .env.example .env
# Edit .env and provide the actual configuration.
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
uvicorn api:app --host 0.0.0.0 --port 8000
```

The API is available at `http://localhost:8000`. Swagger is at
`http://localhost:8000/docs`, ReDoc at `http://localhost:8000/redoc`, and the
OpenAPI JSON at `http://localhost:8000/openapi.json`.

### With Docker Compose

Create and populate `.env`, then run:

```powershell
docker compose up --build -d
docker compose ps
docker compose logs -f api
```

Stop the service with `docker compose down`. Compose publishes port `8000` and
uses `/healthz` as the container healthcheck. Local path parameters refer to
directories visible to the container filesystem.

## API reference

All routes are relative to the API base URL. The tables list the current routes;
`/docs` contains the complete parameter and response schemas.

### Service and health

| Method | Route | Purpose |
|---|---|---|
| `GET` | `/` | Service name, application version, and documentation URL. |
| `GET` | `/healthz` | Checks the application, Confluence, and S3; returns `200` or `503`. |
| `GET` | `/health/confluence` | Checks Confluence access and attempts to report `confluence_version`. |
| `GET` | `/health/s3` | Checks access to the S3-compatible service. |
| `GET` | `/favicon.ico` | Serves the API icon. |

The Confluence version is informational. If the system-info endpoint requires
additional permissions, `confluence_version` may be `null` while the
connectivity check still succeeds.

### Confluence queries

| Method | Route | Purpose |
|---|---|---|
| `GET` | `/get/page/{page_id}` | Title, current version, comment/attachment/direct-child counts, and parent ID. |
| `GET` | `/get/page/{page_id}/tree` | The page and all its descendants. |
| `GET` | `/get/page/{page_id}/versions` | Page version history. |
| `GET` | `/get/page/{page_id}/parent` | Direct parent ID, or `null`. |
| `GET` | `/get/page/{page_id}/children` | IDs of direct children, not all descendants. |
| `GET` | `/get/page/{page_id}/comments` | Footer and inline comments, including configured excluded IDs. |
| `GET` | `/get/page/{page_id}/attachments` | Attachment metadata; does not download binaries. |

`/versions` and `/comments` accept optional `start_timestamp` and
`end_timestamp` query parameters. Boundaries are inclusive and use ISO-8601
timestamps. Values without a timezone are treated as UTC. If
`start_timestamp` is later than `end_timestamp`, the API returns `422`.

These routes query Confluence and do not write to an archive.

Confluence can report a latest version while some earlier versions are no
longer retrievable and return `404`. `/versions` skips those historical
versions and returns the available history, so the returned version numbers may
have gaps. A `404` for the latest version is still returned as an error.

### Spaces

| Method | Route | Purpose |
|---|---|---|
| `GET` | `/get/space/all` | Lists every space that has an accessible homepage, with its key, display name, and homepage page ID. |
| `GET` | `/get/space/{space_name}` | Returns the space homepage page ID and live totals for pages, versions, attachments, and comments. |

`space_name` accepts the space display name or the space key, case-insensitively.
Surrounding whitespace is ignored in both the request and Confluence's stored
name or key. It is a path parameter; URL-encode spaces when calling the route
directly. Names containing slashes are supported.

Only spaces and content visible to the configured token are returned. A space is
valid only when Confluence reports a homepage page ID; spaces without one are
omitted from `/get/space/all` and cannot be used as export targets. If the space
does not exist, is not visible to the token, or has no accessible homepage, the
route returns `404` with an explanatory message.

`/get/space/all` returns:

```json
{
  "spaces": [
    {
      "space_key": "DEV",
      "space_name": "Development",
      "page_id": "101"
    }
  ]
}
```

`/get/space/{space_name}` returns:

```json
{
  "space_key": "DEV",
  "space_name": "Development",
  "root_page_id": "101",
  "total_pages": 12,
  "total_versions": 34,
  "total_attachments": 5,
  "total_comments": 6
}
```

The single-space route computes live Confluence statistics:

- `total_pages`: pages in the space visible to the token.
- `total_versions`: the sum of each page's latest version number. This counts
  version slots; historical versions that Confluence no longer serves are still
  included in the number.
- `total_attachments` and `total_comments`: attachment and comment counts for
  the space, including attachments and comments on content types other than
  pages.

`total_pages` counts pages, not blog posts. The statistics use Confluence CQL
search and can take time for large spaces. The endpoint returns `502` if the
space listing or a statistics query fails. Space results are queried live on
every request and are not cached.

### S3 archive reads

| Method | Route | Purpose |
|---|---|---|
| `GET` | `/get/bucket/{bucket_name}` | Checks bucket access and counts objects. |
| `GET` | `/get/bucket/{bucket_name}/hierarchy` | Reads the hierarchy saved in the bucket's export state. |
| `GET` | `/get/bucket/{bucket_name}/objects` | Paginated listing of archived keys under `pages/`. |
| `GET` | `/get/bucket/{bucket_name}/objects/{key:path}` | Reads an archived JSON or Markdown object. |
| `GET` | `/get/bucket/{bucket_name}/attachment-url?key=...` | Returns a one-hour presigned URL for an attachment binary. |

The hierarchy route describes pages known to the archive; it does not query the
live Confluence tree. The object route serves `.json` and `.md` objects stored
under `pages/`. The attachment route does not proxy the binary; the client
downloads it from the returned URL.

Pagination uses `max_keys` (1–1000) and `continuation_token`. When a listing
returns `is_truncated: true`, pass `next_continuation_token` from the response
as `continuation_token` in the next request.

### Local archive reads

| Method | Route | Purpose |
|---|---|---|
| `GET` | `/get/local/{local_directory_path:path}` | Checks a local directory, counts its files, and returns `full_path`. |
| `GET` | `/get/local/{local_directory_path:path}/hierarchy` | Reads the hierarchy saved in the local export state. |
| `GET` | `/get/local/{local_directory_path:path}/objects` | Paginated listing of archived keys under the local `pages/` directory. |
| `GET` | `/get/local/{local_directory_path:path}/objects/{key:path}` | Reads a local archived JSON or Markdown object. |
| `GET` | `/get/local/{local_directory_path:path}/attachment?key=...` | Streams a local archived attachment binary. |

`local_directory_path` is a path parameter because it may contain slashes.
URL-encode characters such as backslashes when calling the route directly (for
example from `curl`). The directory must already exist and be writable.

Archive objects are grouped under the `pages/` prefix. Use the object listing
routes to discover exact keys; the API accepts the keys returned by those
routes.

### Exports

| Method | Route | Purpose |
|---|---|---|
| `POST` | `/export/page/{page_id}/s3?bucket=...` | Exports one page to S3. Add `recursive=true` to include descendants. |
| `POST` | `/export/page/{page_id}/local?local_directory_path=...` | Exports one page to an existing local directory. Add `recursive=true` to include descendants. |
| `POST` | `/export/space/{space_name}/s3?bucket=...` | Exports a space's homepage subtree recursively to S3. |
| `POST` | `/export/space/{space_name}/local?local_directory_path=...` | Exports a space's homepage subtree recursively to an existing local directory. |
| `POST` | `/export/space/all/s3?bucket=...` | Exports every accessible space sequentially to S3. |
| `POST` | `/export/space/all/local?local_directory_path=...` | Exports every accessible space sequentially to an existing local directory. |

All export routes accept optional inclusive `start_timestamp` and
`end_timestamp` query parameters. The boundaries select page, attachment, and
comment versions independently. A page with no version in the requested
interval is reported as failed; a recursive export continues with the remaining
pages.

Confluence version history can contain gaps: the current version is available
while an older version returns `404`. The export skips a missing historical
version, logs a warning, and continues with the remaining versions. A `404` for
the current (latest) version fails the page export. Missing versions are not
copied from a neighboring version, so the archive can contain gaps in
`versions/<n>.json`.

A non-recursive export archives only the page in the route, including its
versions, comments, and attachments. It does not archive child pages. A
recursive export discovers the requested page's current subtree in Confluence
and processes it sequentially.

Each export writes progress to `export_state.json` in the selected destination.
Repeating the same request updates the archive and adds missing versions.
Exports to different buckets or directories have independent state.

For each page version, the export stores both the original Confluence JSON
(`pages/<page_id>/versions/<n>.json`) and a Markdown rendering of the page body
(`pages/<page_id>/versions/<n>.md`). When re-exporting to an existing archive,
missing `.md` files are generated for versions whose `.json` already exists.

### Markdown rendering

Markdown is generated from the Confluence `body.storage` value and is intended
for browsing and searching the archive. The JSON object remains the
authoritative source; Markdown is best-effort and not a lossless round trip.

The converter handles the common page structures:

- headings, paragraphs, bold/italic/strikethrough text, inline code, and rules;
- ordered and unordered lists, including Confluence task lists as checkboxes;
- tables, with inline formatting and links kept inside their cells;
- page, attachment, URL, and image links, including names with spaces
  (destinations are percent-encoded);
- code macros as fenced blocks, preserving tags, indentation, and entities;
- panels and common macros as blockquotes, and emoticons as text.

Macros without a dedicated rendering are reduced to their readable text
content, so unknown macros do not break the export. Complex macros such as
include, Jira, or diagram macros may produce only a short textual
representation.

The S3 response has this shape:

```json
{
  "page_id": "945796631",
  "recursive": true,
  "bucket": "ccc1",
  "pages_requested": 3,
  "pages_archived": 2,
  "pages_failed": 1,
  "total_versions_exported": 12,
  "total_attachments_exported": 5,
  "total_comments_exported": 8,
  "started_at": "2026-11-18T09:00:00+00:00",
  "finished_at": "2026-11-18T09:00:12.345000+00:00",
  "duration_seconds": 12.345,
  "results": [
    {
      "page_id": "945796631",
      "archived": true,
      "detail": "archived",
      "versions_exported": 4,
      "attachments_exported": 2,
      "comments_exported": 3
    },
    {
      "page_id": "945796632",
      "archived": false,
      "detail": "...",
      "versions_exported": 1,
      "attachments_exported": 0,
      "comments_exported": 0
    }
  ]
}
```

The local response uses `local_directory_path` instead of `bucket`. The fields
mean:

- `pages_requested`: pages selected for this request.
- `pages_archived`: pages whose page, attachment, and comment exports all
  succeeded.
- `pages_failed`: pages with at least one export error.
- `results`: per-page outcome and detail.
- `results[].versions_exported`: page versions present in the archive for that
  page. When timestamp filters are used, only versions in the interval are
  counted; otherwise all archived versions are counted. Missing historical
  versions that Confluence does not return are not counted.
- `results[].attachments_exported`: attachments successfully processed for the
  page. Already-archived attachments skipped by the export are included because
  they are present in the archive.
- `results[].comments_exported`: comments successfully processed for the page,
  with the same already-archived semantics as attachments.
- `total_versions_exported`, `total_attachments_exported`,
  `total_comments_exported`: sums of the per-page counts. A failed page can
  still contribute partial counts for resources exported before the error.
- `started_at`, `finished_at`: request start and finish timestamps in ISO 8601
  UTC.
- `duration_seconds`: wall-clock duration of the request in seconds, rounded to
  three decimal places.

An HTTP `200` response does not guarantee that every resource was archived.
Check `pages_failed` and each `results[].archived` value.

#### Space exports

The single-space export routes resolve `space_name` like the space read routes:
the display name or the space key, case-insensitively. They export the space
homepage with `recursive=true`, so the response contains the normal page export
fields plus `space_key`, `space_name`, and `root_page_id`. A space that does not
exist, is not visible to the token, or has no accessible homepage returns `404`.

The all-spaces routes discover the accessible spaces at request time, the same
way as `/get/space/all`, and export every homepage subtree sequentially. Spaces
without an accessible homepage are omitted entirely and are not counted in
`spaces_requested`. Spaces are not exported in parallel because every space in
one request writes to the same `export_state.json`. A failure in one space is
recorded and does not stop the remaining spaces.

The all-spaces response aggregates the per-space counters and adds a `results`
list:

```json
{
  "bucket": "ccc1",
  "spaces_requested": 2,
  "spaces_archived": 1,
  "spaces_failed": 1,
  "total_pages_requested": 15,
  "total_pages_archived": 14,
  "total_pages_failed": 1,
  "total_versions_exported": 48,
  "total_attachments_exported": 9,
  "total_comments_exported": 12,
  "started_at": "2026-11-18T09:00:00+00:00",
  "finished_at": "2026-11-18T09:05:30.123000+00:00",
  "duration_seconds": 330.123,
  "results": [
    {
      "space_key": "DEV",
      "space_name": "Development",
      "root_page_id": "101",
      "archived": true,
      "detail": "archived",
      "pages_requested": 12,
      "pages_archived": 12,
      "pages_failed": 0,
      "total_versions_exported": 40,
      "total_attachments_exported": 8,
      "total_comments_exported": 10,
      "duration_seconds": 250.1
    },
    {
      "space_key": "OPS",
      "space_name": "Operations",
      "root_page_id": "202",
      "archived": false,
      "detail": "2 of 3 pages archived; 1 failed.",
      "pages_requested": 3,
      "pages_archived": 2,
      "pages_failed": 1,
      "total_versions_exported": 8,
      "total_attachments_exported": 1,
      "total_comments_exported": 2,
      "duration_seconds": 80.0
    }
  ]
}
```

The local variant uses `local_directory_path` instead of `bucket`. The optional
`start_timestamp` and `end_timestamp` filters apply to every exported space. An
all-spaces export returns `502` only when the space listing itself fails; an
individual space failure is reported in `results` while the request still
returns `200`. Check `spaces_failed` and each `results[].archived` value.

### Deletes

| Method | Route | Purpose |
|---|---|---|
| `POST` | `/delete/bucket/{bucket_name}/page/{page_id}?allow=true` | Deletes all archived objects and state records for a page. |
| `POST` | `/delete/bucket/{bucket_name}/page/{page_id}/version/{version_index}?allow=true` | Deletes one archived page version. |
| `POST` | `/delete/bucket/{bucket_name}/page/{page_id}/comment/{comment_index}?allow=true` | Deletes one archived comment and its versions. |
| `POST` | `/delete/local/{local_directory_path:path}/page/{page_id}?allow=true` | Deletes all archived objects and state records for a page from a local directory. |
| `POST` | `/delete/local/{local_directory_path:path}/page/{page_id}/version/{version_index}?allow=true` | Deletes one archived page version from a local directory. |
| `POST` | `/delete/local/{local_directory_path:path}/page/{page_id}/comment/{comment_index}?allow=true` | Deletes one archived comment and its versions from a local directory. |

Delete routes never delete content from Confluence. They are permanent and
require the explicit query parameter `allow=true`; omitting it returns `403`.
`allow=true` is a confirmation guard, not authentication.

The page delete routes accept `recursive` (default `false`). With
`recursive=false`, only the selected page's objects are deleted; its direct
children become independent root-level trees. With `recursive=true`, the API
enumerates the page's current subtree in Confluence, deletes the archived
objects and state records for the page and every descendant, and removes the
entire subtree from the saved hierarchy. Recursive enumeration uses live
Confluence, so descendants that exist only in the archive must be deleted
individually.

Deleting a page removes its `pages/{page_id}/` prefix or directory and removes
the page and its resources from `export_state.json`. Without `recursive`, the
page is removed from the saved hierarchy and its direct children become
independent root-level trees; descendant objects remain. With `recursive=true`,
descendant page objects and hierarchy entries are removed as well.

If the page has no archived objects, the page delete routes return `200` with
`ok: false` and a detail message; they do not return `404`.

Deleting a comment removes that comment's archived files and state record.
Deleting a version removes only the selected page version.

## Errors and status codes

| Status | Meaning |
|---|---|
| `200` | The request completed. For exports, inspect the per-page results for partial failures. |
| `403` | `allow=true` is missing on a delete route, or a local directory is not writable. |
| `404` | A local directory, page version, comment, space, bucket object, or archive key does not exist. Page-level delete routes report a missing page as `200` with `ok: false`. |
| `422` | Invalid or empty path, invalid version/comment index, or invalid timestamp range. |
| `500` | The API could not enumerate a page subtree or process the request. |
| `502` | Confluence, S3, export state, or space statistics could not be read or written. |
| `503` | `/healthz` reports that the application, Confluence, or S3 is unhealthy. |

Validation errors use FastAPI's standard `detail` response. Check the API logs
for upstream errors that are intentionally summarized in the response.

## Security and operations

- The API has no built-in authentication or authorization. Do not expose it
  directly to the internet; restrict access through a gateway or trusted
  network.
- Protect `.env`, the Confluence token, and S3 credentials. Do not put them in
  images, logs, issues, or screenshots.
- The client selects the bucket or local directory per request. Restrict which
  clients can call the API and which destinations they may use.
- Avoid concurrent exports to the same bucket or directory: they share the same
  `export_state.json`.
- Recursive exports and exports with many versions can take a long time.
  Configure proxy and gateway timeouts accordingly.
- Delete routes are irreversible. Verify the destination, page ID, and index
  before calling them.

## Benchmarks

[`benchmarks/summary.md`](benchmarks/summary.md) compares recursive exports of
three page trees (269, 193, and 36 pages) to an S3-compatible bucket and to a
local directory. Local export was consistently faster, with a speedup of
approximately 1.33–1.39x (average 1.36x), and the S3 exports completed with no
page failures. The raw response JSON files are not committed; only the summary
is tracked.

## Tests

Unit tests use mocks and do not require `.env`, a Confluence instance, or an S3
bucket:

```powershell
python -m unittest discover -s tests -p "test_*.py" -v
```

The suite covers the API routes, S3 and local export flows, export state and
hierarchy handling, and the Markdown converter. Tests use mocks and temporary
directories and do not depend on POSIX file modes, so the same suite runs on
Linux and Windows.

The same suite runs in the GitLab pipeline. CI/CD and runner setup are
documented in [`docs/ci.md`](docs/ci.md).
