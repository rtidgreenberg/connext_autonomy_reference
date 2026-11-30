"""Opt-in live checks in a private DDS discovery partition and loopback listener."""
from __future__ import annotations

from contextlib import ExitStack
import importlib
import itertools
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET

from google.protobuf import descriptor_pb2, descriptor_pool, message_factory
from google.protobuf.json_format import MessageToDict, ParseDict

from .config import GatewayError
from .setup import MANIFEST, Progress, RUNTIME_DEFAULTS, RUNTIME_LIBRARY, _check_build, _stop


def _repeated(field) -> bool:
    return field.is_repeated if hasattr(field, "is_repeated") else field.label == field.LABEL_REPEATED


def _pool(output: Path):
    """Load the generated schema.pb binary descriptor into a Protobuf DescriptorPool."""
    pool = descriptor_pool.DescriptorPool()
    files = list(descriptor_pb2.FileDescriptorSet.FromString(
        (output / "schema.pb").read_bytes()).file)
    while files:
        remaining = []
        for file in files:
            try:
                pool.Add(file)
            except TypeError:
                remaining.append(file)
        if len(remaining) == len(files):
            raise GatewayError("Cannot load generated descriptor dependencies")
        files = remaining
    return pool


def _preflight(output: Path) -> tuple[dict, list[dict]]:
    """Verify build freshness and ensure Python bindings and example_service exist for live checks."""
    _check_build(output)
    manifest = json.loads((output / MANIFEST).read_text())
    model = manifest["model"]
    if not model["python"]:
        raise GatewayError("Demo requires gateway.python=true; regenerate and rebuild")
    pool = _pool(output)
    unsupported = []
    for method in model["methods"]:
        request = pool.FindMessageTypeByName(method["request"])
        response = pool.FindMessageTypeByName(method["response"])
        if method["kind"] == "unary" and not any(
                field.name in request.fields_by_name
                and field.type == request.fields_by_name[field.name].type
                and _repeated(field) == _repeated(request.fields_by_name[field.name])
                for field in response.fields):
            unsupported.append(method["name"] + ": diagnostic echo has no matching result fields")
    if unsupported:
        raise GatewayError("Unsupported demo cases:\n" + "\n".join(unsupported))
    for relative in ("dds/python/model.py", "grpc/python", "python/requests.json"):
        if not (output / relative).exists():
            raise GatewayError(f"Missing generated demo asset {relative}; regenerate and rebuild")
    if any(method["kind"] == "unary" for method in model["methods"]) \
            and not (output / "build/example_service").is_file():
        raise GatewayError("Missing diagnostic DDS-RPC service; rebuild the gateway")
    return model, json.loads((output / "python/requests.json").read_text())


def _qos(tree: ET.Element, participant_path: Path, tag: str) -> None:
    """Write isolated loopback-only participant XML and append IsolatedDemo QoS to gateway.xml."""
    root = ET.Element("dds")
    library = ET.SubElement(root, "qos_library", name="IsolatedDemoParticipants")
    profile = ET.SubElement(library, "qos_profile", name="LocalOnly", is_default_qos="true")
    participant = ET.SubElement(profile, "domain_participant_qos")
    transport = ET.SubElement(participant, "transport_builtin")
    ET.SubElement(transport, "mask").text = "UDPv4"
    values = ET.SubElement(ET.SubElement(participant, "property"), "value")
    for name, value in {
        "dds.domain_participant.domain_tag": tag,
        "dds.transport.UDPv4.builtin.parent.allow_interfaces": "127.0.0.1",
        "dds.transport.UDPv4.builtin.ignore_loopback_interface": "0",
    }.items():
        element = ET.SubElement(values, "element")
        ET.SubElement(element, "name").text = name
        ET.SubElement(element, "value").text = value
        ET.SubElement(element, "propagate").text = "true"
    discovery = ET.SubElement(participant, "discovery")
    peers = ET.SubElement(discovery, "initial_peers")
    ET.SubElement(peers, "element").text = "127.0.0.1"
    ET.SubElement(discovery, "multicast_receive_addresses")
    ET.indent(root)
    ET.ElementTree(root).write(participant_path, encoding="unicode")
    library = ET.SubElement(tree, "qos_library", name="IsolatedDemo")
    profile = ET.SubElement(library, "qos_profile", name="Reliable")
    for kind in ("datawriter_qos", "datareader_qos"):
        entity = ET.SubElement(profile, kind)
        ET.SubElement(ET.SubElement(entity, "reliability"), "kind").text = \
            "RELIABLE_RELIABILITY_QOS"
        ET.SubElement(ET.SubElement(entity, "durability"), "kind").text = \
            "TRANSIENT_LOCAL_DURABILITY_QOS"
        history = ET.SubElement(entity, "history")
        ET.SubElement(history, "kind").text = "KEEP_LAST_HISTORY_QOS"
        ET.SubElement(history, "depth").text = "8"


