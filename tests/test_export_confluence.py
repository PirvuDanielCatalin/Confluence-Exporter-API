import os
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch
from requests.exceptions import HTTPError

os.environ.setdefault("CONFLUENCE_BASE_URL", "https://confluence.example.test")
os.environ.setdefault("CONFLUENCE_TOKEN", "test-token")
os.environ.setdefault("AWS_ENDPOINT_URL", "http://localhost:4566")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

import export_confluence
from storage import upload_json


class FilteredExportMetadataTests(unittest.TestCase):
    def setUp(self):
        self.state = {
            "pages": {},
            "attachments": {},
            "comments": {},
            "stats": {},
        }

    def test_filtered_page_export_creates_missing_page_metadata(self):
        current_page = {
            "title": "Child page",
            "version": {"number": 1},
            "ancestors": [{"id": "10"}],
            "body": {"storage": {"value": "<p>Hello</p>"}},
        }
        with (
            patch.object(export_confluence, "get_page", return_value=current_page),
            patch.object(
                export_confluence,
                "object_exists",
                side_effect=lambda key, bucket=None, local_directory=None: key.endswith(
                    "/versions/1.json"
                ),
            ),
            patch.object(export_confluence, "upload_json") as upload_json,
            patch.object(export_confluence, "upload_text") as upload_text,
            patch.object(export_confluence.state_module, "save_state"),
        ):
            export_confluence.export_page(
                "20",
                self.state,
                bucket="archive",
                version_numbers={1},
                include_metadata=False,
            )

        upload_text.assert_called_once_with(
            "pages/20/versions/1.md",
            "Hello\n",
            bucket="archive",
        )
        upload_json.assert_called_once_with(
            "pages/20/metadata.json",
            current_page,
            bucket="archive",
        )

    def test_filtered_page_export_does_not_replace_existing_metadata(self):
        self.state["pages"]["20"] = {
            "title": "Current Confluence title",
            "latest_confluence_version": 1,
            "exported_versions": [1],
            "status": "completed",
        }
        with (
            patch.object(
                export_confluence,
                "get_page",
                return_value={
                    "title": "Current Confluence title",
                    "version": {"number": 1},
                    "ancestors": [],
                },
            ),
            patch.object(export_confluence, "object_exists", return_value=True),
            patch.object(export_confluence, "upload_json") as upload_json,
            patch.object(export_confluence.state_module, "save_state"),
        ):
            export_confluence.export_page(
                "20",
                self.state,
                bucket="archive",
                version_numbers={1},
                include_metadata=False,
            )

        upload_json.assert_not_called()

    def test_filtered_attachment_export_creates_missing_metadata(self):
        current_attachment = {
            "title": "attachment.pdf",
            "version": {"number": 1},
            "metadata": {"mediaType": "application/pdf"},
            "_links": {"download": "/download/attachment.pdf"},
        }

        def object_exists(key, bucket=None):
            return "/versions/" in key

        with (
            patch.object(
                export_confluence,
                "get_page",
                return_value=current_attachment,
            ),
            patch.object(
                export_confluence,
                "object_exists",
                side_effect=object_exists,
            ),
            patch.object(export_confluence, "upload_json") as upload_json,
            patch.object(export_confluence.state_module, "save_state"),
        ):
            export_confluence.export_attachment(
                "10",
                "att-20",
                self.state,
                bucket="archive",
                version_numbers=[1],
                include_metadata=False,
            )

        upload_json.assert_called_once_with(
            "pages/10/attachments/att-20/metadata.json",
            current_attachment,
            bucket="archive",
        )

    def test_filtered_comment_export_creates_missing_metadata(self):
        current_comment = {
            "title": "Page comment",
            "version": {"number": 1},
            "extensions": {"location": "footer"},
        }
        with (
            patch.object(
                export_confluence,
                "get_page",
                return_value=current_comment,
            ),
            patch.object(
                export_confluence,
                "object_exists",
                side_effect=lambda key, bucket=None: key.endswith("/versions/1.json"),
            ),
            patch.object(export_confluence, "upload_json") as upload_json,
            patch.object(export_confluence.state_module, "save_state"),
        ):
            export_confluence.export_comment(
                "10",
                "comment-20",
                self.state,
                bucket="archive",
                version_numbers=[1],
                include_metadata=False,
            )

        upload_json.assert_called_once_with(
            "pages/10/comments/comment-20/metadata.json",
            current_comment,
            bucket="archive",
        )

    def test_page_export_writes_and_resumes_from_local_directory(self):
        current_page = {
            "title": "Local page",
            "version": {"number": 1},
            "ancestors": [],
            "body": {"storage": {"value": "<p>Hello <strong>world</strong></p>"}},
        }
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(
                export_confluence,
                "get_page",
                side_effect=[current_page, current_page],
            ):
                export_confluence.export_page(
                    "20",
                    self.state,
                    local_directory=directory,
                )

            page_dir = Path(directory) / "pages" / "20"
            self.assertTrue((page_dir / "versions" / "1.json").is_file())
            self.assertTrue((page_dir / "versions" / "1.md").is_file())
            self.assertTrue((page_dir / "metadata.json").is_file())
            self.assertTrue((Path(directory) / "export_state.json").is_file())
            self.assertEqual(
                json.loads((page_dir / "versions" / "1.json").read_text())["title"],
                "Local page",
            )
            self.assertIn(
                "Hello **world**",
                (page_dir / "versions" / "1.md").read_text(encoding="utf-8"),
            )

            restored_state = export_confluence.state_module.load_state(
                "20",
                local_directory=directory,
            )
            with patch.object(export_confluence, "get_page", return_value=current_page):
                result = export_confluence.export_page(
                    "20",
                    restored_state,
                    local_directory=directory,
                )

        self.assertTrue(result["skipped"])

    def test_page_export_backfills_missing_markdown(self):
        current_page = {
            "title": "Backfill page",
            "version": {"number": 2},
            "ancestors": [],
            "body": {"storage": {"value": "<p>Version body</p>"}},
        }
        version_one = {**current_page, "version": {"number": 1}}
        version_two = {**current_page, "version": {"number": 2}}
        with tempfile.TemporaryDirectory() as directory:
            versions_dir = Path(directory) / "pages" / "20" / "versions"
            versions_dir.mkdir(parents=True)
            (versions_dir / "1.json").write_text(
                json.dumps(version_one, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            (versions_dir / "2.json").write_text(
                json.dumps(version_two, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            original_one = (versions_dir / "1.json").read_text(encoding="utf-8")

            with patch.object(
                export_confluence,
                "get_page",
                side_effect=[current_page, version_one, version_two],
            ) as get_page:
                result = export_confluence.export_page(
                    "20",
                    self.state,
                    local_directory=directory,
                )

            self.assertEqual(result["versions_exported"], 2)
            self.assertFalse(result["skipped"])
            self.assertTrue((versions_dir / "1.md").is_file())
            self.assertTrue((versions_dir / "2.md").is_file())
            self.assertIn(
                "Version body",
                (versions_dir / "1.md").read_text(encoding="utf-8"),
            )
            self.assertEqual(
                (versions_dir / "1.json").read_text(encoding="utf-8"),
                original_one,
            )
            self.assertEqual(get_page.call_count, 3)

    def test_attachment_export_writes_binary_and_metadata_locally(self):
        attachment = {
            "title": "attachment.pdf",
            "version": {"number": 1},
            "metadata": {"mediaType": "application/pdf"},
            "_links": {"download": "/download/attachment.pdf"},
        }
        response = Mock()
        response.iter_content.return_value = [b"local attachment data"]
        response_context = MagicMock()
        response_context.__enter__.return_value = response

        with tempfile.TemporaryDirectory() as directory:
            with (
                patch.object(export_confluence, "get_page", return_value=attachment),
                patch("storage.confluence.get", return_value=response_context),
            ):
                export_confluence.export_attachment(
                    "10",
                    "att-20",
                    self.state,
                    local_directory=directory,
                )

            attachment_dir = Path(directory) / "pages" / "10" / "attachments" / "att-20"
            self.assertEqual(
                (attachment_dir / "versions" / "1.pdf").read_bytes(),
                b"local attachment data",
            )
            self.assertTrue((attachment_dir / "metadata.json").is_file())
            self.assertTrue(
                (attachment_dir / "versions" / "1.metadata.json").is_file()
            )

    def test_comment_export_writes_versions_and_metadata_locally(self):
        comment = {
            "title": "Local comment",
            "version": {"number": 1},
            "extensions": {"location": "footer"},
        }
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(
                export_confluence,
                "get_page",
                return_value=comment,
            ):
                result = export_confluence.export_page_comments(
                    "10",
                    self.state,
                    local_directory=directory,
                    comments=[{"id": "comment-30"}],
                )

            comment_dir = (
                Path(directory) / "pages" / "10" / "comments" / "comment-30"
            )
            self.assertEqual(result["failed"], [])
            self.assertTrue((comment_dir / "versions" / "1.json").is_file())
            self.assertTrue((comment_dir / "metadata.json").is_file())

    def test_page_export_skips_missing_confluence_versions_and_saves_available(self):
        current_page = {
            "title": "Gap page",
            "version": {"number": 5},
            "ancestors": [],
        }

        def object_exists(key, bucket=None, local_directory=None):
            return False

        with (
            patch.object(
                export_confluence,
                "get_page",
                side_effect=[
                    current_page,
                    HTTPError("404 Client Error", response=Mock(status_code=404)),
                    HTTPError("404 Client Error", response=Mock(status_code=404)),
                    HTTPError("404 Client Error", response=Mock(status_code=404)),
                    HTTPError("404 Client Error", response=Mock(status_code=404)),
                    current_page,
                ],
            ) as get_page,
            patch.object(export_confluence, "object_exists", side_effect=object_exists),
            patch.object(export_confluence, "upload_json") as upload_json,
            patch.object(export_confluence, "upload_text") as upload_text,
            patch.object(export_confluence.state_module, "save_state"),
        ):
            result = export_confluence.export_page(
                "82119263", self.state, bucket="archive"
            )

        self.assertEqual(result["versions_exported"], 1)
        self.assertFalse(result["skipped"])
        self.assertEqual(
            self.state["pages"]["82119263"]["exported_versions"], [5]
        )
        upload_json.assert_any_call(
            "pages/82119263/versions/5.json", current_page, bucket="archive"
        )
        upload_json.assert_any_call(
            "pages/82119263/metadata.json", current_page, bucket="archive"
        )
        upload_text.assert_called_once_with(
            "pages/82119263/versions/5.md", "", bucket="archive"
        )
        self.assertEqual(get_page.call_count, 6)

    def test_page_export_does_not_skip_a_missing_latest_version(self):
        current_page = {
            "title": "Broken page",
            "version": {"number": 5},
            "ancestors": [],
        }
        missing = HTTPError(
            "404 Client Error", response=Mock(status_code=404)
        )

        with (
            patch.object(
                export_confluence,
                "get_page",
                side_effect=[current_page] + [missing] * 5,
            ),
            patch.object(export_confluence, "object_exists", return_value=False),
            patch.object(export_confluence, "upload_json"),
            patch.object(export_confluence, "upload_text"),
            patch.object(export_confluence.state_module, "save_state"),
        ):
            with self.assertRaises(HTTPError):
                export_confluence.export_page(
                    "82119263", self.state, bucket="archive"
                )

        self.assertEqual(self.state["pages"]["82119263"]["status"], "failed")

    def test_local_storage_rejects_archive_paths_outside_output_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ValueError):
                upload_json(
                    "../outside.json",
                    {"unsafe": True},
                    local_directory=directory,
                )
            self.assertFalse((Path(directory).parent / "outside.json").exists())


if __name__ == "__main__":
    unittest.main()
