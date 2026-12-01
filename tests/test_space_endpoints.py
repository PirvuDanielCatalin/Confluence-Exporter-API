import os
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("CONFLUENCE_BASE_URL", "https://confluence.example.test")
os.environ.setdefault("CONFLUENCE_TOKEN", "test-token")
os.environ.setdefault("AWS_ENDPOINT_URL", "http://localhost:4566")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

import api
import confluence_client


class _Response:
    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        return None

    def json(self):
        return self._data


class SpaceEndpointTests(unittest.TestCase):
    def test_space_all_route_precedes_dynamic_space_route(self):
        paths = [
            route.path
            for route in api.app.routes
            if getattr(route, "path", "").startswith("/get/space")
        ]

        self.assertLess(
            paths.index("/get/space/all"),
            paths.index("/get/space/{space_name:path}"),
        )

    def test_list_spaces_returns_only_spaces_with_homepage(self):
        spaces = [
            {"key": "DEV", "name": "Development", "homepage": {"id": 101}},
            {"key": "OPS", "name": "Operations"},
            {
                "key": "ARCH",
                "name": "Archive",
                "_expandable": {"homepage": "/rest/api/content/303"},
            },
        ]

        with patch.object(api, "get_spaces", return_value=spaces):
            result = api.list_confluence_spaces()

        self.assertEqual(
            [space.space_key for space in result.spaces], ["DEV", "ARCH"]
        )
        self.assertEqual(result.spaces[0].space_name, "Development")
        self.assertEqual(result.spaces[0].page_id, "101")
        self.assertEqual(result.spaces[1].page_id, "303")

    def test_list_spaces_reports_upstream_failure(self):
        with patch.object(api, "get_spaces", side_effect=RuntimeError("down")):
            with self.assertRaises(api.HTTPException) as context:
                api.list_confluence_spaces()

        self.assertEqual(context.exception.status_code, 502)
        self.assertIn("Could not list Confluence spaces", context.exception.detail)

    def test_space_details_returns_homepage_and_counts(self):
        space = {
            "key": "DEV",
            "name": "Development",
            "homepage": {"id": 101},
        }
        statistics = {
            "total_pages": 12,
            "total_versions": 34,
            "total_attachments": 5,
            "total_comments": 6,
        }

        with (
            patch.object(api, "find_space", return_value=space),
            patch.object(
                api, "get_space_statistics", return_value=statistics
            ) as get_statistics,
        ):
            result = api.get_space_details("Development")

        self.assertEqual(result.space_key, "DEV")
        self.assertEqual(result.space_name, "Development")
        self.assertEqual(result.root_page_id, "101")
        self.assertEqual(result.total_pages, 12)
        self.assertEqual(result.total_versions, 34)
        self.assertEqual(result.total_attachments, 5)
        self.assertEqual(result.total_comments, 6)
        get_statistics.assert_called_once_with("DEV")

    def test_space_details_rejects_missing_or_inaccessible_space(self):
        with patch.object(api, "find_space", return_value=None):
            with self.assertRaises(api.HTTPException) as context:
                api.get_space_details("Missing")

        self.assertEqual(context.exception.status_code, 404)
        self.assertIn("does not exist or the token cannot access", context.exception.detail)

    def test_space_details_rejects_space_without_homepage(self):
        space = {"key": "DEV", "name": "Development"}

        with (
            patch.object(api, "find_space", return_value=space),
            patch.object(api, "get_space_statistics") as get_statistics,
        ):
            with self.assertRaises(api.HTTPException) as context:
                api.get_space_details("Development")

        self.assertEqual(context.exception.status_code, 404)
        self.assertIn("no accessible homepage", context.exception.detail)
        get_statistics.assert_not_called()

    def test_space_details_rejects_empty_name(self):
        with self.assertRaises(api.HTTPException) as context:
            api.get_space_details("   ")

        self.assertEqual(context.exception.status_code, 422)

    def test_space_details_reports_statistics_failure(self):
        space = {
            "key": "DEV",
            "name": "Development",
            "homepage": {"id": 101},
        }

        with (
            patch.object(api, "find_space", return_value=space),
            patch.object(
                api,
                "get_space_statistics",
                side_effect=RuntimeError("search unavailable"),
            ),
        ):
            with self.assertRaises(api.HTTPException) as context:
                api.get_space_details("Development")

        self.assertEqual(context.exception.status_code, 502)
        self.assertIn("Could not compute statistics", context.exception.detail)


