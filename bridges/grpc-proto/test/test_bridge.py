from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest

from grpc_gateway import configure, create_config, generate, validate
from grpc_gateway.config import GatewayError


ROOT = Path(__file__).resolve().parents[1]


class BridgeTests(unittest.TestCase):
    """Check that the recovered standalone package works outside its old layout."""

    def setUp(self):
        """Create a private workspace whose path also exercises space handling."""
        temporary = tempfile.TemporaryDirectory(prefix="grpc bridge ")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = self.root / "gateway.xml"
        create_config(
            self.config,
            [str(ROOT / "examples/grpc/maritime-demo/ctd.proto")],
            [],
        )
        self.updates = {
            "gateway.method.maritime.CtdTelemetry.EchoReading.enabled": "true",
            "gateway.method.maritime.CtdTelemetry.EchoReading.service_name": "CtdEchoService",
            "gateway.method.maritime.CtdTelemetry.UploadReadings.enabled": "true",
            "gateway.method.maritime.CtdTelemetry.UploadReadings.input_topic": "CtdReadings",
            "gateway.method.maritime.CtdTelemetry.WatchReadings.enabled": "true",
            "gateway.method.maritime.CtdTelemetry.WatchReadings.output_topic": "CtdUpdates",
            "gateway.method.maritime.CtdTelemetry.WatchReadings.filter_field": "sensor_id",
            "gateway.method.maritime.CtdTelemetry.ExchangeReadings.enabled": "true",
            "gateway.method.maritime.CtdTelemetry.ExchangeReadings.input_topic": "CtdExchangeReadings",
            "gateway.method.maritime.CtdTelemetry.ExchangeReadings.output_topic": "CtdFeedback",
            "gateway.method.maritime.CtdTelemetry.ExchangeReadings.filter_field": "sensor_id",
            "gateway.type.maritime.CtdReading.keys": "sensor_id",
        }

    def test_four_method_configuration(self):
        """Verify that the standalone API retains all four RPC patterns."""
        configure(self.config, self.updates)
        model = validate(self.config)
        self.assertEqual(len(model.methods), 4)
        self.assertEqual(
            {(method.client_streaming, method.server_streaming) for method in model.methods},
            {(False, False), (True, False), (False, True), (True, True)},
        )

    def test_invalid_update_preserves_configuration(self):
        """Ensure validation errors leave a user's saved configuration intact."""
        configure(self.config, self.updates)
        before = self.config.read_bytes()
        with self.assertRaises(GatewayError):
            configure(self.config, {"gateway.method.maritime.CtdTelemetry.EchoReading.enabled": "invalid"})
        self.assertEqual(self.config.read_bytes(), before)

    def test_init_preserves_existing_configuration(self):
        """Ensure creating a configuration never overwrites an existing file."""
        before = self.config.read_bytes()
        with self.assertRaises(GatewayError):
            create_config(self.config, [], [])
        self.assertEqual(self.config.read_bytes(), before)

    @unittest.skipUnless(os.environ.get("GATEWAY_CODEGEN_TESTS") == "1", "requires Connext code generation")
    def test_generate_in_path_with_spaces(self):
        """Exercise the recovered templates and generated Python syntax."""
        configure(self.config, self.updates)
        output = self.root / "generated bridge"
        generate(self.config, output)
        for name in ("CMakeLists.txt", "src/gateway.cxx", "src/runtime.hpp", "gateway.xml"):
            self.assertTrue((output / name).is_file(), name)
        self.assertFalse((output / "qos.xml").exists())
        self.assertFalse((output / "configuration.xml").exists())
        python_files = list(output.rglob("*.py"))
        self.assertTrue(python_files)
        for path in python_files:
            compile(path.read_text(), str(path), "exec")


if __name__ == "__main__":
    unittest.main()
