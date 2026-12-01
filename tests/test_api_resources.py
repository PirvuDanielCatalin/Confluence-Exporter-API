import os
import unittest
from datetime import datetime
from unittest.mock import Mock, patch
from requests.exceptions import HTTPError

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
        self.data = data

    def raise_for_status(self):
        return None

    def json(self):
        return self.data


class ApiResourceTests(unittest.TestCase):
    def test_favicon_route_serves_the_included_icon_file(self):
        from pathlib import Path

        response = api.favicon()

        self.assertTrue(Path(response.path).is_file())
        self.assertEqual(response.media_type, "image/vnd.microsoft.icon")

    def test_page_and_bucket_are_not_environment_configuration(self):
        import confluence_s3_config

        self.assertFalse(hasattr(confluence_s3_config, "CONFLUENCE_PAGE_ID"))
        self.assertFalse(hasattr(confluence_s3_config, "S3_BUCKET"))
        self.assertFalse(hasattr(confluence_s3_config, "LOCAL_DIRECTORY"))

    def test_local_directory_must_exist_and_is_not_created(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / "missing"
            with self.assertRaises(api.HTTPException) as raised:
                api._resolve_local_directory(str(missing))

            self.assertEqual(raised.exception.status_code, 404)
            self.assertFalse(missing.exists())

    def test_local_directory_accepts_absolute_path_without_data_root_restriction(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            # Previously rejected as absolute; now accepted when it exists.
            result = api._resolve_local_directory(directory)
            self.assertTrue(result.is_dir())
            self.assertEqual(result, Path(directory).resolve())

    def test_healthz_reports_healthy_only_when_both_integrations_pass(self):
        healthy = api.CheckResponse(ok=True, detail="available")
        with (
            patch.object(api, "check_confluence", return_value=healthy),
            patch.object(api, "check_s3", return_value=healthy),
        ):
            result = api.healthz()
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.body, b"OK")

        unhealthy = api.CheckResponse(ok=False, detail="unavailable")
        with (
            patch.object(api, "check_confluence", return_value=unhealthy),
            patch.object(api, "check_s3", return_value=healthy),
        ):
            result = api.healthz()
        self.assertEqual(result.status_code, 503)
        self.assertIn(b"Confluence", result.body)

    def test_confluence_health_returns_version_when_system_info_is_accessible(self):
        with patch.object(
            api.confluence,
            "get",
            side_effect=[
                _Response({}),
                _Response({"version": "9.2.28"}),
            ],
        ) as get:
            result = api.check_confluence()

        self.assertTrue(result.ok)
        self.assertEqual(result.confluence_version, "9.2.28")
        self.assertEqual(get.call_count, 2)
        self.assertEqual(
            get.call_args_list[1].args[0],
            f"{api.CONFLUENCE_BASE_URL}/rest/api/settings/systemInfo",
        )

    def test_confluence_health_remains_healthy_when_version_is_unavailable(self):
        with patch.object(
            api.confluence,
            "get",
            side_effect=[_Response({}), RuntimeError("forbidden")],
        ):
            result = api.check_confluence()

        self.assertTrue(result.ok)
        self.assertIsNone(result.confluence_version)
        self.assertIn("version could not be retrieved", result.detail)

    def test_local_directory_check_counts_files_and_reports_missing_directory(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "archive"
            archive.mkdir()
            (archive / "one.json").write_text("{}", encoding="utf-8")
            (archive / "two.bin").write_bytes(b"attachment")

            result = api.check_local_directory(str(archive))
            missing = api.check_local_directory(
                str(Path(directory) / "missing"),
            )

        self.assertTrue(result.ok)
        self.assertEqual(result.object_count, 2)
        self.assertFalse(missing.ok)

    def test_local_directory_accepts_absolute_windows_style_path_without_restriction(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            # Windows-style and absolute paths are no longer rejected; an
            # existing directory resolves successfully.
            result = api._resolve_local_directory(str(Path(directory)))
            self.assertTrue(result.is_dir())
            self.assertEqual(result, Path(directory).resolve())

    def test_local_archive_routes_list_and_read_only_archive_files(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "archive"
            metadata = archive / "pages" / "10" / "metadata.json"
            metadata.parent.mkdir(parents=True)
            metadata.write_text('{"title": "Project"}', encoding="utf-8")
            version = metadata.parent / "versions" / "1.json"
            version.parent.mkdir()
            version.write_text('{"body": {}}', encoding="utf-8")

            archive_path = str(archive)
            first_page = api.list_local_archive_objects(
                local_directory_path=archive_path,
                max_keys=1,
            )
            second_page = api.list_local_archive_objects(
                local_directory_path=archive_path,
                continuation_token=first_page.next_continuation_token,
                max_keys=1,
            )
            result = api.get_local_archive_object(
                archive_path, "pages/10/metadata.json"
            )

        self.assertEqual(first_page.keys, ["pages/10/metadata.json"])
        self.assertTrue(first_page.is_truncated)
        self.assertEqual(second_page.keys, ["pages/10/versions/1.json"])
        self.assertFalse(second_page.is_truncated)
        self.assertEqual(result.body, b'{"title": "Project"}')

    def test_local_archive_object_rejects_paths_outside_the_archive(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(api.HTTPException) as raised:
                api.get_local_archive_object(
                    directory, "pages/../secret.json"
                )
        self.assertEqual(raised.exception.status_code, 404)

    def test_export_route_passes_request_parameters_to_archive_service(self):
        start = datetime.fromisoformat("2025-01-01T00:00:00+00:00")
        end = datetime.fromisoformat("2025-02-01T00:00:00+00:00")
        expected = api.ArchiveResponse(
            page_id="30",
            recursive=True,
            bucket="archive",
            pages_requested=1,
            pages_archived=1,
            pages_failed=0,
            results=[],
        )
        with patch.object(api, "_archive", return_value=expected) as archive:
            result = api.export_page_path(
                "30",
                bucket="archive",
                recursive=True,
                start_timestamp=start,
                end_timestamp=end,
            )

        archive.assert_called_once_with(
            "30",
            True,
            "archive",
            start_timestamp=start,
            end_timestamp=end,
        )
        self.assertEqual(result, expected)

    def test_every_route_has_a_swagger_summary_and_description(self):
        operations = [
            operation
            for path_item in api.app.openapi()["paths"].values()
            for method, operation in path_item.items()
            if method in {"get", "post"}
        ]

        self.assertGreaterEqual(len(operations), 18)
        for operation in operations:
            with self.subTest(path=operation.get("operationId")):
                self.assertTrue(operation.get("summary", "").strip())
                self.assertGreaterEqual(
                    len(operation.get("description", "").strip()),
                    80,
                )

        local_parameters = api.app.openapi()["paths"][
            "/export/page/{page_id}/local"
        ]["post"]["parameters"]
        local_directory_parameter = next(
            parameter
            for parameter in local_parameters
            if parameter["name"] == "local_directory_path"
        )
        self.assertTrue(local_directory_parameter["required"])
        openapi_paths = api.app.openapi()["paths"]
        self.assertNotIn("/health/local", openapi_paths)
        local_routes = (
            ("/get/local/{local_directory_path}", "get"),
            ("/get/local/{local_directory_path}/hierarchy", "get"),
            ("/get/local/{local_directory_path}/objects", "get"),
            ("/get/local/{local_directory_path}/objects/{key}", "get"),
            ("/get/local/{local_directory_path}/attachment", "get"),
        )
        for path, method in local_routes:
            with self.subTest(path=path):
                params = openapi_paths[path][method]["parameters"]
                parameter = next(
                    item
                    for item in params
                    if item["name"] == "local_directory_path"
                )
                self.assertTrue(parameter["required"])

    def test_requested_resource_routes_are_registered_with_two_tags(self):
        routes = {
            (route.path, method): route
            for route in api.app.routes
            for method in getattr(route, "methods", set())
        }
        expected = {
            ("/get/page/{page_id}", "GET"),
            ("/get/page/{page_id}/tree", "GET"),
            ("/get/page/{page_id}/versions", "GET"),
            ("/get/page/{page_id}/parent", "GET"),
            ("/get/page/{page_id}/children", "GET"),
            ("/get/page/{page_id}/comments", "GET"),
            ("/get/page/{page_id}/attachments", "GET"),
            ("/get/space/all", "GET"),
            ("/get/space/{space_name:path}", "GET"),
            ("/get/bucket/{bucket_name}", "GET"),
            ("/get/bucket/{bucket_name}/hierarchy", "GET"),
            ("/get/local/{local_directory_path:path}", "GET"),
            ("/get/local/{local_directory_path:path}/hierarchy", "GET"),
            ("/get/local/{local_directory_path:path}/objects", "GET"),
            ("/get/local/{local_directory_path:path}/objects/{key:path}", "GET"),
            ("/get/local/{local_directory_path:path}/attachment", "GET"),
            ("/delete/bucket/{bucket_name}/page/{page_id}", "POST"),
            ("/delete/bucket/{bucket_name}/page/{page_id}/version/{version_index}", "POST"),
            ("/delete/bucket/{bucket_name}/page/{page_id}/comment/{comment_index}", "POST"),
            ("/delete/local/{local_directory_path:path}/page/{page_id}", "POST"),
            (
                "/delete/local/{local_directory_path:path}/page/{page_id}"
                "/version/{version_index}",
                "POST",
            ),
            (
                "/delete/local/{local_directory_path:path}/page/{page_id}"
                "/comment/{comment_index}",
                "POST",
            ),
            ("/export/page/{page_id}/s3", "POST"),
            ("/export/page/{page_id}/local", "POST"),
            ("/export/space/all/s3", "POST"),
            ("/export/space/all/local", "POST"),
            ("/export/space/{space_name:path}/s3", "POST"),
            ("/export/space/{space_name:path}/local", "POST"),
        }
        self.assertTrue(expected.issubset(routes))
        self.assertNotIn(("/check/page", "POST"), routes)
        self.assertNotIn(("/check/bucket", "POST"), routes)
        self.assertNotIn(("/archive/page/{page_id}", "POST"), routes)
        self.assertNotIn(("/export/page", "POST"), routes)
        self.assertNotIn(("/export/page/{page_id}", "POST"), routes)
        for path_and_method in expected:
            route = routes[path_and_method]
            self.assertEqual(len(route.tags), 2, route.path)

    def test_local_export_writes_state_to_required_output_directory(self):
        import json
        import tempfile
        from pathlib import Path

        state = {
            "pages": {},
            "attachments": {},
            "comments": {},
            "stats": {},
        }
        with tempfile.TemporaryDirectory() as directory:
            output_directory = Path(directory) / "new-archive"
            output_directory.mkdir()
            with (
                patch.object(api, "load_state", return_value=state),
                patch.object(api, "export_page"),
                patch.object(api, "export_page_attachments", return_value={"failed": []}),
                patch.object(api, "export_page_comments", return_value={"failed": []}),
            ):
                result = api.export_page_local_path(
                    "10",
                    local_directory_path=str(output_directory),
                )

            state_path = output_directory / "export_state.json"
            self.assertTrue(state_path.is_file())
            saved_state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved_state["hierarchy"], [{"root": "10", "children": []}])
            self.assertEqual(
                result.local_directory_path,
                str(output_directory),
            )
            self.assertEqual(result.pages_archived, 1)

    def test_bucket_check_counts_all_paginated_objects(self):
        paginator = Mock()
        paginator.paginate.return_value = [
            {"Contents": [{"Key": "one"}, {"Key": "two"}]},
            {"Contents": [{"Key": "three"}]},
        ]
        with (
            patch.object(api.s3, "head_bucket") as head_bucket,
            patch.object(api.s3, "get_paginator", return_value=paginator),
        ):
            result = api._check_bucket("archive")

        head_bucket.assert_called_once_with(Bucket="archive")
        self.assertTrue(result.ok)
        self.assertEqual(result.object_count, 3)

    def test_bucket_check_reports_unavailable_or_missing_bucket(self):
        with patch.object(api.s3, "head_bucket", side_effect=RuntimeError("not found")):
            result = api._check_bucket("missing")

        self.assertFalse(result.ok)
        self.assertIn("could not be accessed or does not exist", result.detail)

    def test_bucket_hierarchy_returns_saved_export_state(self):
        hierarchy = [{"root": "10", "children": [{"root": "20", "children": []}]}]
        with patch.object(
            api,
            "load_state",
            return_value={"hierarchy": hierarchy},
        ) as load_state:
            result = api.get_bucket_hierarchy("archive")

        load_state.assert_called_once_with("", bucket="archive")
        self.assertEqual(result.hierarchy, hierarchy)

    def test_bucket_hierarchy_reports_invalid_export_state(self):
        with patch.object(api, "load_state", return_value={"hierarchy": None}):
            with self.assertRaises(api.HTTPException) as raised:
                api.get_bucket_hierarchy("archive")

        self.assertEqual(raised.exception.status_code, 502)

    def test_bucket_hierarchy_reports_non_object_export_state(self):
        with patch.object(api, "load_state", return_value=[]):
            with self.assertRaises(api.HTTPException) as raised:
                api.get_bucket_hierarchy("archive")

        self.assertEqual(raised.exception.status_code, 502)

    def test_bucket_hierarchy_reports_export_state_read_failure(self):
        with patch.object(api, "load_state", side_effect=RuntimeError("unavailable")):
            with self.assertRaises(api.HTTPException) as raised:
                api.get_bucket_hierarchy("archive")

        self.assertEqual(raised.exception.status_code, 502)

    def test_page_check_returns_metadata_counts_and_parent(self):
        with (
            patch.object(
                api,
                "get_page",
                return_value={
                    "title": "Project",
                    "version": {"number": 3},
                    "ancestors": [{"id": "10"}, {"id": "20"}],
                },
            ),
            patch.object(api, "get_page_comments", return_value=[{}, {}]) as comments,
            patch.object(api, "get_attachments", return_value=[{}]),
            patch.object(api, "get_child_pages", return_value=[{}, {}]),
            patch.object(api, "get_descendant_pages") as descendants,
        ):
            result = api._check_page("30")

        comments.assert_called_once_with(
            "30",
            include_excluded=True,
            include_content=False,
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.page_title, "Project")
        self.assertEqual(result.version_count, 3)
        self.assertEqual(result.comment_count, 2)
        self.assertEqual(result.attachment_count, 1)
        self.assertEqual(result.child_page_count, 2)
        self.assertEqual(result.parent_page_id, "20")
        descendants.assert_not_called()
        self.assertFalse(hasattr(result, "tree"))

    def test_page_tree_endpoint_fetches_and_returns_descendants(self):
        with (
            patch.object(
                api,
                "get_page",
                return_value={"title": "Root"},
            ) as get_page,
            patch.object(
                api,
                "get_descendant_pages",
                return_value=[
                    {"id": "20", "title": "Child", "parent_id": "10"},
                    {"id": "30", "title": "Grandchild", "parent_id": "20"},
                ],
            ) as get_descendants,
        ):
            result = api.check_page_tree("10")

        get_page.assert_called_once_with("10")
        get_descendants.assert_called_once_with("10")
        self.assertEqual(result.page_id, "10")
        self.assertEqual(result.children[0].page_id, "20")
        self.assertEqual(result.children[0].children[0].page_id, "30")

    def test_page_check_has_explicit_message_when_page_is_unavailable(self):
        with patch.object(api, "get_page", side_effect=RuntimeError("404")):
            result = api._check_page("missing")

        self.assertFalse(result.ok)
        self.assertIn("could not be accessed or does not exist", result.detail)

    def test_recursive_page_tree_uses_parent_relationships(self):
        tree = api._build_page_tree(
            "10",
            "Root",
            [
                {"id": "20", "title": "Child", "parent_id": "10"},
                {"id": "30", "title": "Grandchild", "parent_id": "20"},
            ],
        )
        self.assertEqual(tree.children[0].page_id, "20")
        self.assertEqual(tree.children[0].children[0].page_id, "30")

    def test_delete_page_requires_allow_before_accessing_s3(self):
        with patch.object(api.s3, "head_bucket") as head_bucket:
            with self.assertRaises(api.HTTPException) as raised:
                api.delete_page("archive", "30", allow=False)

        self.assertEqual(raised.exception.status_code, 403)
        head_bucket.assert_not_called()

    def test_delete_page_version_requires_allow_before_accessing_s3(self):
        with patch.object(api.s3, "head_object") as head_object:
            with self.assertRaises(api.HTTPException) as raised:
                api.delete_page_version("archive", "30", 2, allow=False)

        self.assertEqual(raised.exception.status_code, 403)
        head_object.assert_not_called()

    def test_delete_page_version_checks_and_removes_only_selected_version(self):
        with (
            patch.object(api.s3, "head_object") as head_object,
            patch.object(api.s3, "delete_object") as delete_object,
            patch.object(
                api,
                "load_state",
                return_value={
                    "pages": {"30": {"exported_versions": [1, 2, 3]}},
                    "attachments": {},
                    "comments": {},
                    "stats": {},
                },
            ),
            patch.object(api, "save_state") as save_state,
        ):
            result = api.delete_page_version("archive", "30", 2, allow=True)

        head_object.assert_called_once_with(
            Bucket="archive",
            Key="pages/30/versions/2.json",
        )
        delete_object.assert_called_once_with(
            Bucket="archive",
            Key="pages/30/versions/2.json",
        )
        self.assertEqual(
            save_state.call_args.args[0]["pages"]["30"]["exported_versions"],
            [1, 3],
        )
        self.assertTrue(result.ok)

    def test_delete_comment_removes_only_the_selected_comment_prefix(self):
        paginator = Mock()
        paginator.paginate.return_value = [
            {
                "Contents": [
                    {"Key": "pages/30/comments/44/metadata.json"},
                    {"Key": "pages/30/comments/44/versions/1.json"},
                ]
            }
        ]
        state = {
            "pages": {},
            "attachments": {},
            "comments": {"44": {"page_id": "30"}, "45": {"page_id": "30"}},
            "stats": {},
        }
        with (
            patch.object(api.s3, "get_paginator", return_value=paginator),
            patch.object(api.s3, "delete_objects") as delete_objects,
            patch.object(api, "load_state", return_value=state),
            patch.object(api, "save_state") as save_state,
        ):
            result = api.delete_page_comment("archive", "30", "44", allow=True)

        paginator.paginate.assert_called_once_with(
            Bucket="archive",
            Prefix="pages/30/comments/44/",
        )
        self.assertEqual(
            delete_objects.call_args.kwargs["Delete"]["Objects"],
            [
                {"Key": "pages/30/comments/44/metadata.json"},
                {"Key": "pages/30/comments/44/versions/1.json"},
            ],
        )
        self.assertEqual(set(save_state.call_args.args[0]["comments"]), {"45"})
        self.assertTrue(result.ok)

    def test_delete_local_page_requires_allow(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(api.HTTPException) as raised:
                api.delete_local_page(directory, "30", allow=False)

        self.assertEqual(raised.exception.status_code, 403)

    def test_delete_local_page_removes_page_files_and_state_records(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "archive"
            page_dir = archive / "pages" / "30"
            page_dir.mkdir(parents=True)
            (page_dir / "metadata.json").write_text("{}", encoding="utf-8")
            versions_dir = page_dir / "versions"
            versions_dir.mkdir()
            (versions_dir / "1.json").write_text("{}", encoding="utf-8")

            state = {
                "pages": {"30": {"status": "completed", "exported_versions": [1]}},
                "attachments": {"att-1": {"page_id": "30"}},
                "comments": {"44": {"page_id": "30"}, "45": {"page_id": "30"}},
                "stats": {},
            }
            with (
                patch.object(api, "load_state", return_value=state),
                patch.object(api, "save_state") as save_state,
            ):
                result = api.delete_local_page(str(archive), "30", allow=True)

            self.assertTrue(result.ok)
            self.assertFalse((page_dir / "metadata.json").exists())
            self.assertFalse((page_dir / "versions" / "1.json").exists())
            self.assertEqual(save_state.call_args.args[0]["pages"], {})
            self.assertEqual(save_state.call_args.args[0]["attachments"], {})
            self.assertEqual(save_state.call_args.args[0]["comments"], {})

    def test_delete_local_page_reports_missing_page(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "archive"
            archive.mkdir()
            result = api.delete_local_page(str(archive), "30", allow=True)

        self.assertFalse(result.ok)
        self.assertIn("not found", result.detail)

    def test_delete_local_page_version_requires_allow(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(api.HTTPException) as raised:
                api.delete_local_page_version(directory, "30", 2, allow=False)

        self.assertEqual(raised.exception.status_code, 403)

    def test_delete_local_page_version_removes_selected_version(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "archive"
            version_path = archive / "pages" / "30" / "versions" / "2.json"
            version_path.parent.mkdir(parents=True)
            version_path.write_text("{}", encoding="utf-8")

            state = {
                "pages": {"30": {"exported_versions": [1, 2, 3]}},
                "attachments": {},
                "comments": {},
                "stats": {},
            }
            with (
                patch.object(api, "load_state", return_value=state),
                patch.object(api, "save_state") as save_state,
            ):
                result = api.delete_local_page_version(str(archive), "30", 2, allow=True)

            self.assertTrue(result.ok)
            self.assertFalse(version_path.exists())
            self.assertEqual(
                save_state.call_args.args[0]["pages"]["30"]["exported_versions"],
                [1, 3],
            )

    def test_delete_local_comment_removes_selected_comment_files_and_state(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "archive"
            comment_dir = archive / "pages" / "30" / "comments" / "44"
            comment_dir.mkdir(parents=True)
            (comment_dir / "metadata.json").write_text("{}", encoding="utf-8")
            versions_dir = comment_dir / "versions"
            versions_dir.mkdir()
            (versions_dir / "1.json").write_text("{}", encoding="utf-8")

            state = {
                "pages": {},
                "attachments": {},
                "comments": {"44": {"page_id": "30"}, "45": {"page_id": "30"}},
                "stats": {},
            }
            with (
                patch.object(api, "load_state", return_value=state),
                patch.object(api, "save_state") as save_state,
            ):
                result = api.delete_local_page_comment(str(archive), "30", "44", allow=True)

            self.assertTrue(result.ok)
            self.assertFalse(comment_dir.exists())
            self.assertEqual(set(save_state.call_args.args[0]["comments"]), {"45"})

    def test_page_versions_filter_by_inclusive_timestamp_range(self):
        with patch.object(
            api,
            "get_page_versions",
            return_value=[
                {"number": 1, "when": "2025-01-01T00:00:00Z"},
                {"number": 2, "when": "2025-01-02T00:00:00Z"},
                {"number": 3, "when": "2025-01-03T00:00:00Z"},
            ],
        ):
            result = api.check_page_versions(
                "30",
                start_timestamp=datetime.fromisoformat("2025-01-02T00:00:00+00:00"),
                end_timestamp=datetime.fromisoformat("2025-01-02T00:00:00+00:00"),
            )
        self.assertEqual([item["number"] for item in result.versions], [2])

    def test_recursive_export_continues_and_reports_page_failures(self):
        state = {"pages": {}, "attachments": {}, "comments": {}, "stats": {}}
        with (
            patch.object(
                api,
                "get_all_pages_with_parents",
                return_value=[
                    {"id": "10", "parent_id": None},
                    {"id": "20", "parent_id": "10"},
                ],
            ) as get_all,
            patch.object(api, "load_state", return_value=state),
            patch.object(api, "export_page", side_effect=[None, RuntimeError("failed")]),
            patch.object(api, "export_page_attachments", return_value={"failed": []}),
            patch.object(api, "export_page_comments", return_value={"failed": []}),
            patch.object(api, "recompute_stats"),
            patch.object(api, "save_state"),
        ):
            result = api._archive("10", True, "archive")

        get_all.assert_called_once_with("10")
        self.assertEqual(result.pages_archived, 1)
        self.assertEqual(result.pages_failed, 1)
        self.assertEqual([entry.page_id for entry in result.results], ["10", "20"])
        self.assertEqual(state["root_page_id"], "10")

    def test_archive_reports_per_page_counts_totals_and_benchmark(self):
        state = {
            "root_page_id": "10",
            "pages": {
                "10": {"status": "completed", "exported_versions": [1, 2]},
            },
            "hierarchy": [{"root": "10", "children": []}],
            "attachments": {},
            "comments": {},
            "stats": {},
        }
        with (
            patch.object(api, "load_state", return_value=state),
            patch.object(
                api,
                "export_page",
                return_value={
                    "page_id": "10",
                    "skipped": False,
                    "versions_exported": 2,
                },
            ),
            patch.object(
                api,
                "export_page_attachments",
                return_value={"successful": ["a1", "a2"], "failed": []},
            ),
            patch.object(
                api,
                "export_page_comments",
                return_value={"successful": ["c1"], "failed": []},
            ),
            patch.object(api, "recompute_stats"),
            patch.object(api, "save_state"),
        ):
            result = api._archive("10", False, "archive")

        self.assertEqual(result.pages_archived, 1)
        self.assertEqual(result.pages_failed, 0)
        self.assertEqual(result.results[0].versions_exported, 2)
        self.assertEqual(result.results[0].attachments_exported, 2)
        self.assertEqual(result.results[0].comments_exported, 1)
        self.assertEqual(result.total_versions_exported, 2)
        self.assertEqual(result.total_attachments_exported, 2)
        self.assertEqual(result.total_comments_exported, 1)
        self.assertIsNotNone(result.started_at)
        self.assertIsNotNone(result.finished_at)
        self.assertGreaterEqual(result.duration_seconds, 0)

    def test_recursive_export_updates_hierarchy_for_existing_request_page(self):
        state = {
            "root_page_id": "10",
            "pages": {
                "10": {"status": "completed", "exported_versions": [1]},
            },
            "hierarchy": [{"root": "10", "children": []}],
            "attachments": {},
            "comments": {},
            "stats": {},
        }
        with (
            patch.object(
                api,
                "get_all_pages_with_parents",
                return_value=[
                    {"id": "10", "parent_id": None},
                    {"id": "20", "parent_id": "10"},
                    {"id": "30", "parent_id": "20"},
                ],
            ),
            patch.object(api, "load_state", return_value=state),
            patch.object(api, "export_page"),
            patch.object(api, "export_page_attachments", return_value={"failed": []}),
            patch.object(api, "export_page_comments", return_value={"failed": []}),
            patch.object(api, "recompute_stats"),
            patch.object(api, "save_state"),
        ):
            result = api._archive("10", True, "archive")

        self.assertEqual(result.pages_archived, 3)
        self.assertEqual(
            state["hierarchy"],
            [
                {
                    "root": "10",
                    "children": [
                        {
                            "root": "20",
                            "children": [{"root": "30", "children": []}],
                        }
                    ],
                }
            ],
        )

    def test_export_root_is_set_for_first_page_in_an_empty_bucket(self):
        state = {"pages": {}, "attachments": {}, "comments": {}, "stats": {}}
        with (
            patch.object(api, "load_state", return_value=state),
            patch.object(api, "export_page"),
            patch.object(api, "export_page_attachments", return_value={"failed": []}),
            patch.object(api, "export_page_comments", return_value={"failed": []}),
            patch.object(api, "recompute_stats"),
            patch.object(api, "save_state") as save_state,
        ):
            api._archive("100", False, "archive")

        self.assertEqual(state["root_page_id"], "100")
        self.assertEqual(save_state.call_args.args[0]["root_page_id"], "100")

    def test_export_keeps_existing_root_for_any_descendant(self):
        state = {
            "root_page_id": "100",
            "pages": {"100": {"status": "completed", "exported_versions": [1]}},
            "hierarchy": [
                {"root": "100", "children": [{"root": "110", "children": []}]}
            ],
            "attachments": {},
            "comments": {},
            "stats": {},
        }
        with (
            patch.object(
                api,
                "get_page",
                return_value={
                    "ancestors": [{"id": "100"}, {"id": "110"}]
                },
            ),
            patch.object(api, "get_child_pages", return_value=[]),
            patch.object(api, "load_state", return_value=state),
            patch.object(api, "export_page"),
            patch.object(api, "export_page_attachments", return_value={"failed": []}),
            patch.object(api, "export_page_comments", return_value={"failed": []}),
            patch.object(api, "recompute_stats"),
            patch.object(api, "save_state"),
        ):
            api._archive("120", False, "archive")

        self.assertEqual(state["root_page_id"], "100")
        self.assertEqual(
            state["hierarchy"],
            [
                {
                    "root": "100",
                    "children": [
                        {"root": "110", "children": [{"root": "120", "children": []}]}
                    ],
                }
            ],
        )

    def test_export_moves_root_up_when_requested_page_is_not_descendant(self):
        state = {
            "root_page_id": "100",
            "pages": {"100": {"status": "completed", "exported_versions": [1]}},
            "hierarchy": [{"root": "100", "children": []}],
            "attachments": {},
            "comments": {},
            "stats": {},
        }
        with (
            patch.object(api, "get_page", return_value={"ancestors": []}),
            patch.object(api, "get_child_pages", return_value=[]),
            patch.object(api, "load_state", return_value=state),
            patch.object(api, "export_page"),
            patch.object(api, "export_page_attachments", return_value={"failed": []}),
            patch.object(api, "export_page_comments", return_value={"failed": []}),
            patch.object(api, "recompute_stats"),
            patch.object(api, "save_state"),
        ):
            api._archive("50", False, "archive")

        self.assertEqual(state["root_page_id"], "50")

    def test_hierarchy_forest_merges_new_recursive_subtree_and_removes_duplicate_tree(self):
        forest = [
            {"root": "1", "children": []},
            {"root": "2", "children": []},
        ]
        result = api._merge_hierarchy(
            forest,
            "4",
            [
                {"id": "4", "parent_id": None},
                {"id": "3", "parent_id": "4"},
                {"id": "2", "parent_id": "3"},
            ],
            {"1", "2", "3", "4"},
        )

        self.assertEqual(
            result,
            [
                {"root": "1", "children": []},
                {
                    "root": "4",
                    "children": [
                        {
                            "root": "3",
                            "children": [{"root": "2", "children": []}],
                        }
                    ],
                },
            ],
        )

    def test_hierarchy_connects_forests_when_new_page_links_both(self):
        forest = [
            {
                "root": "1",
                "children": [{"root": "2", "children": []}],
            },
            {"root": "4", "children": []},
        ]
        result = api._merge_hierarchy(
            forest,
            "3",
            [
                {"id": "3", "parent_id": "2"},
                {"id": "4", "parent_id": "3"},
            ],
            {"1", "2", "3", "4"},
        )

        self.assertEqual(
            result,
            [
                {
                    "root": "1",
                    "children": [
                        {
                            "root": "2",
                            "children": [
                                {"root": "3", "children": [{"root": "4", "children": []}]}
                            ],
                        }
                    ],
                }
            ],
        )

    def test_exported_parent_joins_multiple_existing_sibling_trees(self):
        state = {
            "root_page_id": "10",
            "hierarchy": [
                {"root": "11", "children": []},
                {"root": "12", "children": []},
                {"root": "13", "children": []},
            ],
            "pages": {
                page_id: {"status": "completed", "exported_versions": [1]}
                for page_id in ("11", "12", "13")
            },
            "attachments": {},
            "comments": {},
            "stats": {},
        }
        with (
            patch.object(api, "load_state", return_value=state),
            patch.object(api, "get_page", return_value={"ancestors": []}),
            patch.object(
                api,
                "get_child_pages",
                return_value=[{"id": "11"}, {"id": "12"}, {"id": "13"}],
            ),
            patch.object(api, "export_page"),
            patch.object(api, "export_page_attachments", return_value={"failed": []}),
            patch.object(api, "export_page_comments", return_value={"failed": []}),
            patch.object(api, "recompute_stats"),
            patch.object(api, "save_state"),
        ):
            api._archive("10", False, "archive")

        self.assertEqual(
            state["hierarchy"],
            [
                {
                    "root": "10",
                    "children": [
                        {"root": "11", "children": []},
                        {"root": "12", "children": []},
                        {"root": "13", "children": []},
                    ],
                }
            ],
        )
        self.assertEqual(state["root_page_id"], "10")

    def test_existing_request_page_does_not_change_the_hierarchy(self):
        forest = [{"root": "1", "children": [{"root": "2", "children": []}]}]
        result = api._merge_hierarchy(
            forest,
            "2",
            [{"id": "2", "parent_id": "3"}, {"id": "3", "parent_id": None}],
            {"1", "2", "3"},
        )

        self.assertIs(result, forest)
        self.assertEqual(
            forest,
            [{"root": "1", "children": [{"root": "2", "children": []}]}],
        )

    def test_legacy_state_builds_hierarchy_from_archived_page_parents(self):
        state = {
            "pages": {
                "1": {"status": "completed", "exported_versions": [1]},
                "2": {
                    "status": "completed",
                    "exported_versions": [1],
                    "parent_page_id": "1",
                },
            }
        }
        with patch.object(
            api,
            "get_page",
            return_value={"ancestors": []},
        ) as get_page:
            result = api._initialize_page_hierarchy(state)

        get_page.assert_called_once_with("1", {"expand": "ancestors"})
        self.assertEqual(
            result,
            [
                {
                    "root": "1",
                    "children": [{"root": "2", "children": []}],
                }
            ],
        )
        self.assertEqual(state["pages"]["1"]["parent_page_id"], None)

    def test_export_filters_page_attachment_and_comment_versions(self):
        state = {"pages": {}, "attachments": {}, "comments": {}, "stats": {}}

        def versions(resource_id):
            if resource_id == "10":
                return [
                    {"number": 1, "when": "2025-01-01T00:00:00Z"},
                    {"number": 2, "when": "2025-01-02T00:00:00Z"},
                ]
            if resource_id == "att-1":
                return [{"number": 3, "when": "2025-01-02T12:00:00Z"}]
            return [{"number": 4, "when": "2025-01-03T00:00:00Z"}]

        start = datetime.fromisoformat("2025-01-02T00:00:00+00:00")
        end = datetime.fromisoformat("2025-01-02T23:59:59+00:00")
        with (
            patch.object(
                api,
                "get_all_pages_with_parents",
                return_value=[{"id": "10", "parent_id": None}],
            ),
            patch.object(api, "load_state", return_value=state),
            patch.object(api, "get_page_versions", side_effect=versions),
            patch.object(api, "get_attachments", return_value=[{"id": "att-1"}]),
            patch.object(api, "get_page_comments", return_value=[{"id": "comment-1"}]),
            patch.object(api, "export_page") as export_page,
            patch.object(
                api, "export_page_attachments", return_value={"failed": []}
            ) as export_attachments,
            patch.object(
                api, "export_page_comments", return_value={"failed": []}
            ) as export_comments,
            patch.object(api, "recompute_stats"),
            patch.object(api, "save_state"),
        ):
            result = api._archive(
                "10",
                False,
                "archive",
                start_timestamp=start,
                end_timestamp=end,
            )

        export_page.assert_called_once_with(
            "10",
            state,
            bucket="archive",
            version_numbers={2},
            include_metadata=False,
        )
        export_attachments.assert_called_once_with(
            "10",
            state,
            bucket="archive",
            version_numbers_by_attachment={"att-1": [3]},
            include_metadata=False,
            attachments=[{"id": "att-1"}],
        )
        export_comments.assert_called_once_with(
            "10",
            state,
            bucket="archive",
            comments=[],
            version_numbers_by_comment={},
            include_metadata=False,
        )
        self.assertEqual(result.pages_archived, 1)

    def test_cql_descendant_lookup_is_paginated_and_builds_parent_links(self):
        responses = [
            _Response(
                {
                    "results": [
                        {
                            "id": "20",
                            "title": "Child",
                            "ancestors": [{"id": "10"}],
                        }
                    ],
                    "_links": {"next": "/rest/api/content/search?start=1"},
                }
            ),
            _Response(
                {
                    "results": [
                        {
                            "id": "30",
                            "title": "Grandchild",
                            "ancestors": [{"id": "10"}, {"id": "20"}],
                        }
                    ],
                    "_links": {},
                }
            ),
        ]
        with patch.object(
            confluence_client.confluence,
            "get",
            side_effect=responses,
        ) as get:
            descendants = confluence_client.get_descendant_pages("10")

        self.assertEqual(
            descendants,
            [
                {"id": "20", "title": "Child", "parent_id": "10"},
                {"id": "30", "title": "Grandchild", "parent_id": "20"},
            ],
        )
        self.assertEqual(get.call_count, 2)
        self.assertEqual(
            get.call_args_list[0].kwargs["params"]["cql"],
            "ancestor = 10 AND type = page",
        )

    def test_page_versions_use_content_endpoint_and_historical_query_params(self):
        responses = [
            _Response({"version": {"number": 3, "message": "latest"}}),
            _Response({"version": {"number": 1, "message": "first"}}),
            _Response({"version": {"number": 2, "message": "second"}}),
        ]
        with patch.object(
            confluence_client.confluence,
            "get",
            side_effect=responses,
        ) as get:
            versions = confluence_client.get_page_versions("945558358")

        self.assertEqual(
            versions,
            [
                {"number": 1, "message": "first"},
                {"number": 2, "message": "second"},
                {"number": 3, "message": "latest"},
            ],
        )
        self.assertEqual(get.call_count, 3)
        self.assertTrue(
            all(
                call.args[0].endswith("/rest/api/content/945558358")
                for call in get.call_args_list
            )
        )
        self.assertEqual(
            get.call_args_list[1].kwargs["params"],
            {
                "status": "historical",
                "version": 1,
                "expand": "version",
            },
        )

    def test_page_versions_skip_missing_historical_versions(self):
        responses = [
            _Response({"version": {"number": 5, "message": "latest"}}),
            HTTPError("404 Client Error", response=Mock(status_code=404)),
            HTTPError("404 Client Error", response=Mock(status_code=404)),
            HTTPError("404 Client Error", response=Mock(status_code=404)),
            HTTPError("404 Client Error", response=Mock(status_code=404)),
            _Response({"version": {"number": 5, "message": "latest"}}),
        ]
        with patch.object(
            confluence_client.confluence,
            "get",
            side_effect=responses,
        ) as get:
            versions = confluence_client.get_page_versions("82119263")

        self.assertEqual(
            versions,
            [{"number": 5, "message": "latest"}],
        )
        self.assertEqual(get.call_count, 5)

    def test_local_check_returns_full_path(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "archive"
            archive.mkdir()
            (archive / "one.json").write_text("{}", encoding="utf-8")

            result = api.check_local_directory(str(archive))

        self.assertTrue(result.ok)
        self.assertEqual(result.object_count, 1)
        self.assertEqual(result.full_path, str(archive.resolve()))

    def test_local_check_returns_ok_without_full_path_when_missing(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            result = api.check_local_directory(
                str(Path(directory) / "missing")
            )

        self.assertFalse(result.ok)
        self.assertIsNone(result.full_path)
        self.assertIn("does not exist", result.detail)

    def test_local_directory_not_writable_returns_not_ok(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "archive"
            archive.mkdir()
            # chmod does not revoke write access for the current user on
            # Windows, so simulate the failed writability check instead.
            with patch.object(api.os, "access", return_value=False):
                result = api.check_local_directory(str(archive))

        self.assertFalse(result.ok)
        self.assertIn("not writable", result.detail)

    def test_local_directory_resolves_relative_path(self):
        import tempfile
        import os
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            old_cwd = os.getcwd()
            try:
                os.chdir(directory)
                archive = Path(directory) / "archive"
                archive.mkdir()
                result = api._resolve_local_directory("archive")
                self.assertEqual(result, archive.resolve())
            finally:
                os.chdir(old_cwd)

    def test_remove_page_from_hierarchy_removes_leaf(self):
        forest = [{"root": "10", "children": [{"root": "20", "children": []}]}]
        result = api._remove_page_from_hierarchy(forest, "20")
        self.assertEqual(result, [{"root": "10", "children": []}])

    def test_remove_page_from_hierarchy_promotes_children_to_roots(self):
        forest = [{
            "root": "10",
            "children": [
                {"root": "20", "children": [{"root": "30", "children": []}]},
            ],
        }]
        result = api._remove_page_from_hierarchy(forest, "20")
        self.assertEqual(
            result,
            [
                {"root": "10", "children": []},
                {"root": "30", "children": []},
            ],
        )

    def test_remove_page_from_hierarchy_removes_root_promotes_child(self):
        forest = [{
            "root": "10",
            "children": [{"root": "20", "children": [{"root": "30", "children": []}]}],
        }]
        result = api._remove_page_from_hierarchy(forest, "10")
        self.assertEqual(
            result,
            [{"root": "20", "children": [{"root": "30", "children": []}]}],
        )

    def test_remove_page_from_hierarchy_not_present_leaves_forest_unchanged(self):
        forest = [{"root": "10", "children": []}]
        result = api._remove_page_from_hierarchy(forest, "99")
        self.assertEqual(result, [{"root": "10", "children": []}])

    def test_remove_page_from_hierarchy_empty_forest(self):
        self.assertEqual(api._remove_page_from_hierarchy([], "10"), [])

    def test_delete_page_updates_hierarchy(self):
        paginator = Mock()
        paginator.paginate.return_value = [
            {"Contents": [{"Key": "pages/30/metadata.json"}]}
        ]
        state = {
            "pages": {"30": {"status": "completed"}},
            "hierarchy": [
                {
                    "root": "10",
                    "children": [
                        {"root": "20", "children": [{"root": "30", "children": []}]},
                    ],
                }
            ],
            "attachments": {},
            "comments": {},
            "stats": {},
        }
        with (
            patch.object(api.s3, "head_bucket"),
            patch.object(api.s3, "get_paginator", return_value=paginator),
            patch.object(api.s3, "delete_objects"),
            patch.object(api, "load_state", return_value=state),
            patch.object(api, "save_state") as save_state,
        ):
            result = api.delete_page("archive", "30", allow=True)

        self.assertTrue(result.ok)
        saved_state = save_state.call_args.args[0]
        self.assertEqual(
            saved_state["hierarchy"],
            [{"root": "10", "children": [{"root": "20", "children": []}]}],
        )

    def test_delete_local_page_updates_hierarchy(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "archive"
            page_dir = archive / "pages" / "30"
            page_dir.mkdir(parents=True)
            (page_dir / "metadata.json").write_text("{}", encoding="utf-8")

            state = {
                "pages": {"30": {"status": "completed"}},
                "hierarchy": [
                    {
                        "root": "10",
                        "children": [
                            {"root": "20", "children": [{"root": "30", "children": []}]},
                        ],
                    }
                ],
                "attachments": {},
                "comments": {},
                "stats": {},
            }
            with (
                patch.object(api, "load_state", return_value=state),
                patch.object(api, "save_state") as save_state,
            ):
                result = api.delete_local_page(str(archive), "30", allow=True)

        self.assertTrue(result.ok)
        saved_state = save_state.call_args.args[0]
        self.assertEqual(
            saved_state["hierarchy"],
            [{"root": "10", "children": [{"root": "20", "children": []}]}],
        )

    def test_get_local_hierarchy_returns_state(self):
        import tempfile
        from pathlib import Path

        hierarchy = [{"root": "10", "children": [{"root": "20", "children": []}]}]
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "archive"
            archive.mkdir()

            with patch.object(
                api, "load_state", return_value={"hierarchy": hierarchy}
            ) as load_state:
                result = api.get_local_hierarchy(str(archive))

        load_state.assert_called_once_with("", local_directory=str(archive.resolve()))
        self.assertEqual(result.hierarchy, hierarchy)

    # -------------------------------------------------------------------------
    # Bucket check tests
    # -------------------------------------------------------------------------
    def test_bucket_check_returns_ok_and_object_count(self):
        paginator = Mock()
        paginator.paginate.return_value = [
            {"Contents": [{"Key": "one"}, {"Key": "two"}]},
            {"Contents": [{"Key": "three"}]},
        ]
        with (
            patch.object(api.s3, "head_bucket") as head_bucket,
            patch.object(api.s3, "get_paginator", return_value=paginator),
        ):
            result = api.check_bucket_path("archive")

        head_bucket.assert_called_once_with(Bucket="archive")
        self.assertTrue(result.ok)
        self.assertEqual(result.object_count, 3)

    def test_bucket_check_reports_missing_bucket(self):
        with patch.object(api.s3, "head_bucket", side_effect=RuntimeError("not found")):
            result = api.check_bucket_path("missing")

        self.assertFalse(result.ok)
        self.assertIn("could not be accessed or does not exist", result.detail)

    def test_bucket_objects_list_paginated(self):
        with patch.object(
            api.s3,
            "list_objects_v2",
            return_value={
                "Contents": [{"Key": "pages/10/metadata.json"}],
                "IsTruncated": False,
            },
        ):
            result = api.list_archive_objects("archive")

        self.assertEqual(result.keys, ["pages/10/metadata.json"])
        self.assertFalse(result.is_truncated)
        self.assertIsNone(result.next_continuation_token)

    def test_bucket_object_read_returns_json(self):
        with patch.object(
            api.s3,
            "get_object",
            return_value={
                "Body": Mock(
                    read=Mock(return_value=b'{"title": "Project"}'),
                    close=Mock(),
                )
            },
        ):
            result = api.get_archive_object("archive", "pages/10/metadata.json")

        self.assertEqual(result.body, b'{"title": "Project"}')

    def test_bucket_attachment_url_generates_presigned_url(self):
        with patch.object(
            api.s3,
            "generate_presigned_url",
            return_value="https://example.com/presigned",
        ):
            result = api.get_archive_attachment_url(
                "archive",
                key="pages/10/attachments/att-1/versions/1.pdf",
            )

        self.assertEqual(result.url, "https://example.com/presigned")

    def test_bucket_attachment_url_rejects_invalid_key(self):
        with self.assertRaises(api.HTTPException) as raised:
            api.get_archive_attachment_url(
                "archive",
                key="pages/10/metadata.json",
            )
        self.assertEqual(raised.exception.status_code, 404)

    # -------------------------------------------------------------------------
    # Local GET route tests
    # -------------------------------------------------------------------------
    def test_list_local_archive_objects(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "archive"
            metadata = archive / "pages" / "10" / "metadata.json"
            metadata.parent.mkdir(parents=True)
            metadata.write_text('{"title": "Project"}', encoding="utf-8")

            archive_path = str(archive)
            result = api.list_local_archive_objects(archive_path)

        self.assertEqual(result.keys, ["pages/10/metadata.json"])
        self.assertFalse(result.is_truncated)

    def test_get_local_archive_object(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "archive"
            metadata = archive / "pages" / "10" / "metadata.json"
            metadata.parent.mkdir(parents=True)
            metadata.write_text('{"title": "Project"}', encoding="utf-8")

            archive_path = str(archive)
            result = api.get_local_archive_object(
                archive_path, "pages/10/metadata.json"
            )

        self.assertEqual(result.body, b'{"title": "Project"}')

    def test_get_local_archive_attachment_streams_file(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "archive"
            att_dir = archive / "pages" / "10" / "attachments" / "att-1" / "versions"
            att_dir.mkdir(parents=True)
            att_file = att_dir / "1.pdf"
            att_file.write_bytes(b"binary attachment data")

            archive_path = str(archive)
            result = api.get_local_archive_attachment(
                archive_path,
                key="pages/10/attachments/att-1/versions/1.pdf",
            )

        self.assertEqual(str(result.path), str(att_file.resolve()))

    def test_get_local_archive_attachment_rejects_invalid_key(self):
        with self.assertRaises(api.HTTPException) as raised:
            api.get_local_archive_attachment(
                ".",
                key="pages/10/metadata.json",
            )
        self.assertEqual(raised.exception.status_code, 404)

    # -------------------------------------------------------------------------
    # Page check route tests
    # -------------------------------------------------------------------------

    def test_page_parent_returns_immediate_parent(self):
        with patch.object(
            api,
            "get_page",
            return_value={"ancestors": [{"id": "10"}, {"id": "20"}]},
        ):
            result = api.check_page_parent("30")

        self.assertEqual(result.page_id, "30")
        self.assertEqual(result.parent_page_id, "20")

    def test_page_parent_root_returns_none(self):
        with patch.object(
            api,
            "get_page",
            return_value={"ancestors": []},
        ):
            result = api.check_page_parent("10")

        self.assertEqual(result.page_id, "10")
        self.assertIsNone(result.parent_page_id)

    def test_page_children_returns_direct_children(self):
        with patch.object(
            api,
            "get_child_pages",
            return_value=[{"id": "20"}, {"id": "30"}],
        ):
            result = api.check_page_children("10")

        self.assertEqual(result.page_id, "10")
        self.assertEqual(result.children, ["20", "30"])

    def test_page_comments_returns_comments(self):
        with patch.object(
            api,
            "get_page_comments",
            return_value=[{"id": "1"}, {"id": "2"}],
        ):
            result = api.check_page_comments("30")

        self.assertEqual(result.page_id, "30")
        self.assertEqual(len(result.comments), 2)

    def test_page_attachments_returns_attachments(self):
        with patch.object(
            api,
            "get_attachments",
            return_value=[{"id": "att-1", "title": "file.pdf"}],
        ):
            result = api.check_page_attachments("30")

        self.assertEqual(result.page_id, "30")
        self.assertEqual(len(result.attachments), 1)
        self.assertEqual(result.attachments[0]["id"], "att-1")

    # -------------------------------------------------------------------------
    # S3 delete route tests
    # -------------------------------------------------------------------------

    def test_delete_page_deletes_all_objects_and_updates_state(self):
        paginator = Mock()
        paginator.paginate.return_value = [
            {
                "Contents": [
                    {"Key": "pages/30/metadata.json"},
                    {"Key": "pages/30/versions/1.json"},
                ]
            }
        ]
        state = {
            "pages": {"30": {"status": "completed"}},
            "hierarchy": [
                {
                    "root": "10",
                    "children": [
                        {
                            "root": "20",
                            "children": [{"root": "30", "children": []}],
                        },
                    ],
                }
            ],
            "attachments": {},
            "comments": {},
            "stats": {},
        }
        with (
            patch.object(api.s3, "head_bucket"),
            patch.object(api.s3, "get_paginator", return_value=paginator),
            patch.object(api.s3, "delete_objects") as delete_objects,
            patch.object(api, "load_state", return_value=state),
            patch.object(api, "save_state") as save_state,
        ):
            result = api.delete_page("archive", "30", allow=True)

        self.assertTrue(result.ok)
        delete_objects.assert_called_once_with(
            Bucket="archive",
            Delete={
                "Objects": [
                    {"Key": "pages/30/metadata.json"},
                    {"Key": "pages/30/versions/1.json"},
                ]
            },
        )
        saved_state = save_state.call_args.args[0]
        self.assertEqual(saved_state["pages"], {})
        self.assertEqual(
            saved_state["hierarchy"],
            [{"root": "10", "children": [{"root": "20", "children": []}]}],
        )

    def test_delete_page_reports_missing_page(self):
        with (
            patch.object(api.s3, "head_bucket"),
            patch.object(
                api.s3,
                "get_paginator",
                return_value=Mock(paginate=Mock(return_value=[])),
            ),
        ):
            result = api.delete_page("archive", "30", allow=True)

        self.assertFalse(result.ok)
        self.assertIn("not found", result.detail)

    def test_delete_page_recursive_deletes_descendant_pages(self):
        paginator = Mock()
        paginator.paginate.side_effect = [
            [
                {"Contents": [
                    {"Key": "pages/30/metadata.json"},
                    {"Key": "pages/30/versions/1.json"},
                ]}
            ],
            [{"Contents": [{"Key": "pages/20/metadata.json"}]}],
            [{"Contents": [{"Key": "pages/10/metadata.json"}]}],
        ]
        state = {
            "pages": {
                "30": {"status": "completed", "exported_versions": [1]},
                "20": {"status": "completed"},
                "10": {"status": "completed"},
            },
            "hierarchy": [
                {
                    "root": "30",
                    "children": [
                        {
                            "root": "20",
                            "children": [{"root": "10", "children": []}],
                        }
                    ],
                }
            ],
            "attachments": {"att-1": {"page_id": "20"}},
            "comments": {"44": {"page_id": "10"}},
            "stats": {},
        }
        with (
            patch.object(api, "get_all_pages", return_value=["30", "20", "10"]),
            patch.object(api.s3, "head_bucket"),
            patch.object(api.s3, "get_paginator", return_value=paginator),
            patch.object(api.s3, "delete_objects") as delete_objects,
            patch.object(api, "load_state", return_value=state),
            patch.object(api, "save_state") as save_state,
        ):
            result = api.delete_page("archive", "30", allow=True, recursive=True)

        self.assertTrue(result.ok)
        # delete_objects should be called once with all keys batched together
        self.assertEqual(delete_objects.call_count, 1)
        all_keys = []
        for call in delete_objects.call_args_list:
            all_keys.extend(obj["Key"] for obj in call.kwargs["Delete"]["Objects"])
        self.assertIn("pages/30/metadata.json", all_keys)
        self.assertIn("pages/30/versions/1.json", all_keys)
        self.assertIn("pages/20/metadata.json", all_keys)
        self.assertIn("pages/10/metadata.json", all_keys)
        saved_state = save_state.call_args.args[0]
        self.assertEqual(saved_state["pages"], {})
        self.assertEqual(saved_state["attachments"], {})
        self.assertEqual(saved_state["comments"], {})
        # Entire subtree rooted at 30 is removed from hierarchy
        self.assertEqual(saved_state["hierarchy"], [])
        self.assertIn("page(s)", result.detail)
        self.assertIn("'30'", result.detail)
        self.assertIn("'20'", result.detail)
        self.assertIn("'10'", result.detail)

    def test_delete_page_version_rejects_invalid_version_index(self):
        with patch.object(api.s3, "head_object") as head_object:
            with self.assertRaises(api.HTTPException) as raised:
                api.delete_page_version("archive", "30", 0, allow=True)

        self.assertEqual(raised.exception.status_code, 422)
        head_object.assert_not_called()

    # -------------------------------------------------------------------------
    # Local delete route tests
    # -------------------------------------------------------------------------

    def test_delete_local_page_version_rejects_invalid_index(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(api.HTTPException) as raised:
                api.delete_local_page_version(directory, "30", 0, allow=True)

        self.assertEqual(raised.exception.status_code, 422)

    def test_delete_local_comment_rejects_missing_comment(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "archive"
            archive.mkdir()
            with self.assertRaises(api.HTTPException) as raised:
                api.delete_local_page_comment(str(archive), "30", "99", allow=True)

        self.assertEqual(raised.exception.status_code, 404)

    def test_delete_local_page_recursive_deletes_descendant_pages(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / "archive"
            archive.mkdir()
            for pid in ("30", "20", "10"):
                page_dir = archive / "pages" / pid
                page_dir.mkdir(parents=True)
                (page_dir / "metadata.json").write_text("{}", encoding="utf-8")

            state = {
                "pages": {
                    "30": {"status": "completed"},
                    "20": {"status": "completed"},
                    "10": {"status": "completed"},
                },
                "hierarchy": [
                    {
                        "root": "30",
                        "children": [
                            {
                                "root": "20",
                                "children": [{"root": "10", "children": []}],
                            }
                        ],
                    }
                ],
                "attachments": {"att-1": {"page_id": "20"}},
                "comments": {"44": {"page_id": "10"}},
                "stats": {},
            }
            with (
                patch.object(api, "get_all_pages", return_value=["30", "20", "10"]),
                patch.object(api, "load_state", return_value=state),
                patch.object(api, "save_state") as save_state,
            ):
                result = api.delete_local_page(str(archive), "30", allow=True, recursive=True)

        self.assertTrue(result.ok)
        # All page directories should be removed
        for pid in ("30", "20", "10"):
            self.assertFalse((archive / "pages" / pid).exists())
        saved_state = save_state.call_args.args[0]
        self.assertEqual(saved_state["pages"], {})
        self.assertEqual(saved_state["attachments"], {})
        self.assertEqual(saved_state["comments"], {})
        # Entire subtree rooted at 30 is removed from hierarchy
        self.assertEqual(saved_state["hierarchy"], [])
        self.assertIn("page(s)", result.detail)

    # -------------------------------------------------------------------------
    # Export route tests
    # -------------------------------------------------------------------------

    def test_export_local_route_passes_request_parameters_to_archive_service(self):
        start = datetime.fromisoformat("2025-01-01T00:00:00+00:00")
        expected = api.LocalArchiveResponse(
            page_id="30",
            recursive=False,
            local_directory_path="/tmp/archive",
            pages_requested=1,
            pages_archived=1,
            pages_failed=0,
            results=[],
        )
        with patch.object(api, "_archive", return_value=expected) as archive:
            result = api.export_page_local_path(
                "30",
                local_directory_path="/tmp/archive",
                recursive=False,
                start_timestamp=start,
            )

        archive.assert_called_once_with(
            "30",
            False,
            local_directory="/tmp/archive",
            start_timestamp=start,
            end_timestamp=None,
        )
        self.assertEqual(result, expected)

    # -------------------------------------------------------------------------
    # Health route tests
    # -------------------------------------------------------------------------

    def test_s3_health_returns_ok_when_reachable(self):
        with patch.object(api.s3, "list_buckets"):
            result = api.check_s3()
        self.assertTrue(result.ok)
        self.assertEqual(result.detail, "S3 reachable with configured credentials.")

    def test_s3_health_reports_failure_when_unreachable(self):
        with patch.object(api.s3, "list_buckets", side_effect=RuntimeError("down")):
            result = api.check_s3()
        self.assertFalse(result.ok)
        self.assertIn("down", result.detail)

    # -------------------------------------------------------------------------
    # Root route test
    # -------------------------------------------------------------------------
    def test_root_returns_service_info(self):
        result = api.root()
        self.assertEqual(result.name, "confluence-export")
        self.assertEqual(result.docs, "/docs")
        self.assertTrue(result.version)


if __name__ == "__main__":
    unittest.main()