class ConfluenceSpaceClientTests(unittest.TestCase):
    def test_get_spaces_follows_pagination_and_expands_homepage(self):
        responses = [
            _Response(
                {
                    "results": [
                        {"key": "DEV", "name": "Development", "homepage": {"id": 1}}
                    ],
                    "_links": {"next": "/rest/api/space?start=1"},
                }
            ),
            _Response(
                {
                    "results": [
                        {
                            "key": "OPS",
                            "name": "Operations",
                            "homepage": {"id": 2},
                        }
                    ],
                    "_links": {},
                }
            ),
        ]

        with patch.object(
            confluence_client.confluence, "get", side_effect=responses
        ) as get:
            spaces = confluence_client.get_spaces()

        self.assertEqual([space["key"] for space in spaces], ["DEV", "OPS"])
        self.assertEqual(
            get.call_args_list[0].kwargs["params"]["expand"], "homepage"
        )
        self.assertEqual(get.call_args_list[1].kwargs["params"]["start"], 1)

    def test_get_spaces_skips_spaces_without_homepage(self):
        response = _Response(
            {
                "results": [
                    {
                        "key": "DEV",
                        "name": "Development",
                        "homepage": {"id": 1},
                    },
                    {"key": "OPS", "name": "Operations"},
                ],
                "_links": {},
            }
        )

        with patch.object(
            confluence_client.confluence, "get", return_value=response
        ):
            spaces = confluence_client.get_spaces()

        self.assertEqual([space["key"] for space in spaces], ["DEV"])

    def test_find_space_matches_name_case_insensitively_then_key(self):
        spaces = [
            {"key": "DEV", "name": "Development Space", "homepage": {"id": 1}},
            {"key": "OPS", "name": "Operations", "homepage": {"id": 2}},
            {"key": "EMPTY", "name": "Empty Space"},
        ]

        with patch.object(
            confluence_client, "get_spaces", return_value=spaces
        ):
            by_name = confluence_client.find_space("development space")
            by_key = confluence_client.find_space("ops")
            missing = confluence_client.find_space("missing")
            without_homepage = confluence_client.find_space("empty space")

        self.assertEqual(by_name["key"], "DEV")
        self.assertEqual(by_key["key"], "OPS")
        self.assertIsNone(missing)
        self.assertIsNone(without_homepage)

    def test_find_space_ignores_surrounding_whitespace_in_names(self):
        spaces = [
            {
                "key": "CLOUD",
                "name": "Cloud Capabilities ",
                "homepage": {"id": 1},
            },
        ]

        with patch.object(
            confluence_client, "get_spaces", return_value=spaces
        ):
            by_name = confluence_client.find_space("Cloud Capabilities")
            by_padded_name = confluence_client.find_space(
                "  cloud capabilities  "
            )
            by_key = confluence_client.find_space(" cloud ")

        self.assertEqual(by_name["key"], "CLOUD")
        self.assertEqual(by_padded_name["key"], "CLOUD")
        self.assertEqual(by_key["key"], "CLOUD")

    def test_get_space_statistics_counts_pages_versions_and_resources(self):
        calls = []

        def fake_get(url, params=None, timeout=None):
            params = dict(params or {})
            calls.append((url, params))
            cql = params.get("cql", "")

            if cql.startswith("type = page"):
                if params.get("start") == 0:
                    return _Response(
                        {
                            "results": [
                                {"version": {"number": 3}},
                                {"version": {"number": 5}},
                            ],
                            "_links": {"next": "/rest/api/content/search?start=2"},
                        }
                    )
                return _Response(
                    {
                        "results": [{"version": {"number": 2}}],
                        "_links": {},
                    }
                )
            if cql.startswith("type = attachment"):
                return _Response({"totalSize": 7})
            if cql.startswith("type = comment"):
                return _Response({"totalSize": 4})
            raise AssertionError(f"Unexpected CQL: {cql}")

        with patch.object(confluence_client.confluence, "get", side_effect=fake_get):
            statistics = confluence_client.get_space_statistics("DEV")

        self.assertEqual(
            statistics,
            {
                "total_pages": 3,
                "total_versions": 10,
                "total_attachments": 7,
                "total_comments": 4,
            },
        )
        page_calls = [
            params for _, params in calls if params.get("cql", "").startswith("type = page")
        ]
        self.assertEqual(page_calls[0]["start"], 0)
        self.assertEqual(page_calls[0]["limit"], 200)
        self.assertEqual(page_calls[0]["expand"], "version")
        self.assertEqual(page_calls[1]["start"], 2)
        count_calls = [
            params
            for _, params in calls
            if params.get("cql", "").startswith(("type = attachment", "type = comment"))
        ]
        self.assertTrue(all(params["limit"] == 0 for params in count_calls))
        self.assertIn('space = "DEV"', page_calls[0]["cql"])