def _runtime(output: Path, root: Path, domain: int, address: str, tag: str) -> str:
    """Create temporary runtime XML for the isolated demo without modifying generated files."""
    source = ET.parse(output / "gateway.xml")
    library = source.find(f"./qos_library[@name='{RUNTIME_LIBRARY}']")
    profile = library.find("qos_profile") if library is not None else None
    if profile is None or not profile.get("name"):
        raise GatewayError("Generated runtime QoS profile is missing")
    tree = ET.Element("dds")
    tree.append(library)
    overrides = dict(RUNTIME_DEFAULTS, domain_id=str(domain), listen_address=address,
                     rpc_timeout_ms="4000", reader_qos="IsolatedDemo::Reliable",
                     writer_qos="IsolatedDemo::Reliable")
    for item in profile.findall("./domain_participant_qos/property/value/element"):
        item.find("value").text = overrides[item.findtext("name").removeprefix("gateway.")]
    _qos(tree, root / "participant.xml", tag)
    ET.indent(tree)
    ET.ElementTree(tree).write(root / "gateway.xml", encoding="unicode")
    return profile.attrib["name"]


def _ready(process: subprocess.Popen, path: Path, marker: str) -> None:
    """Poll a child process log until its readiness marker appears or the process exits."""
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if marker in path.read_text():
            return
        if process.poll() is not None:
            raise GatewayError(f"Demo process exited ({process.returncode}) before {marker}")
        time.sleep(0.05)
    raise GatewayError(f"Demo timed out waiting for {marker}")


def _receipt(reader, expected: dict, not_before: int) -> None:
    """Wait for a fresh DDS sample matching all expected field values."""
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        for sample in reader.take():
            if not sample.info.valid:
                continue
            timestamp = sample.info.source_timestamp
            if timestamp.sec * 1_000_000_000 + timestamp.nanosec < not_before:
                continue
            if all((list(getattr(sample.data, key)) if isinstance(value, list)
                    else bytes(getattr(sample.data, key)) if isinstance(value, bytes)
                    else getattr(sample.data, key)) == value for key, value in expected.items()):
                return
        time.sleep(0.02)
    raise GatewayError(f"No fresh matching DDS receipt; expected {expected!r}")


def demo(output: Path | str, *, progress: Progress | None = None) -> dict:
    """Verify every enabled operation without contacting configured production endpoints."""
    output = Path(output).resolve()
    try:
        model, _ = _preflight(output)
    except (OSError, KeyError, TypeError, ValueError) as error:
        raise GatewayError(f"Invalid generated demo assets: {error}") from error
    domain = 100 + secrets.randbelow(120)
    tag = "gateway-demo-" + uuid.uuid4().hex
    with socket.socket() as available:
        available.bind(("127.0.0.1", 0))
        address = f"127.0.0.1:{available.getsockname()[1]}"
    if progress:
        progress(f"Isolated demo: domain={domain}, tag={tag}, listener={address}")
    # Never place runtime overrides, logs or interpreter caches in generated/customer files.
    with tempfile.TemporaryDirectory(prefix="gateway-demo-") as directory:
        root = Path(directory)
        _runtime(output, root, domain, address, tag)
        environment = dict(os.environ, NDDS_QOS_PROFILES=str(root / "participant.xml"),
                           NDDS_DISCOVERY_PEERS="127.0.0.1", PYTHONDONTWRITEBYTECODE="1")
        environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1]) + os.pathsep + \
            environment.get("PYTHONPATH", "")
        environment["LD_LIBRARY_PATH"] = str(output / "build") + ":" + environment.get(
            "LD_LIBRARY_PATH", "")
        sdk = environment.get("NDDSHOME")
        arch = environment.get("CONNEXTDDS_ARCH")
        if sdk and arch:
            environment["LD_LIBRARY_PATH"] += ":" + str(Path(sdk) / "lib" / arch)
        logs = []
        with ExitStack() as stack:
            def start(arguments, label):
                path = root / (label + ".log")
                logs.append(path)
                stream = stack.enter_context(path.open("w"))
                process = subprocess.Popen(arguments, cwd=root, env=environment,
                                           stdout=stream, stderr=subprocess.STDOUT,
                                           start_new_session=True)
                stack.callback(_stop, process)
                return process, path
            try:
                gateway, log = start([
                    str(output / "build/grpc_dds_bridge"), "--config", str(root / "gateway.xml")], "gateway")
                _ready(gateway, log, "GATEWAY_READY")
                if any(method["kind"] == "unary" for method in model["methods"]):
                    service, log = start([str(output / "build/example_service"), str(domain)],
                                         "service")
                    _ready(service, log, "EXAMPLE_SERVICE_READY")
                worker, _ = start([
                    sys.executable, "-c", "from grpc_gateway.demo import _worker; _worker()",
                    str(output), str(root), str(domain), address], "client")
                try:
                    code = worker.wait(timeout=30 + 20 * len(model["methods"]))
                except subprocess.TimeoutExpired as error:
                    raise GatewayError("Demo client exceeded its bounded execution timeout") from error
                if code:
                    raise GatewayError(f"Demo client failed ({code})")
                checks = json.loads((root / "result.json").read_text())
                if gateway.poll() is not None:
                    raise GatewayError("Demo gateway exited during verification")
                if any(method["kind"] == "unary" for method in model["methods"]):
                    content = (root / "service.log").read_text()
                    for method in model["methods"]:
                        if method["kind"] == "unary" and \
                                "DDS_RPC_REQUEST " + method["name"] not in content:
                            raise GatewayError("No native DDS-RPC receipt: " + method["name"])
            except (OSError, ValueError, GatewayError) as error:
                details = "\n".join(f"--- {path.name} ---\n{path.read_text()[-16000:]}"
                                    for path in logs)
                raise GatewayError(f"Isolated demo failed: {error}\n{details}") from error
        result = {"output": str(output), "demo": True, "domain_id": domain,
                  "domain_tag": tag, "listen_address": address, "checks": checks}
        if progress:
            for check in checks:
                progress(f"PASS {check['method']} ({check['kind']}): {check['evidence']}")
        return result


