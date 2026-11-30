from __future__ import annotations

import json
import os
from pathlib import Path
import pty
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
LAUNCHER = ROOT / "resource/docker/run-gw-setup.sh"


class LauncherTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repo = self.root / "repository with spaces"
        docker_dir = self.repo / "resource/docker"
        docker_dir.mkdir(parents=True)
        self.launcher = docker_dir / LAUNCHER.name
        shutil.copyfile(LAUNCHER, self.launcher)
        (docker_dir / "Dockerfile.grpc").write_text("FROM ubuntu:24.04\n")
        package = self.repo / "grpc_gateway"
        package.mkdir(parents=True)
        (package.parent / "pyproject.toml").write_text("[project]\nname = 'test'\n")
        self.source = package / "setup.py"
        self.source.write_text("# test package\n")
        self.license = self.root / "license with spaces.dat"
        self.license.write_text("test license")
        self.state = self.root / "image"
        self.log = self.root / "docker.jsonl"
        self.bin = self.root / "bin"
        self.bin.mkdir()
        docker = self.bin / "docker"
        docker.write_text("""#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys
args = sys.argv[1:]
with Path(os.environ["DOCKER_TEST_LOG"]).open("a") as stream:
    stream.write(json.dumps(args) + "\\n")
state = Path(os.environ["DOCKER_TEST_STATE"])
if args[:2] == ["image", "ls"]:
    status = int(os.environ.get("DOCKER_TEST_LOOKUP_ERROR", "0"))
    if status:
        print("Docker lookup failed", file=sys.stderr)
        sys.exit(status)
    if state.exists():
        print("sha256:test")
elif args[:2] == ["image", "inspect"]:
    print(state.read_text())
elif args[0] == "build":
    status = int(os.environ.get("DOCKER_TEST_BUILD_ERROR", "0"))
    if status:
        print("Docker build failed", file=sys.stderr)
        sys.exit(status)
    state.write_text(args[args.index("--label") + 1].split("=", 1)[1])
elif args[0] == "run":
    print("CONTAINER_STARTED")
    sys.exit(int(os.environ.get("DOCKER_TEST_RUN_ERROR", "0")))
else:
    sys.exit("Unexpected Docker command: " + repr(args))
""")
        docker.chmod(0o755)
        self.env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}",
                        RTI_LICENSE_HOST_PATH=str(self.license),
                        RTI_LICENSE_AGREEMENT_ACCEPTED="accepted",
                        DOCKER_TEST_LOG=str(self.log), DOCKER_TEST_STATE=str(self.state))
        for name in ("DOCKER_TEST_BUILD_ERROR", "DOCKER_TEST_LOOKUP_ERROR",
                     "DOCKER_TEST_RUN_ERROR"):
            self.env.pop(name, None)

    def run_launcher(self, *args, environment=None):
        return subprocess.run(
            ["bash", str(self.launcher), *args], cwd=self.root,
            env=self.env if environment is None else environment,
            text=True, capture_output=True, timeout=15)

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def build_once(self):
        result = self.run_launcher("true")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.log.write_text("")

    def test_missing_image_builds_then_starts_wizard(self):
        result = self.run_launcher()
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertEqual([call[0] for call in calls], ["image", "build", "run"])
        self.assertEqual(calls[-1][-2:], ["grpc-dds-gateway", "setup"])
        self.assertIn(str(self.repo), calls[1])
        self.assertIn(str(self.repo / "resource/docker/Dockerfile.grpc"), calls[1])
        self.assertIn(f"type=bind,source={self.license},target=/shared/rti_license.dat,readonly",
                      calls[-1])
        self.assertEqual(calls[-1][calls[-1].index("--network") + 1], "host")

    def test_current_image_is_reused_without_agreement_variable(self):
        self.build_once()
        environment = dict(self.env)
        del environment["RTI_LICENSE_AGREEMENT_ACCEPTED"]
        result = self.run_launcher("--shell", environment=environment)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(call[0] == "build" for call in self.calls()))
        self.assertEqual(self.calls()[-1][-1], "bash")

    def test_stale_image_stops_with_rebuild_instruction(self):
        self.build_once()
        self.source.write_text("# changed source\n")
        result = self.run_launcher()
        self.assertEqual(result.returncode, 1)
        self.assertIn("--rebuild", result.stderr)
        self.assertFalse(any(call[0] in ("build", "run") for call in self.calls()))

    def test_rebuild_updates_stale_image(self):
        self.build_once()
        self.source.write_text("# changed source\n")
        result = self.run_launcher("--rebuild", "--shell")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any(call[0] == "build" for call in self.calls()))
        self.assertEqual(self.calls()[-1][-1], "bash")

    def test_python_build_artifacts_do_not_mark_image_stale(self):
        self.build_once()
        artifact = self.source.parent.parent / "build/lib/grpc_gateway/setup.py"
        artifact.parent.mkdir(parents=True)
        artifact.write_text("# local packaging artifact\n")
        result = self.run_launcher("true")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any(call[0] == "build" for call in self.calls()))

    def test_unknown_image_version_is_not_silently_reused(self):
        self.state.write_text("")
        result = self.run_launcher()
        self.assertEqual(result.returncode, 1)
        self.assertIn("source version is unknown", result.stderr)

    def test_missing_agreement_stops_noninteractive_build(self):
        environment = dict(self.env)
        del environment["RTI_LICENSE_AGREEMENT_ACCEPTED"]
        result = self.run_launcher(environment=environment)
        self.assertEqual(result.returncode, 1)
        self.assertIn("export RTI_LICENSE_AGREEMENT_ACCEPTED=accepted", result.stderr)
        self.assertEqual(len(self.calls()), 1)

    def test_build_failure_never_starts_container(self):
        environment = dict(self.env, DOCKER_TEST_BUILD_ERROR="43")
        result = self.run_launcher(environment=environment)
        self.assertEqual(result.returncode, 43)
        self.assertIn("Docker build failed", result.stderr)
        self.assertFalse(any(call[0] == "run" for call in self.calls()))

    def test_lookup_error_is_not_treated_as_missing_image(self):
        result = self.run_launcher(environment=dict(self.env, DOCKER_TEST_LOOKUP_ERROR="42"))
        self.assertEqual(result.returncode, 42)
        self.assertIn("Docker lookup failed", result.stderr)
        self.assertEqual(len(self.calls()), 1)

    def test_command_arguments_and_exit_status_are_preserved(self):
        self.build_once()
        result = self.run_launcher("printf", "%s", "argument with spaces",
                                   environment=dict(self.env, DOCKER_TEST_RUN_ERROR="23"))
        self.assertEqual(result.returncode, 23)
        self.assertEqual(self.calls()[-1][-3:], ["printf", "%s", "argument with spaces"])
        self.assertNotIn("-it", self.calls()[-1])

    def test_help_requires_neither_license_nor_docker(self):
        environment = dict(self.env)
        del environment["RTI_LICENSE_HOST_PATH"]
        result = self.run_launcher("--help", environment=environment)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--rebuild", result.stdout)
        self.assertFalse(self.log.exists())

    def test_bad_options_and_license_fail_before_docker(self):
        for args in (["--unknown"], ["--shell", "true"]):
            with self.subTest(args=args):
                result = self.run_launcher(*args)
                self.assertEqual(result.returncode, 1)
                self.assertFalse(self.log.exists())
        for value in ("", str(self.root / "missing.dat"), str(self.root)):
            with self.subTest(license=value):
                result = self.run_launcher(
                    environment=dict(self.env, RTI_LICENSE_HOST_PATH=value))
                self.assertEqual(result.returncode, 1)
                self.assertIn("RTI_LICENSE_HOST_PATH", result.stderr)
                self.assertFalse(self.log.exists())

    def test_interactive_terminal_is_forwarded(self):
        self.build_once()
        master, slave = pty.openpty()
        try:
            result = subprocess.run(
                ["bash", str(self.launcher), "--shell"], cwd=self.root, env=self.env,
                stdin=slave, stdout=slave, stderr=slave, timeout=15)
            self.assertEqual(result.returncode, 0)
            self.assertIn("-it", self.calls()[-1])
        finally:
            os.close(master)
            os.close(slave)

    def test_interactive_first_build_requires_explicit_acceptance(self):
        for reply, expected in ((b"accepted\n", 0), (b"\n", 1)):
            with self.subTest(reply=reply):
                self.state.unlink(missing_ok=True)
                self.log.unlink(missing_ok=True)
                environment = dict(self.env)
                del environment["RTI_LICENSE_AGREEMENT_ACCEPTED"]
                master, slave = pty.openpty()
                try:
                    process = subprocess.Popen(
                        ["bash", str(self.launcher)], cwd=self.root, env=environment,
                        stdin=slave, stdout=slave, stderr=slave)
                    os.write(master, reply)
                    try:
                        self.assertEqual(process.wait(timeout=15), expected)
                    finally:
                        if process.poll() is None:
                            process.kill()
                            process.wait(timeout=5)
                    self.assertEqual(any(call[0] == "build" for call in self.calls()),
                                     expected == 0)
                    self.assertEqual(any(call[0] == "run" for call in self.calls()),
                                     expected == 0)
                finally:
                    os.close(master)
                    os.close(slave)

    def test_missing_docker_has_an_actionable_error(self):
        result = subprocess.run(
            ["/bin/bash", str(self.launcher)], cwd=self.root,
            env=dict(self.env, PATH=""), text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 1)
        self.assertIn("Docker is required", result.stderr)

    def test_workspace_metadata_is_forwarded_without_publishing_setup_ports(self):
        self.build_once()
        result = self.run_launcher("true")
        self.assertEqual(result.returncode, 0, result.stderr)
        arguments = self.calls()[-1]
        self.assertIn("GATEWAY_WORKSPACE=/gateway", arguments)
        self.assertIn(f"GATEWAY_HOST_ROOT={self.repo}", arguments)
        self.assertNotIn("--publish", arguments)
        self.assertEqual(arguments[arguments.index("--network") + 1], "host")

    def test_simulation_uses_host_network_and_preserves_saved_settings(self):
        self.build_once()
        result = self.run_launcher(
            "grpc-dds-gateway", "simulate", "--output", "build-grpc/equipment-demo",
            "--confirm-live-traffic", "--duration", "1200")
        self.assertEqual(result.returncode, 0, result.stderr)
        arguments = self.calls()[-1]
        self.assertEqual(arguments[arguments.index("--network") + 1], "host")
        self.assertNotIn("--publish", arguments)
        self.assertNotIn("--listen-address", arguments)
        self.assertIn("wildcard listeners", result.stdout)

    def test_local_run_publishes_only_host_loopback_and_overrides_listener(self):
        self.build_once()
        for output in ("build-grpc/customer", str(self.repo / "build-grpc/customer")):
            with self.subTest(output=output):
                result = self.run_launcher("--run", output, "--port", "05071")
                self.assertEqual(result.returncode, 0, result.stderr)
                arguments = self.calls()[-1]
                self.assertEqual(arguments[arguments.index("--publish") + 1], "127.0.0.1:5071:50051")
                self.assertEqual(arguments[-6:], [
                    "grpc-dds-gateway", "run", "--output", "/gateway/build-grpc/customer",
                    "--listen-address", "0.0.0.0:50051"])
                self.assertNotIn("--network", arguments)

    def test_invalid_local_run_options_fail_before_docker(self):
        for arguments in (
                ["--run"], ["--port"], ["--port", "50051"], ["--run", "adapter", "true"],
                ["--run", "adapter", "--shell"], ["--run", "adapter", "--port", "0"],
                ["--run", "adapter", "--port", "65536"], ["--run", "adapter", "--port", "-1"],
                ["--run", "adapter", "--port", "abc"], ["--run", "../outside"]):
            with self.subTest(arguments=arguments):
                result = self.run_launcher(*arguments)
                self.assertEqual(result.returncode, 1)
                self.assertFalse(self.log.exists())


if __name__ == "__main__":
    unittest.main()