class SpaceExportEndpointTests(unittest.TestCase):
    def test_space_export_routes_are_registered_static_first(self):
        paths = [
            route.path
            for route in api.app.routes
            if getattr(route, "path", "").startswith("/export/space")
        ]

        self.assertLess(
            paths.index("/export/space/all/s3"),
            paths.index("/export/space/{space_name:path}/s3"),
        )
        self.assertLess(
            paths.index("/export/space/all/local"),
            paths.index("/export/space/{space_name:path}/local"),
        )

    def test_export_space_s3_uses_homepage_and_recursive_export(self):
        archive = _s3_archive()

        with (
            patch.object(
                api,
                "_resolve_space_root",
                return_value=("DEV", "Development", "101"),
            ),
            patch.object(api, "_archive", return_value=archive) as archive_mock,
        ):
            result = api.export_space_s3("Development", bucket="test-bucket")

        self.assertIsInstance(result, api.SpaceArchiveResponse)
        self.assertEqual(result.space_key, "DEV")
        self.assertEqual(result.space_name, "Development")
        self.assertEqual(result.root_page_id, "101")
        self.assertEqual(result.pages_archived, 2)
        archive_mock.assert_called_once_with(
            "101",
            True,
            bucket="test-bucket",
            local_directory=None,
            start_timestamp=None,
            end_timestamp=None,
        )

    def test_export_space_passes_timestamp_bounds(self):
        start = datetime(2024, 1, 1, tzinfo=timezone.utc)
        end = datetime(2024, 6, 1, tzinfo=timezone.utc)

        with (
            patch.object(
                api,
                "_resolve_space_root",
                return_value=("DEV", "Development", "101"),
            ),
            patch.object(
                api, "_archive", return_value=_s3_archive()
            ) as archive_mock,
        ):
            api.export_space_s3(
                "Development",
                bucket="test-bucket",
                start_timestamp=start,
                end_timestamp=end,
            )

        self.assertEqual(archive_mock.call_args.kwargs["start_timestamp"], start)
        self.assertEqual(archive_mock.call_args.kwargs["end_timestamp"], end)

    def test_export_space_local_uses_local_directory(self):
        archive = _local_archive()

        with (
            patch.object(
                api,
                "_resolve_space_root",
                return_value=("DEV", "Development", "101"),
            ),
            patch.object(api, "_archive", return_value=archive) as archive_mock,
        ):
            result = api.export_space_local(
                "Development", local_directory_path="/tmp/archive"
            )

        self.assertIsInstance(result, api.SpaceLocalArchiveResponse)
        self.assertEqual(result.space_key, "DEV")
        self.assertEqual(result.local_directory_path, "/tmp/archive")
        archive_mock.assert_called_once_with(
            "101",
            True,
            bucket=None,
            local_directory="/tmp/archive",
            start_timestamp=None,
            end_timestamp=None,
        )

    def test_export_space_rejects_missing_space(self):
        with (
            patch.object(api, "find_space", return_value=None),
            patch.object(api, "_archive") as archive_mock,
        ):
            with self.assertRaises(api.HTTPException) as context:
                api.export_space_s3("Missing", bucket="test-bucket")

        self.assertEqual(context.exception.status_code, 404)
        self.assertIn("does not exist or the token cannot access", context.exception.detail)
        archive_mock.assert_not_called()

    def test_export_all_spaces_s3_aggregates_results(self):
        spaces = [
            {"key": "DEV", "name": "Development", "homepage": {"id": 101}},
            {"key": "OPS", "name": "Operations", "homepage": {"id": 202}},
        ]
        archives = [
            _s3_archive(
                page_id="101",
                pages_requested=2,
                pages_archived=2,
                pages_failed=0,
                total_versions_exported=5,
                total_attachments_exported=3,
                total_comments_exported=4,
            ),
            _s3_archive(
                page_id="202",
                pages_requested=1,
                pages_archived=0,
                pages_failed=1,
                total_versions_exported=0,
                total_attachments_exported=0,
                total_comments_exported=0,
            ),
        ]

        with (
            patch.object(api, "get_spaces", return_value=spaces),
            patch.object(
                api, "_archive", side_effect=archives
            ) as archive_mock,
        ):
            result = api.export_all_spaces_s3("test-bucket")

        self.assertIsInstance(result, api.AllSpacesS3ArchiveResponse)
        self.assertEqual(result.bucket, "test-bucket")
        self.assertEqual(result.spaces_requested, 2)
        self.assertEqual(result.spaces_archived, 1)
        self.assertEqual(result.spaces_failed, 1)
        self.assertEqual(result.total_pages_requested, 3)
        self.assertEqual(result.total_pages_archived, 2)
        self.assertEqual(result.total_pages_failed, 1)
        self.assertEqual(result.total_versions_exported, 5)
        self.assertEqual(result.total_attachments_exported, 3)
        self.assertEqual(result.total_comments_exported, 4)
        self.assertEqual(
            [
                (call.args, call.kwargs["bucket"])
                for call in archive_mock.call_args_list
            ],
            [(("101", True), "test-bucket"), (("202", True), "test-bucket")],
        )

    def test_export_all_spaces_continues_after_per_space_failures(self):
        spaces = [
            {"key": "DEV", "name": "Development", "homepage": {"id": 101}},
            {"key": "OPS", "name": "Operations", "homepage": {"id": 202}},
        ]

        def fake_archive(page_id, recursive, **kwargs):
            if page_id == "101":
                raise RuntimeError("boom")
            if page_id == "202":
                raise api.HTTPException(status_code=500, detail="state failed")
            return _s3_archive(page_id=page_id)

        with (
            patch.object(api, "get_spaces", return_value=spaces),
            patch.object(api, "_archive", side_effect=fake_archive) as archive_mock,
        ):
            result = api.export_all_spaces_s3("test-bucket")

        self.assertEqual(result.spaces_requested, 2)
        self.assertEqual(result.spaces_archived, 0)
        self.assertEqual(result.spaces_failed, 2)
        self.assertEqual(archive_mock.call_count, 2)
        self.assertIn("boom", result.results[0].detail)
        self.assertEqual(result.results[1].detail, "state failed")
        self.assertFalse(result.results[1].archived)

    def test_export_all_spaces_skips_spaces_without_homepage(self):
        spaces = [
            {"key": "DEV", "name": "Development", "homepage": {"id": 101}},
            {"key": "EMPTY", "name": "Empty"},
        ]

        with (
            patch.object(api, "get_spaces", return_value=spaces),
            patch.object(api, "_archive", return_value=_s3_archive()) as archive_mock,
        ):
            result = api.export_all_spaces_s3("test-bucket")

        self.assertEqual(result.spaces_requested, 1)
        self.assertEqual(result.spaces_archived, 1)
        self.assertEqual(result.spaces_failed, 0)
        self.assertEqual([item.space_key for item in result.results], ["DEV"])
        self.assertEqual(archive_mock.call_count, 1)

    def test_export_all_spaces_reports_listing_failure(self):
        with patch.object(api, "get_spaces", side_effect=RuntimeError("down")):
            with self.assertRaises(api.HTTPException) as context:
                api.export_all_spaces_s3("test-bucket")

        self.assertEqual(context.exception.status_code, 502)
        self.assertIn("Could not list Confluence spaces", context.exception.detail)

    def test_export_all_spaces_local_resolves_directory_once(self):
        spaces = [
            {"key": "DEV", "name": "Development", "homepage": {"id": 101}},
        ]

        with (
            patch.object(api, "get_spaces", return_value=spaces),
            patch.object(
                api,
                "_resolve_local_directory",
                return_value=Path("/resolved/archive"),
            ) as resolve_mock,
            patch.object(
                api, "_archive", return_value=_local_archive()
            ) as archive_mock,
        ):
            result = api.export_all_spaces_local("/requested/archive")

        self.assertIsInstance(result, api.AllSpacesLocalArchiveResponse)
        self.assertEqual(result.local_directory_path, "/requested/archive")
        resolve_mock.assert_called_once_with(
            "/requested/archive", require_writable=True
        )
        self.assertEqual(
            archive_mock.call_args.kwargs["local_directory"],
            "/resolved/archive",
        )


def _s3_archive(**overrides):
    data = {
        "page_id": "101",
        "recursive": True,
        "bucket": "test-bucket",
        "pages_requested": 2,
        "pages_archived": 2,
        "pages_failed": 0,
        "total_versions_exported": 5,
        "total_attachments_exported": 3,
        "total_comments_exported": 4,
        "results": [],
    }
    data.update(overrides)
    return api.ArchiveResponse(**data)


def _local_archive(**overrides):
    data = {
        "page_id": "101",
        "recursive": True,
        "local_directory_path": "/tmp/archive",
        "pages_requested": 2,
        "pages_archived": 2,
        "pages_failed": 0,
        "total_versions_exported": 5,
        "total_attachments_exported": 3,
        "total_comments_exported": 4,
        "results": [],
    }
    data.update(overrides)
    return api.LocalArchiveResponse(**data)


if __name__ == "__main__":
    unittest.main()
