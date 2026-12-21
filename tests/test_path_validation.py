"""Tests that caller-supplied identifiers cannot change the backend REST URL.

Covers the GitLab, Catalyst Center, ISE and ThousandEyes servers
(GHSA-45fv-p57j-w2qf: REST URL path-segment traversal and GitLab file allowlist bypass).
"""

import importlib.util
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SHARED_DIR = ROOT / "shared"

ENV = {
    "CATC_URL": "https://catc.invalid",
    "CATC_USERNAME": "u",
    "CATC_PASSWORD": "p",
    "ISE_HOST": "ise.invalid",
    "ISE_USERNAME": "u",
    "ISE_PASSWORD": "p",
    "TE_TOKEN": "t",
    "GITLAB_TOKEN": "t",
    "GITLAB_URL": "https://gitlab.invalid",
}


def _load(name, relpath):
    for key, value in ENV.items():
        os.environ.setdefault(key, value)
    sys.path.insert(0, str(SHARED_DIR))
    try:
        spec = importlib.util.spec_from_file_location(name, ROOT / relpath)
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        # Keep the importing quiet and offline: no network at import time.
        with mock.patch("requests.Session.request", side_effect=RuntimeError("no network in tests")), \
             mock.patch("requests.Session.post", side_effect=RuntimeError("no network in tests")), \
             mock.patch("requests.Session.get", side_effect=RuntimeError("no network in tests")):
            spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(str(SHARED_DIR))


def _fn(tool):
    """FastMCP may wrap tools; return the plain function either way."""
    return getattr(tool, "fn", tool)


BAD_SEGMENTS = [
    "x/../../network-health",
    "..",
    ".",
    "a/b",
    "a?b=1",
    "a#b",
    "%2e%2e",
    "..%2f..%2fusers",
    "a\\b",
    "a b",
    "",
    "a\nb",
]


class RecordingApi:
    def __init__(self):
        self.calls = []

    def get(self, endpoint, params=None):
        self.calls.append(endpoint)
        return {"ok": True}


class GitLabTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.g = _load("gitlab_under_test", "gitlab-mcp-server/gitlab_mcp_server.py")

    def test_file_path_traversal_and_encodings_rejected(self):
        for path in (
            "ansible/../../README.md",
            "ansible/../.env",
            "ansible/%2e%2e/.env",
            "ansible/..%2f.env",
            "ansible/%252e%252e/.env",
            "/ansible/x.yml",
            "ansible//x.yml",
            "ansible/x.yml?ref=main",
            "ansible\\x.yml",
        ):
            with self.subTest(path=path):
                self.assertIsNotNone(self.g._validate_file_path(path))

    def test_plain_allowed_file_path_accepted(self):
        self.assertIsNone(self.g._validate_file_path("ansible/playbook.yml"))
        self.assertIsNone(self.g._validate_file_path("host_vars/sw-1.yml"))

    def test_project_id_accepts_ids_and_paths(self):
        enc = self.g._encode_project_id
        self.assertEqual(enc("9"), ("9", None))
        self.assertEqual(enc("group/repo"), ("group%2Frepo", None))
        self.assertEqual(enc("group/sub.group/my-repo_1"), ("group%2Fsub.group%2Fmy-repo_1", None))
        self.assertEqual(enc("group%2Frepo"), ("group%2Frepo", None))  # already encoded, accepted once

    def test_project_id_rejects_injection(self):
        for value in (
            "1/repository/files/.env?ref=main#",
            "1?x=1",
            "../x",
            "a/../b",
            "a%252Fb",
            "a%2F..%2Fb",
            "",
            " ",
            "a b",
            "a\\b",
            "a@b",
        ):
            with self.subTest(value=value):
                encoded, error = self.g._encode_project_id(value)
                self.assertIsNone(encoded)
                self.assertIsNotNone(error)

    def test_artifact_path(self):
        self.assertIsNone(self.g._validate_artifact_path("ansible/dry_run.log"))
        for value in ("../x", "a/../b", "/abs", "a%2e%2e/b", "a?b", "a//b"):
            with self.subTest(value=value):
                self.assertIsNotNone(self.g._validate_artifact_path(value))

    def test_tool_blocks_poc_and_requests_encoded_url(self):
        seen = []

        def fake(method, endpoint, **kwargs):
            seen.append((method, endpoint))
            return {"success": True, "data": {"content": "", "encoding": "text"}}

        get_file = _fn(self.g.get_gitlab_repository_file)
        with mock.patch.object(self.g, "_make_request", side_effect=fake):
            result = get_file("1/repository/files/.env?ref=main#", "ansible/playbook.yml")
            self.assertFalse(result["success"])
            self.assertEqual(seen, [])  # nothing was sent to GitLab

            get_file("group/repo", "ansible/playbook.yml")
            self.assertEqual(
                seen, [("GET", "projects/group%2Frepo/repository/files/ansible%2Fplaybook%2Eyml")]
            )

    def test_tool_blocks_traversal_file_path(self):
        seen = []
        get_file = _fn(self.g.get_gitlab_repository_file)
        with mock.patch.object(self.g, "_make_request", side_effect=lambda *a, **k: seen.append(a) or {"success": True, "data": {}}):
            result = get_file("9", "ansible/../../.env")
        self.assertFalse(result["success"])
        self.assertEqual(seen, [])


class SegmentToolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.catc = _load("catc_under_test", "catc-mcp-server/catc_mcp_server.py")
        cls.ise = _load("ise_under_test", "ise-mcp-server/ise_mcp_server.py")
        cls.te = _load("te_under_test", "thousandeyes-mcp-server/thousandeyes_mcp_server.py")

    def _check(self, module, api_name, calls):
        """calls: list of (tool_name, kwargs-builder taking the bad value, valid kwargs, expected endpoint)."""
        for tool_name, build, valid_kwargs, expected in calls:
            tool = _fn(getattr(module, tool_name))
            api = RecordingApi()
            with mock.patch.object(module, api_name, api):
                self.assertEqual(tool(**valid_kwargs), {"ok": True})
                self.assertEqual(api.calls, [expected], tool_name)
                for bad in BAD_SEGMENTS:
                    with self.subTest(tool=tool_name, value=bad):
                        with self.assertRaises(ValueError):
                            tool(**build(bad))
                self.assertEqual(api.calls, [expected], f"{tool_name} sent a request for a bad value")

    def test_catalyst_center(self):
        uuid = "3f1c0a52-7e3b-4c1e-9d5a-0a1b2c3d4e5f"
        self._check(self.catc, "catc_api", [
            ("get_device_detail", lambda v: {"device_id": v}, {"device_id": uuid}, f"/network-device/{uuid}"),
            ("get_device_health", lambda v: {"device_id": v}, {"device_id": uuid}, f"/device-health/{uuid}"),
            ("get_compliance_detail", lambda v: {"device_id": v}, {"device_id": uuid}, f"/compliance/{uuid}/detail"),
        ])

    def test_ise(self):
        uuid = "8a1d2c3e-1111-2222-3333-444455556666"
        self._check(self.ise, "ise_api", [
            ("ise_get_endpoint_group_by_id", lambda v: {"group_id": v}, {"group_id": uuid}, f"endpointgroup/{uuid}"),
            ("ise_get_endpoint_by_id", lambda v: {"endpoint_id": v}, {"endpoint_id": uuid}, f"endpoint/{uuid}"),
        ])

    def test_thousandeyes(self):
        self._check(self.te, "te_api", [
            ("te_get_test_results", lambda v: {"test_id": 1, "test_type": v},
             {"test_id": 1, "test_type": "http-server"}, "/test-results/1/http-server"),
            ("te_get_dashboard", lambda v: {"dashboard_id": v},
             {"dashboard_id": "abc123"}, "/dashboards/abc123"),
            ("te_get_dashboard_widget", lambda v: {"dashboard_id": "abc123", "widget_id": v},
             {"dashboard_id": "abc123", "widget_id": "w-1"}, "/dashboards/abc123/widgets/w-1"),
        ])


if __name__ == "__main__":
    unittest.main()
