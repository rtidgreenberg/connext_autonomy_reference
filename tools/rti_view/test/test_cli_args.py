#!/usr/bin/env python3
# (c) Copyright, Real-Time Innovations, 2026.  All rights reserved.
# RTI grants Licensee a license to use, modify, compile, and create derivative
# works of the software solely for use with RTI Connext DDS. Licensee may
# redistribute copies of the software provided that all such copies are subject
# to this license. The software is provided "as is", with no warranty of any
# type, including any warranty for fitness for any purpose. RTI is under no
# obligation to maintain or support the software. RTI shall not be liable for
# any incidental or consequential damages arising out of the use or inability
# to use the software.
"""CLI argument tests for rti_view."""

import os
import subprocess
import sys
import unittest
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from rti_view.__main__ import parse_args
import rti_view.__main__ as main_module


class TestCliArgs(unittest.TestCase):
    def test_missing_direct_view_topic_exits_unsuccessfully(self):
        result = subprocess.run(
            [sys.executable, "-m", "rti_view", "--direct-view", "-t", "MissingTopic",
             "-f", "value", "--timeout", "0"], cwd=ROOT, capture_output=True,
            text=True, timeout=15)
        self.assertEqual(result.returncode, 1)
        self.assertIn("not discovered", result.stderr)

    def test_interactive_defaults(self):
        args = parse_args([])

        self.assertEqual(args.domain, 0)
        self.assertIsNone(args.topic)
        self.assertIsNone(args.field)
        self.assertEqual(args.mode, "text")

    def test_direct_view_args(self):
        args = parse_args(["-d", "7", "-t", "Telemetry", "-f", "position.x", "-m", "plot", "--direct-view"])

        self.assertEqual(args.domain, 7)
        self.assertEqual(args.topic, "Telemetry")
        self.assertEqual(args.field, "position.x")
        self.assertEqual(args.mode, "plot")
        self.assertTrue(args.direct_view)

    def test_topic_requires_field(self):
        with self.assertRaises(SystemExit):
            parse_args(["-t", "Telemetry"])

    def test_field_requires_topic(self):
        with self.assertRaises(SystemExit):
            parse_args(["-f", "position.x"])

    def test_direct_view_requires_topic_and_field(self):
        with self.assertRaises(SystemExit):
            parse_args(["--direct-view"])

    def test_main_routes_direct_args_into_shell_view(self):
        args = parse_args(["-d", "7", "-t", "Telemetry", "-f", "position.x", "-m", "plot", "--history", "45"])

        with patch.object(main_module, "parse_args", return_value=args), \
             patch("rti_view.views.main_window.run_interactive") as run_interactive:
            main_module.main()

        run_interactive.assert_called_once_with(
            domain_id=7,
            topic_name="Telemetry",
            field_path="position.x",
            mode="plot",
            history_seconds=45,
        )

    def test_main_routes_direct_view_args_into_direct_runner(self):
        args = parse_args([
            "-d", "7", "-t", "Telemetry", "-f", "position.x", "-m", "plot",
            "--history", "45", "--timeout", "12", "--direct-view",
        ])

        with patch.object(main_module, "parse_args", return_value=args), \
             patch("rti_view.subscriber.run_direct_view") as run_direct_view:
            main_module.main()

        run_direct_view.assert_called_once_with(
            domain_id=7,
            topic_name="Telemetry",
            field_path="position.x",
            mode="plot",
            history_seconds=45,
            timeout=12.0,
        )


if __name__ == "__main__":
    unittest.main()
