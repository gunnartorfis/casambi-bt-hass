"""Test diagnostic contracts without installing the Home Assistant runtime.

Extract the production methods with AST to isolate observational behavior from
Home Assistant and Casambi dependencies; no replacement implementations are used.
"""

import ast
from contextlib import contextmanager
import logging
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import Mock


class ConnectionStateError(Exception):
    """Casambi has not loaded its network yet."""


class UnloadedNetwork:
    connected = False

    @property
    def units(self):
        raise ConnectionStateError("private exception text")


def load_methods(logger, bluetooth):
    path = Path(__file__).parents[1] / "custom_components/casambi_bt/__init__.py"
    tree = ast.parse(path.read_text())
    api = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "CasambiApi")
    names = {"log_health", "_log_health", "trace_command"}
    methods = [node for node in api.body if isinstance(node, ast.FunctionDef) and node.name in names]
    module = ast.Module(body=methods, type_ignores=[])
    namespace = dict(callback=lambda fn: fn, contextmanager=contextmanager, monotonic=monotonic,
                     bluetooth=bluetooth, ConnectionStateError=ConnectionStateError, _DIAG_LOGGER=logger)
    exec(compile(module, str(path), "exec"), namespace)
    return type("DiagnosticApi", (), {name: namespace[name] for name in names})


class DiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.logger = Mock(spec=logging.Logger)
        self.bluetooth = SimpleNamespace(async_last_service_info=Mock(return_value=None))
        self.api = load_methods(self.logger, self.bluetooth)()
        self.api.hass = SimpleNamespace(states=SimpleNamespace(async_all=Mock(return_value=[])))
        self.api.casa = UnloadedNetwork()
        self.api.address = "AA:BB:CC:DD:EE:FF"
        self.api._connected_at = None
        self.api._last_unit_update = None
        self.api._last_advertisement = None
        self.api._reconnect_lock = SimpleNamespace(locked=lambda: False)

    def test_snapshot_before_network_loaded(self):
        self.api.log_health()
        args = self.logger.info.call_args.args
        self.assertEqual(args[1:3], (self.api.address, False))
        self.assertIsNone(args[8])  # Unknown online count, not a misleading zero.
        self.assertIsNone(args[9])

    def test_snapshot_records_source_signal_and_online_count(self):
        self.bluetooth.async_last_service_info.return_value = SimpleNamespace(source="proxy-a", rssi=-67)
        self.api.casa = SimpleNamespace(connected=True, units=[SimpleNamespace(online=True), SimpleNamespace(online=False)])
        self.api._connected_at = monotonic() - 20
        self.api.log_health()
        args = self.logger.info.call_args.args
        self.assertEqual(args[6:10], ("proxy-a", -67, 1, 2))

    def test_snapshot_failure_cannot_interrupt_control(self):
        self.bluetooth.async_last_service_info.side_effect = RuntimeError("private exception text")
        self.api.log_health()
        self.assertEqual(self.logger.debug.call_args.args[-1], "RuntimeError")
        self.assertNotIn("private exception text", str(self.logger.mock_calls))

    def test_command_return_logs_without_claiming_acknowledgement(self):
        with self.api.trace_command("light.test", "turn_on"):
            pass
        self.assertIn("command_returned", self.logger.info.call_args.args[0])
        self.logger.error.assert_not_called()

    def test_command_preserves_original_error_and_redacts_message(self):
        error = ValueError("private exception text")
        self.bluetooth.async_last_service_info.side_effect = RuntimeError("snapshot error")
        with self.assertRaises(ValueError) as caught:
            with self.api.trace_command("light.test", "turn_on"):
                raise error
        self.assertIs(caught.exception, error)
        self.assertEqual(self.logger.error.call_args.args[-1], "ValueError")
        self.assertNotIn("private exception text", str(self.logger.mock_calls))


if __name__ == "__main__":
    unittest.main()
