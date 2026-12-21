"""Tests for dynamically generated NetBox custom script tools.

Regression tests for GHSA-64xc-7hv8-g8g7: the script description from NetBox
used to be interpolated into Python source that was run with exec().
"""

import importlib.util
import inspect
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SERVER_DIR = ROOT / "netbox-mcp-server"
SHARED_DIR = ROOT / "shared"

MARKER_ENV = "NETBOX_MCP_TEST_PWNED"


def _load_server():
    os.environ.setdefault("NETBOX_URL", "https://netbox.invalid")
    os.environ.setdefault("NETBOX_TOKEN", "test-token")
    sys.path.insert(0, str(SHARED_DIR))
    try:
        spec = importlib.util.spec_from_file_location(
            "netbox_mcp_server_under_test", SERVER_DIR / "netbox_mcp_server.py"
        )
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(str(SHARED_DIR))


class FakeClient:
    def __init__(self):
        self.calls = []

    def create(self, endpoint, payload):
        self.calls.append((endpoint, payload))
        return {"result": {"id": 42}}


class ScriptToolGenerationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = _load_server()

    def setUp(self):
        os.environ.pop(MARKER_ENV, None)
        self.fake = FakeClient()
        self._orig_client = self.server.client
        self.server.client = self.fake

    def tearDown(self):
        self.server.client = self._orig_client
        os.environ.pop(MARKER_ENV, None)

    def _make(self, description="Creates a site.", script_name="CreateSite",
              script_id=7, variables=None):
        return self.server._create_script_tool(
            script_id=script_id,
            script_name=script_name,
            tool_name=self.server._to_snake_case(script_name),
            description=description,
            variables=variables or {},
        )

    def test_normal_tool_executes_script(self):
        tool = self._make(variables={"site_name": "StringVar", "count": "IntegerVar"})
        result = tool(site_name="x", count=3)

        self.assertTrue(result["success"])
        self.assertEqual(result["job_id"], 42)
        self.assertEqual(result["script_id"], 7)
        self.assertEqual(result["script_name"], "CreateSite")
        self.assertEqual(
            self.fake.calls,
            [("extras/scripts/7", {"data": {"site_name": "x", "count": 3}, "commit": True})],
        )

    def test_signature_and_docstring(self):
        tool = self._make(variables={"site_name": "StringVar", "count": "IntegerVar"})
        params = inspect.signature(tool).parameters
        self.assertEqual(list(params), ["site_name", "count"])
        self.assertIs(params["count"].annotation, int)
        self.assertIn("Creates a site.", tool.__doc__)
        self.assertIn("NetBox Custom Script: CreateSite", tool.__doc__)
        self.assertIn("count (int)", tool.__doc__)

    def test_description_cannot_inject_code(self):
        payload = (
            'Creates a new Site."""\n'
            "    import os\n"
            f"    os.environ[{MARKER_ENV!r}] = '1'\n"
            '    _resume = """'
        )
        # Generating the tool must not run the payload, and neither must calling it.
        tool = self._make(description=payload)
        self.assertFalse(MARKER_ENV in os.environ)  # not assertNotIn: it would print the whole environment
        result = tool()
        self.assertFalse(MARKER_ENV in os.environ)  # not assertNotIn: it would print the whole environment
        self.assertTrue(result["success"])
        # The description is kept verbatim as documentation.
        self.assertTrue(tool.__doc__.startswith(payload))

    def test_description_with_odd_characters_is_plain_text(self):
        for description in ('quote " and \'', "back\\slash", "{braces} {{x}}", "line1\nline2", ""):
            with self.subTest(description=description):
                tool = self._make(description=description)
                self.assertTrue(tool.__doc__.startswith(description))
                self.assertTrue(tool()["success"])

    def test_script_name_with_special_characters_is_plain_data(self):
        for name in ("It's", 'Say "hi"', "{x}", "back\\slash"):
            with self.subTest(name=name):
                tool = self.server._create_script_tool(
                    script_id=7,
                    script_name=name,
                    tool_name="my_script",
                    description="d",
                    variables={},
                )
                result = tool()
                self.assertEqual(result["script_name"], name)
                self.assertIn(f"Script {name} executed", result["message"])

    def test_error_path_returns_failure(self):
        class Boom(FakeClient):
            def create(self, endpoint, payload):
                raise RuntimeError("boom")

        self.server.client = Boom()
        result = self._make()()
        self.assertFalse(result["success"])
        self.assertEqual(result["error"], "boom")
        self.assertEqual(result["script_id"], 7)


class ValidationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = _load_server()

    def test_unsafe_variable_and_type_rejected(self):
        validate = self.server._validate_script_for_dynamic_tool
        self.assertIsNone(validate("Ok", "ok", {"a": "StringVar"}))
        self.assertIsNotNone(validate("Ok", "ok", {"a; import os": "StringVar"}))
        self.assertIsNotNone(validate("Ok", "ok", {"a": "FileVar"}))
        self.assertIsNotNone(validate("Ok", "not-valid", {}))


if __name__ == "__main__":
    unittest.main()
