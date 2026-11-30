"""Opt-in continuous diagnostic traffic on the saved gateway DDS domain."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import json
import math
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

from .config import GatewayError
from .demo import _preflight, _ready
from .setup import Progress, RUNTIME_LIBRARY, _stop


@contextmanager
def _termination():
    previous = None
    main_thread = threading.current_thread() is threading.main_thread()
    def interrupt(_signum, _frame):
        raise KeyboardInterrupt
    if main_thread:
        previous = signal.signal(signal.SIGTERM, interrupt)
    try:
        yield
    finally:
        if main_thread:
            signal.signal(signal.SIGTERM, previous)


def _settings() -> None:
    """Resolve runtime `gateway.*` settings from generated gateway.xml via Connext QosProvider."""
    import rti.connextdds as dds

    output = Path(sys.argv[1])
    manifest = json.loads((output / "gateway_manifest.json").read_text())
    provider = dds.QosProvider(str(output / "gateway.xml"))
    qos = provider.participant_qos_from_profile(
        RUNTIME_LIBRARY + "::" + manifest["configuration"])
    settings = {name.removeprefix("gateway."): value
                for name, value in qos.property.get_all().items() if name.startswith("gateway.")}
    print(json.dumps(settings))


def simulate(output: Path | str, *, duration: int = 1200, interval: float = 1.0,
             progress: Progress | None = None) -> dict:
    """Start bridge and diagnostic peers on saved settings; stop all on exit."""
    if not 1 <= duration <= 86400:
        raise GatewayError("Simulation duration must be in [1, 86400] seconds")
    if not math.isfinite(interval) or not 0.1 <= interval <= 60:
        raise GatewayError("Simulation interval must be in [0.1, 60] seconds")
    output = Path(output).resolve()
    model, _ = _preflight(output)
    if not model["methods"]:
        raise GatewayError("Simulation requires at least one enabled method")
    environment = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1]) + os.pathsep + \
        environment.get("PYTHONPATH", "")
    try:
        settings_process = subprocess.run(
            [sys.executable, "-c", "from grpc_gateway.simulation import _settings; _settings()",
             str(output)], env=environment, capture_output=True, text=True, timeout=15)
    except subprocess.TimeoutExpired as error:
        raise GatewayError("Timed out resolving simulation runtime settings") from error
    if settings_process.returncode:
        raise GatewayError("Cannot load simulation runtime settings:\n" +
                           settings_process.stdout + settings_process.stderr)
    try:
        settings = json.loads(settings_process.stdout)
        domain = int(settings["domain_id"])
        address = settings["listen_address"]
        host, port = address.rsplit(":", 1)
        if not host or not 1 <= int(port) <= 65535:
            raise ValueError("Simulation requires a fixed listener port in [1, 65535]")
        if host == "0.0.0.0":
            address = "127.0.0.1:" + port
        elif host == "[::]":
            address = "[::1]:" + port
    except (KeyError, TypeError, ValueError) as error:
        raise GatewayError(f"Invalid simulation runtime settings: {error}") from error
    if progress:
        progress(f"SIM_START domain={domain} listener={settings['listen_address']} "
                 f"duration={duration}s interval={interval}s")
        progress("Diagnostic traffic uses your SAVED domain/topics/services. "
                 "Stop real service implementations first. Press Ctrl+C to stop all simulation processes.")
    with _termination(), tempfile.TemporaryDirectory(prefix="gateway-simulation-") as directory:
        root = Path(directory)
        shutil.copyfile(output / "gateway.xml", root / "gateway.xml")
        (root / "simulation.json").write_text(json.dumps(
            {**settings, "duration": duration, "interval": interval}))
        logs = []
        with ExitStack() as resources:
            def start(arguments, label):
                path = root / (label + ".log")
                logs.append(path)
                log = resources.enter_context(path.open("w"))
                process = subprocess.Popen(arguments, cwd=output, env=environment,
                                           stdout=log, stderr=subprocess.STDOUT,
                                           start_new_session=True)
                resources.callback(_stop, process)
                return process, path

            try:
                gateway, path = start([str(output / "build/grpc_dds_bridge")], "gateway")
                _ready(gateway, path, "GATEWAY_READY")
                if progress:
                    progress(path.read_text().strip())
                peers = [gateway]
                if any(method["kind"] == "unary" for method in model["methods"]):
                    service, path = start([str(output / "build/example_service"), str(domain)],
                                          "service")
                    _ready(service, path, "EXAMPLE_SERVICE_READY")
                    peers.append(service)
                worker, path = start([
                    sys.executable, "-c", "from grpc_gateway.demo import _worker; _worker()",
                    str(output), str(root), str(domain), address, "--simulate"], "traffic")
                deadline = time.monotonic() + duration + 90
                with path.open() as stream:
                    while True:
                        for line in stream:
                            if progress:
                                progress(line.rstrip())
                        code = worker.poll()
                        if code is not None:
                            for line in stream:
                                if progress:
                                    progress(line.rstrip())
                            if code:
                                raise GatewayError(f"Simulation traffic exited with code {code}")
                            break
                        if any(peer.poll() is not None for peer in peers):
                            raise GatewayError("Simulation gateway or DDS service exited unexpectedly")
                        if time.monotonic() >= deadline:
                            raise GatewayError("Simulation exceeded its bounded execution timeout")
                        time.sleep(0.1)
                checks = json.loads((root / "result.json").read_text())
                if {item["method"] for item in checks} != {
                        method["name"] for method in model["methods"]}:
                    raise GatewayError("Simulation did not verify every enabled method")
            except (GatewayError, OSError, ValueError) as error:
                details = "\n".join(f"--- {path.name} ---\n{path.read_text()[-12000:]}"
                                    for path in logs)
                raise GatewayError(f"Simulation failed: {error}\n{details}") from error
    return {"output": str(output), "simulated": True, "duration": duration,
            "domain_id": domain, "listen_address": address, "checks": checks}
