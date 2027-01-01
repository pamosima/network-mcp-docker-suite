"""Tests that the Prometheus query tools format results that contain data."""

import importlib.util
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SHARED_DIR = ROOT / "shared"


def _load():
    sys.path.insert(0, str(SHARED_DIR))
    try:
        spec = importlib.util.spec_from_file_location(
            "prometheus_mcp_server", ROOT / "prometheus-mcp-server" / "prometheus_mcp_server.py"
        )
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(str(SHARED_DIR))


def _call(tool, *args):
    """FastMCP may wrap tools; call the plain function either way."""
    return getattr(tool, "fn", tool)(*args)


def _response(result_type, series):
    return {"status": "success", "data": {"resultType": result_type, "result": [series]}}


class QueryResultTests(unittest.TestCase):
    def setUp(self):
        self.server = _load()

    def test_instant_query_with_data(self):
        response = _response("vector", {"metric": {"job": "gnmic"}, "value": [1798800000, "1"]})
        with mock.patch.object(self.server, "_make_request", return_value=response):
            result = _call(self.server.query_prometheus, "up")
        self.assertTrue(result["success"])
        self.assertIn('{job="gnmic"} => 1 @ ', result["formatted"])

    def test_range_query_with_data(self):
        series = {"metric": {"job": "gnmic"}, "values": [[1798800000, "1"], [1798800060, "0"]]}
        with mock.patch.object(self.server, "_make_request", return_value=_response("matrix", series)):
            result = _call(self.server.query_prometheus_range, "up")
        self.assertTrue(result["success"])
        self.assertIn("Points: 2", result["formatted"])
        self.assertRegex(result["formatted"], r"\(1\) -> .* \(0\)")


if __name__ == "__main__":
    unittest.main()