def _worker() -> None:
    """Separate interpreter keeps generated imports and DDS defaults out of the caller."""
    import grpc
    import rti.connextdds as dds

    output, root = map(Path, sys.argv[1:3])
    domain, address = int(sys.argv[3]), sys.argv[4]
    sys.path[:0] = [str(output / "grpc/python"), str(output / "dds/python")]
    model = importlib.import_module("model").GatewayDds
    metadata = json.loads((output / MANIFEST).read_text())["model"]
    requests = {item["method"]: item["request"]
                for item in json.loads((output / "python/requests.json").read_text())}
    pool = _pool(output)
    qos = dds.QosProvider(str(root / "gateway.xml"))
    simulation = (json.loads((root / "simulation.json").read_text())
                  if len(sys.argv) > 5 and sys.argv[5] == "--simulate" else None)
    reader_profile = simulation["reader_qos"] if simulation else "IsolatedDemo::Reliable"
    writer_profile = simulation["writer_qos"] if simulation else "IsolatedDemo::Reliable"
    if simulation:
        def interrupted(_signum, _frame):
            raise KeyboardInterrupt
        signal.signal(signal.SIGTERM, interrupted)
    participant = dds.DomainParticipant(domain)
    checks = []
    started = time.monotonic()
    iterations = 0

    def message(name):
        return message_factory.GetMessageClass(pool.FindMessageTypeByName(name))

    def native_type(name):
        value = model
        for part in name.split("."):
            value = getattr(value, part)
        return value

    def payload(value):
        return {field.name: list(getattr(value, field.name))
                if _repeated(field) else getattr(value, field.name)
                for field in value.DESCRIPTOR.fields}

    def matched(entity, attribute):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if getattr(entity, attribute).current_count:
                return
            time.sleep(0.02)
        raise GatewayError("DDS discovery timed out: " + attribute)

    try:
        with grpc.insecure_channel(address) as channel:
            grpc.channel_ready_future(channel).result(timeout=8)
            methods = metadata["methods"]
            for index, method in enumerate(itertools.cycle(methods) if simulation else methods):
                if simulation and index and index % len(methods) == 0:
                    if time.monotonic() - started >= simulation["duration"]:
                        break
                    time.sleep(simulation["interval"])
                with ExitStack() as resources:
                    descriptor = pool.FindServiceByName(method["name"].rsplit(".", 1)[0])
                    module = descriptor.file.name[:-6].replace("/", ".") + "_pb2_grpc"
                    stub = getattr(importlib.import_module(module), descriptor.name + "Stub")(channel)
                    operation = getattr(stub, method["name"].rsplit(".", 1)[1])
                    request = ParseDict(requests[method["name"]], message(method["request"])())
                    if simulation:
                        for field in request.DESCRIPTOR.fields:
                            if not _repeated(field) and field.type in {
                                    field.TYPE_DOUBLE, field.TYPE_FLOAT, field.TYPE_INT32,
                                    field.TYPE_INT64, field.TYPE_UINT32, field.TYPE_UINT64,
                                    field.TYPE_SINT32, field.TYPE_SINT64, field.TYPE_FIXED32,
                                    field.TYPE_FIXED64, field.TYPE_SFIXED32, field.TYPE_SFIXED64}:
                                setattr(request, field.name, 1 + index // len(methods) % 100)
                    request_data = payload(request)
                    reader = writer = None
                    if method["input_topic"]:
                        topic = dds.Topic(participant, method["input_topic"],
                                          native_type(method["request"]))
                        reader = dds.DataReader(dds.Subscriber(participant), topic,
                                                qos.datareader_qos_from_profile(reader_profile))
                        resources.callback(reader.close)
                        matched(reader, "subscription_matched_status")
                    if method["output_topic"]:
                        topic = dds.Topic(participant, method["output_topic"],
                                          native_type(method["response"]))
                        writer = dds.DataWriter(dds.Publisher(participant), topic,
                                                qos.datawriter_qos_from_profile(writer_profile))
                        resources.callback(writer.close)
                    kind = method["kind"]
                    sent_after = time.time_ns()
                    if kind == "unary":
                        response = operation(request, timeout=12)
                        expected = message(method["response"])()
                        for field in expected.DESCRIPTOR.fields:
                            source = request.DESCRIPTOR.fields_by_name.get(field.name)
                            if source and source.type == field.type and \
                                    _repeated(source) == _repeated(field):
                                if _repeated(field):
                                    getattr(expected, field.name).extend(getattr(request, field.name))
                                else:
                                    setattr(expected, field.name, getattr(request, field.name))
                        if response.SerializeToString() != expected.SerializeToString():
                            raise GatewayError(f"Incorrect unary result: {response}; expected {expected}")
                        evidence = "exact unary values and native DDS-RPC receipt"
                        values = MessageToDict(response, preserving_proto_field_name=True)
                    elif kind == "client_stream":
                        response = operation(iter([request]), timeout=12)
                        _receipt(reader, request_data, sent_after)
                        evidence, values = "actual DDS receipt of all request fields", request_data
                    else:
                        call = operation(iter([request]) if kind == "bidi" else request, timeout=15)
                        resources.callback(call.cancel)
                        if reader:
                            _receipt(reader, request_data, sent_after)
                        matched(writer, "publication_matched_status")
                        response = message(method["response"])()
                        # Use nondefault values for every response field.
                        from .setup import _sample
                        proto = descriptor_pb2.DescriptorProto()
                        response.DESCRIPTOR.CopyToProto(proto)
                        response = ParseDict(_sample(proto, 1), response)
                        if simulation:
                            for field in response.DESCRIPTOR.fields:
                                if not _repeated(field) and field.name in request.DESCRIPTOR.fields_by_name \
                                        and field.type == request.DESCRIPTOR.fields_by_name[field.name].type:
                                    setattr(response, field.name, getattr(request, field.name))
                        if method["filter_field"]:
                            key = method["filter_field"]
                            setattr(response, key, getattr(request, key))
                            wrong = native_type(method["response"])(**payload(response))
                            current = getattr(response, key)
                            different = (not current if isinstance(current, bool) else
                                         "x" if isinstance(current, str) and current != "x" else
                                         "y" if isinstance(current, str) else current + 1)
                            setattr(wrong, key, different)
                            writer.write(wrong)
                        writer.write(native_type(method["response"])(**payload(response)))
                        actual = next(call)
                        if actual.SerializeToString() != response.SerializeToString():
                            raise GatewayError(f"Incorrect streamed response: {actual}; expected {response}")
                        evidence = ("actual DDS request receipt and " if reader else "") + \
                            "exact DDS-to-gRPC response values" + \
                            (" and rejected nonmatching filter value" if method["filter_field"] else "")
                        values = MessageToDict(actual, preserving_proto_field_name=True)
                    if simulation:
                        checks = [check for check in checks if check["method"] != method["name"]]
                    checks.append({"method": method["name"], "kind": kind,
                                   "evidence": evidence,
                                   "values": values if kind != "client_stream" else
                                   MessageToDict(request, preserving_proto_field_name=True)})
                    iterations += 1
                    if simulation:
                        print(f"SIM_TRAFFIC round={1 + index // len(methods)} "
                              f"method={method['name']} kind={kind} "
                              f"values={json.dumps(checks[-1]['values'], sort_keys=True)}",
                              flush=True)
                    else:
                        print("PASS " + method["name"], flush=True)
    finally:
        participant.close()
    (root / "result.json").write_text(json.dumps(checks))
    if simulation:
        print(f"SIM_COMPLETE operations={iterations}", flush=True)
