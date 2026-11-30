import os
from pathlib import Path
import subprocess
import tempfile
import unittest


LAUNCHER = Path(__file__).with_name("run-gw-setup.sh").resolve()


class ComposeLauncherTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        docker = Path(temp.name) / "docker"
        docker.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\nexit 23\n')
        docker.chmod(0o755)
        self.env = dict(os.environ, PATH=f"{temp.name}:{os.environ['PATH']}")
        self.env.pop("RTI_LICENSE_HOST_PATH", None)

    def launch(self, *args):
        return subprocess.run([LAUNCHER, *args], env=self.env, capture_output=True, text=True)

    def test_setup_delegates_to_shared_service(self):
        result = self.launch()
        args = result.stdout.splitlines()
        self.assertEqual(result.returncode, 23)
        self.assertEqual(args[:4], ["compose", "-f", str(LAUNCHER.parents[4] /
                                                         "docker-compose.connext-7.7.yml"), "run"])
        self.assertEqual(args[-3:], ["connext", "grpc-dds-gateway", "setup"])
        self.assertNotIn("-p", args)

    def test_published_mode_is_explicit_and_loopback_only(self):
        result = self.launch("--run", "examples", "--port", "50071")
        args = result.stdout.splitlines()
        self.assertEqual(result.returncode, 23)
        self.assertIn("127.0.0.1:50071:50051", args)
        self.assertIn("grpc-published", args)
        self.assertIn("/gateway/examples", args)
        self.assertNotEqual(self.launch("--run", "..").returncode, 23)
