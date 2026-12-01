# CI/CD and runner setup

The GitLab pipeline is defined in `.gitlab-ci.yml`. It runs on a self-hosted
runner that uses the **shell** executor.

## Pipeline triggers

- Every commit in a merge request runs the `test`, `build`, and `scan` jobs.
- Every update to `main` runs the complete pipeline. A merge into `main` and a
  direct push to `main` are both push pipelines, so they behave identically:
  versioning, image build, image scan, registry push, and release all run.
- Direct pushes to other branches do not create a pipeline unless they belong
  to a merge request.

## Runner prerequisites

The runner host must provide:

- `python3` and `python3-venv`
- `git`
- Docker Engine, with the runner user in the `docker` group
- `gitleaks` `8.30.1`
- `trivy` `0.76.2`

The pipeline fails with an explicit message when Docker, `gitleaks`, or `trivy`
is missing. The runner provisioning script installs these tools and pins the
scanner versions.

The shell executor must use a working directory owned by the runner job user
(`gitlab-runner`). The provisioning script uses `/home/gitlab-runner`; do not
use `/home/ubuntu`, because that home directory is commonly `750
ubuntu:ubuntu` and the job user cannot traverse it.

## Pipeline stages

| Stage | Job | Runs on | Purpose |
|---|---|---|---|
| `test` | `python_dependencies_test` | MR commits and `main` | Installs `requirements.txt`, runs `pip check`, imports the application, and runs all unit tests. |
| `test` | `static_code_analysis` | MR commits and `main` | Runs `flake8` and `bandit` over every application module (including `confluence_to_markdown.py`) and the tests; publishes `bandit-report.json`. |
| `test` | `secret_scanning` | MR commits and `main` | Runs `gitleaks detect` over the full Git history; publishes `gitleaks-report.json`. |
| `version` | `prepare_version` | `main` only | Computes the next patch version and publishes the new `VERSION` file as an artifact. It does not commit or tag yet. |
| `build` | `docker_build` | MR commits and `main` | Builds the image with `--pull --no-cache`, disables BuildKit provenance/SBOM attestations, runs an in-image import smoke test, and saves it as `image.tar`. It never logs in to or pushes to the registry. |
| `scan` | `docker_image_scan` | MR commits and `main` | Scans the exact `image.tar` with Trivy. Fixable `HIGH` and `CRITICAL` vulnerabilities fail the job; publishes `trivy-report.json`. |
| `push` | `docker_push` | `main` only | Loads the scanned image, tags it with the release version and `latest`, and pushes it to the GitLab Container Registry. |
| `release` | `release_version` | `main` only | Commits the precomputed `VERSION` and creates/pushes the `vX.Y.Z` Git tag after the image was pushed successfully. |

Pull-request pipelines run unit tests and all three scans, but cannot publish an
image or bump the version. Versioning, registry pushes, and Git tags happen only
after changes reach `main` and the tests and image scan succeed.

The image is transferred from `docker_build` to `docker_image_scan` and
`docker_push` as a pipeline artifact (`image.tar`). The artifact expires after
one day. If the GitLab instance enforces a small maximum artifact size, raise
the limit for this project or switch the build/scan/push jobs to a registry
staging tag.

### Image import smoke test

`docker_build` runs the built image with dummy configuration and executes
`python -c "import api"` before saving it. This catches a runtime module that is
missing from the Dockerfile `COPY` list or a syntax error before the image
reaches the registry. When adding a runtime module, add it to the `COPY` line
and to the `flake8` and `bandit` file lists in `static_code_analysis`.

### Test portability

The unit suite runs unchanged on the Linux runner and on Windows workstations.
Tests mock Confluence and S3, use temporary directories, and avoid POSIX-only
assumptions. A permission test patches `os.access` because `chmod` does not
revoke write access for the current user on Windows.

### Registry compatibility

Docker BuildKit attaches provenance and SBOM attestations by default. They
produce an OCI manifest list that the GitLab Container Registry rejects with:

```text
error from registry: blob unknown to registry
```

`docker_build` therefore passes `--provenance=false --sbom=false` and publishes
a plain single-manifest image. Keep those flags when changing the build
command. With `docker buildx build`, the equivalent setting is
`BUILDX_NO_DEFAULT_ATTESTATIONS=1`.

The job also builds with `--no-cache`. A runner that built this image before
the flags were added can still have a cached image with an attestation manifest,
which would reproduce the registry error. If you remove `--no-cache`, clear the
builder cache first with `docker builder prune -f`.

The runtime image upgrades Debian packages and removes `pip`, `setuptools`, and
`wheel` after installing the application dependencies. They are build tools, and
the pip distributions bundled in the base image contain vendored libraries that
Trivy reports as vulnerable. The runtime image therefore has no package manager;
rebuild the image to change dependencies.

## Required GitLab settings

- The runner must have the `confluence-export` tag used by `.gitlab-ci.yml`.
- `release_version` pushes a commit and a tag with `CI_JOB_TOKEN`. Either allow
  Git push requests for job tokens in **Settings → CI/CD → Job token
  permissions**, or define a masked `GITLAB_PAT_TOKEN` CI/CD variable that
  contains a project access token with the `write_repository` scope. The job
  uses `GITLAB_PAT_TOKEN` when it is present and falls back to
  `CI_JOB_TOKEN` otherwise.
- If `main` is protected, allow the release identity to push to it, or configure
  the protected-branch push rules accordingly. Signed-commit enforcement on
  `main` also rejects the CI release commit unless the commit is signed.
- `[skip ci]` in the release commit prevents a second pipeline after the version
  bump.

If `release_version` fails with exit code `128` at `git push`, the push was
rejected. The job log shows the Git error. The most common causes are the job
token Git-push permission above, a protected `main`, or required signed
commits. The job also skips the release when the `vX.Y.Z` tag already exists,
so a retry does not fail on an existing tag.

## Runner workspace permissions

The shell executor reuses its build directory. A runner whose working directory
is `/home/ubuntu` can fail during preparation because jobs run as
`gitlab-runner`, while `/home/ubuntu` is usually `750 ubuntu:ubuntu`:

```text
rm: cannot remove '.../gitlab_runner_env': Permission denied
```

Use a dedicated directory owned by `gitlab-runner` instead. The provisioning
script creates it and installs the service with:

```bash
sudo install -d -o gitlab-runner -g gitlab-runner -m 0750 \
  /home/gitlab-runner /home/gitlab-runner/builds /home/gitlab-runner/cache
sudo gitlab-runner install \
  --user gitlab-runner \
  --working-directory /home/gitlab-runner
```

For an existing runner, verify the effective service command and permissions:

```bash
systemctl cat gitlab-runner | grep -- --working-directory
sudo -u gitlab-runner bash -lc \
  'cd /home/gitlab-runner/builds && mkdir -p .check && rmdir .check'
```

If the service still uses `/home/ubuntu`, stop the runner, reinstall the service
with the command above, then start it:

```bash
sudo gitlab-runner stop
sudo gitlab-runner uninstall
sudo install -d -o gitlab-runner -g gitlab-runner -m 0750 \
  /home/gitlab-runner /home/gitlab-runner/builds /home/gitlab-runner/cache
sudo gitlab-runner install \
  --user gitlab-runner \
  --working-directory /home/gitlab-runner
sudo systemctl enable gitlab-runner
sudo gitlab-runner start
```

Do not run the same shell runner alternately as `root` and `ubuntu`.
