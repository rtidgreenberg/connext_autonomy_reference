"""Gateway-owned setup operations; independent of external system generators."""
from __future__ import annotations

import copy
import base64
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping, Sequence

from google.protobuf import descriptor_pb2 as pb
from jinja2 import Environment, FileSystemLoader, StrictUndefined

from .config import Configuration, GatewayError, load, properties

Progress = Callable[[str], None]
F = pb.FieldDescriptorProto
TEMPLATES = Path(__file__).parent / "templates"
MANIFEST = "gateway_manifest.json"
RUNTIME_LIBRARY = "GrpcBridgeRuntime"
RUNTIME_DEFAULTS = {
    "listen_address": "127.0.0.1:50051", "domain_id": "0",
    "rpc_timeout_ms": "5000", "max_calls": "32",
    "reader_qos": "BuiltinQosLib::Generic.KeepLastReliable.TransientLocal",
    "writer_qos": "BuiltinQosLib::Generic.KeepLastReliable.TransientLocal",
}
SCALARS = {
    F.TYPE_DOUBLE: "double", F.TYPE_FLOAT: "float", F.TYPE_INT64: "int64_t",
    F.TYPE_UINT64: "uint64_t", F.TYPE_INT32: "int32_t",
    F.TYPE_FIXED64: "uint64_t", F.TYPE_FIXED32: "uint32_t", F.TYPE_BOOL: "bool",
    F.TYPE_STRING: "std::string", F.TYPE_BYTES: "uint8_t",
    F.TYPE_UINT32: "uint32_t", F.TYPE_SFIXED32: "int32_t",
    F.TYPE_SFIXED64: "int64_t", F.TYPE_SINT32: "int32_t",
    F.TYPE_SINT64: "int64_t",
}
CPP_KEYWORDS = set(("class struct union namespace template typename operator default "
                    "delete new public private protected virtual static const return "
                    "switch case auto this try catch throw enum bool int long short "
                    "float double char void signed unsigned friend using import "
                    "requires concept co_await co_return co_yield factory module interface "
                    "attribute readonly component home eventtype valuetype supports "
                    "raises context in out inout oneway sequence string wchar wstring "
                    "octet any Object ValueBase truncatable custom local abstract "
                    "alignas alignof and and_eq asm bitand bitor break char16_t char32_t "
                    "compl const_cast constexpr continue decltype do dynamic_cast else "
                    "explicit export extern false for goto if inline mutable noexcept "
                    "not not_eq nullptr or or_eq register reinterpret_cast sizeof "
                    "static_assert static_cast thread_local true typedef typeid "
                    "volatile wchar_t while xor xor_eq").split())


def _tool(args: Sequence[str | Path], *, cwd: Path | None = None,
          progress: Progress | None = None) -> str:
    """Run an external build or code-generation command and raise GatewayError on failure."""
    command = [str(arg) for arg in args]
    if progress:
        progress("Running " + command[0])
    try:
        result = subprocess.run(command, cwd=cwd, check=True, text=True,
                                capture_output=True)
    except FileNotFoundError as error:
        raise GatewayError(f"Tool not found: {command[0]}. "
                           "Use the documented Connext 7.7 setup container.") from error
    except subprocess.CalledProcessError as error:
        raise GatewayError(f"{command[0]} failed ({error.returncode}):\n"
                           f"{error.stdout}\n{error.stderr}") from error
    if progress and result.stdout:
        progress(result.stdout.rstrip())
    return result.stdout


def _initialize_rti(progress: Progress | None = None) -> None:
    """Warm up rtiddsgen before protoc invokes protoc-gen-idl4."""
    # RTI's first-use launcher writes to stdout, corrupting protoc's plugin protocol.
    _tool(["rtiddsgen", "-version"], progress=progress)


def env_check() -> dict:
    """Check executable prerequisites; CMake verifies the SDK/development libraries."""
    tools = {name: shutil.which(name) for name in (
        "protoc", "grpc_cpp_plugin", "rtiddsgen", "cmake", "c++")}
    missing = [name for name, path in tools.items() if path is None]
    if missing:
        raise GatewayError("Missing prerequisites: " + ", ".join(missing) +
                           ". Use the Gateway setup container or activate the documented toolchain.")
    return {"tools": tools, "python": sys.version.split()[0],
            "minimum_connext_sdk": "7.7.0"}


@dataclass(frozen=True)
class Method:
    """One enabled gRPC method and its mapped DDS topic or request/reply service."""

    service: str
    name: str
    request: str
    response: str
    client_streaming: bool
    server_streaming: bool
    input_topic: str
    output_topic: str
    service_name: str
    filter_field: str

    @property
    def full_name(self) -> str:
        return f"{self.service}.{self.name}"

    @property
    def kind(self) -> str:
        return ("bidi" if self.server_streaming else "client_stream") if self.client_streaming \
            else ("server_stream" if self.server_streaming else "unary")

    @property
    def interface(self) -> str:
        return "GatewayRpc_" + self.service.replace(".", "_")


@dataclass
class Model:
    """Validated bridge model ready for C++/Python code generation."""

    config: Configuration
    files: list[pb.FileDescriptorProto]
    messages: dict[str, pb.DescriptorProto]
    methods: list[Method]
    sources: dict[str, Path]
    keys: dict[str, list[str]]
    string_bound: int
    sequence_bound: int
    python: bool
    descriptor: bytes

    def summary(self) -> dict:
        return {
            "configuration": self.config.name, "sources": sorted(self.sources),
            "methods": [
                {"name": method.full_name, "kind": method.kind,
                 "request": method.request, "response": method.response,
                 "input_topic": method.input_topic, "output_topic": method.output_topic,
                 "service_name": method.service_name, "filter_field": method.filter_field}
                for method in self.methods],
            "types": [{"name": name, "keys": self.keys.get(name, []),
                       "fields": [field.name for field in message.field]}
                      for name, message in sorted(self.messages.items())],
            "python": self.python,
        }


def _describe(config: Configuration) -> tuple[list[pb.FileDescriptorProto], bytes, dict[str, Path]]:
    """Run protoc to compile .proto inputs into a binary FileDescriptorSet and resolve imports."""
    sources = config.paths("source")
    if not sources or any(not item.is_file() for item in sources):
        raise GatewayError("Provide existing gateway.source.N Protobuf files")
    includes = list(dict.fromkeys(config.paths("import") + [item.parent for item in sources]))
    if any(not directory.is_dir() for directory in includes):
        raise GatewayError("Every gateway.import.N directory must exist")
    with tempfile.TemporaryDirectory(prefix="grpc-descriptors-") as directory:
        descriptor = Path(directory) / "schema.pb"
        _tool(["protoc", *[f"--proto_path={item}" for item in includes],
               "--include_imports", f"--descriptor_set_out={descriptor}", *sources])
        content = descriptor.read_bytes()
    result = pb.FileDescriptorSet.FromString(content)
    resolved: dict[str, Path] = {}
    for file in result.file:
        if file.name.startswith("google/protobuf/") or file.name.startswith("omg/dds/"):
            continue
        matches = {path.resolve() for directory in includes
                   if (path := directory / file.name).is_file()}
        if len(matches) != 1:
            raise GatewayError(f"Missing or ambiguous imported source: {file.name}")
        resolved[file.name] = matches.pop()
    return list(result.file), content, resolved


def inspect(config_path: Path | str, config_name: str | None = None,
            *, environment: Mapping[str, str] | None = None) -> dict:
    """Inspect .proto types and RPC methods referenced by an XML config without validating mappings."""
    config = load(config_path, config_name, environment)
    files, _, _ = _describe(config)
    return {
        "configuration": config.name,
        "types": {
            ".".join(filter(None, [file.package, message.name])): {
                "key_candidates": [field.name for field in message.field
                                   if field.type in SCALARS and field.type != F.TYPE_BYTES
                                   and field.label != F.LABEL_REPEATED],
                "fields": {field.name: {"type": F.Type.Name(field.type).removeprefix("TYPE_").lower(), "repeated":
                           field.label == F.LABEL_REPEATED} for field in message.field}}
            for file in files for message in file.message_type},
        "services": [
            {"name": ".".join(filter(None, [file.package, service.name])),
             "methods": [{"name": method.name, "request": method.input_type.lstrip("."),
                          "response": method.output_type.lstrip("."),
                          "client_streaming": method.client_streaming,
                          "server_streaming": method.server_streaming}
                         for method in service.method]}
            for file in files for service in file.service
        ],
    }


def configure(config_path: Path | str, updates: Mapping[str, str | None],
              config_name: str | None = None, *, save: bool = True,
              environment: Mapping[str, str] | None = None) -> dict:
    """Validate form/CLI edits before atomically replacing the selected XML."""
    config = load(config_path, config_name, environment)
    tree = ET.parse(config.path, parser=ET.XMLParser(
        target=ET.TreeBuilder(insert_comments=True)))
    service = next(item for item in tree.getroot().findall("routing_service")
                   if item.get("name") == config.name)
    connection = next(item for item in service.findall("./domain_route/connection")
                      if any(key.startswith("gateway.")
                             for key in properties(item.find("property"))))
    values = connection.find("./property/value")
    if values is None:
        raise GatewayError("Missing connection property collection")
    values.clear()
    entries = dict(config.properties)
    for key, value in updates.items():
        if not isinstance(key, str) or (value is not None and not isinstance(value, str)):
            raise GatewayError("Configuration updates require string names and string/null values")
        if value is None:
            entries.pop(key, None)
        else:
            entries[key] = value
    if entries == config.properties:
        return validate(config.path, config.name, environment=environment).summary()
    for key, value in sorted(entries.items()):
        if not isinstance(key, str) or not isinstance(value, str):
            raise GatewayError("Configuration updates must contain string names and values")
        item = ET.SubElement(values, "element")
        ET.SubElement(item, "name").text = key
        ET.SubElement(item, "value").text = value
    with tempfile.NamedTemporaryFile(dir=config.path.parent, suffix=".xml",
                                     prefix=".gateway-setup-", delete=False) as stream:
        staged = Path(stream.name)
    try:
        ET.indent(tree)
        tree.write(staged, encoding="unicode", xml_declaration=True)
        model = validate(staged, config.name, environment=environment)
        if save:
            staged.chmod(config.path.stat().st_mode & 0o777)
            staged.replace(config.path)
        return model.summary()
    finally:
        staged.unlink(missing_ok=True)


def validate(config_path: Path | str, config_name: str | None = None,
             *, environment: Mapping[str, str] | None = None) -> Model:
    """Validate the XML config, .proto subset rules, method mappings, keys, and QoS profiles."""
    config = load(config_path, config_name, environment)
    files, descriptor, sources = _describe(config)
    basenames = [path.stem for path in sources.values()]
    if len(set(basenames)) != len(basenames):
        raise GatewayError("Source .proto basenames must be unique for IDL generation")
    messages: dict[str, pb.DescriptorProto] = {}
    for file in files:
        if file.name not in sources:
            continue
        if file.syntax != "proto3":
            raise GatewayError(f"Only proto3 is currently supported: {file.name}")
        if file.enum_type:
            raise GatewayError(f"Top-level enums are not yet supported: {file.name}")
        option_owners = [file, *file.message_type, *file.service]
        for message in file.message_type:
            option_owners.extend(message.field)
        for service in file.service:
            option_owners.extend(service.method)
        for owner in option_owners:
            normalized = type(owner.options)()
            normalized.CopyFrom(owner.options)
            normalized.DiscardUnknownFields()
            if normalized.SerializeToString() != owner.options.SerializeToString():
                raise GatewayError(f"Custom Protobuf options are not yet supported: {file.name}. "
                                   "Configure DDS keys and bounds in XML.")
        for message in file.message_type:
            full = ".".join(filter(None, [file.package, message.name]))
            if not message.field:
                raise GatewayError(f"Empty user message {full}: use google.protobuf.Empty")
            if message.nested_type or message.enum_type or message.oneof_decl:
                raise GatewayError(f"Nested types, enums, oneof/presence are not yet supported: {full}")
            for field in message.field:
                if not re.fullmatch(r"[a-z][a-z0-9_]*", field.name):
                    raise GatewayError(f"Use lowercase snake_case field names: {full}.{field.name}")
                if field.type not in SCALARS:
                    raise GatewayError(f"Unsupported message/enum field: {full}.{field.name}. "
                                       "The initial supported model is flat scalar/sequence data.")
                if field.type == F.TYPE_BYTES and field.label == F.LABEL_REPEATED:
                    raise GatewayError(f"Repeated bytes are not yet supported: {full}.{field.name}")
            messages[full] = message
    messages["google.protobuf.Empty"] = pb.DescriptorProto(name="Empty")
    for name, message in messages.items():
        if name == "google.protobuf.Empty":
            continue
        for part in name.split(".") + [field.name for field in message.field]:
            if part in CPP_KEYWORDS or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", part):
                raise GatewayError(f"Unsupported generated C++ identifier: {part}")

    methods: list[Method] = []
    consumed = set()
    for file in files:
        for service in file.service:
            full_service = ".".join(filter(None, [file.package, service.name]))
            for method in service.method:
                full = full_service + "." + method.name
                base = "method." + full + "."
                enabled = config.value(base + "enabled", "false")
                if enabled not in {"true", "false"}:
                    raise GatewayError(f"{base}enabled must be true or false")
                for key in ("enabled", "input_topic", "output_topic", "service_name", "filter_field"):
                    consumed.add("gateway." + base + key)
                if enabled == "false":
                    continue
                if any(part in CPP_KEYWORDS for part in full.split(".")):
                    raise GatewayError(f"Unsupported C++ service/method identifier: {full}")
                request = method.input_type.lstrip(".")
                response = method.output_type.lstrip(".")
                if request not in messages or response not in messages:
                    raise GatewayError(f"Unsupported request or response type for {full}")
                mapping = Method(full_service, method.name, request, response,
                                 method.client_streaming, method.server_streaming,
                                 config.value(base + "input_topic", ""),
                                 config.value(base + "output_topic", ""),
                                 config.value(base + "service_name", ""),
                                 config.value(base + "filter_field", ""))
                for suffix, applicable in (
                        ("input_topic", mapping.client_streaming),
                        ("output_topic", mapping.server_streaming),
                        ("service_name", mapping.kind == "unary"),
                        ("filter_field", mapping.server_streaming)):
                    if not applicable and config.value(base + suffix, ""):
                        raise GatewayError(f"{base}{suffix} does not apply to {mapping.kind}")
                if mapping.kind == "unary" and not mapping.service_name:
                    raise GatewayError(f"Missing {base}service_name")
                if mapping.client_streaming and not mapping.input_topic:
                    raise GatewayError(f"Missing {base}input_topic")
                if mapping.server_streaming and not mapping.output_topic:
                    raise GatewayError(f"Missing {base}output_topic")
                if mapping.kind == "client_stream" and response != "google.protobuf.Empty":
                    raise GatewayError(f"{full}: client-stream final responses currently require "
                                       "google.protobuf.Empty; business-result completion is not inferred")
                if mapping.kind == "server_stream" and mapping.filter_field:
                    fields = messages[request].field
                    if len(fields) > 1 or (fields and mapping.filter_field != fields[0].name):
                        raise GatewayError(f"{full}: a filtered server-stream request must contain "
                                           "only its configured filter_field")
                if mapping.filter_field:
                    left = next((f for f in messages[request].field
                                 if f.name == mapping.filter_field), None)
                    right = next((f for f in messages[response].field
                                  if f.name == mapping.filter_field), None)
                    if left is None or right is None or left.type != right.type \
                            or left.label == F.LABEL_REPEATED or right.label == F.LABEL_REPEATED \
                            or left.type == F.TYPE_BYTES:
                        raise GatewayError(f"{full}: filter_field must identify matching scalar fields")
                methods.append(mapping)
    if not methods:
        raise GatewayError("Enable at least one gateway.method.<service>.<method>.enabled property")
    interfaces = {method.service: method.interface for method in methods}
    if len(set(interfaces.values())) != len(interfaces):
        raise GatewayError("Selected service names collide after conversion to DDS-RPC identifiers")

    keys: dict[str, list[str]] = {}
    for name, message in messages.items():
        key = f"gateway.type.{name}.keys"
        consumed.add(key)
        chosen = [item.strip() for item in config.value(
            key.removeprefix("gateway."), "").split(",") if item.strip()]
        if len(set(chosen)) != len(chosen):
            raise GatewayError(f"Duplicate key field for {name}")
        fields = {field.name: field for field in message.field}
        for field in chosen:
            if field not in fields or fields[field].label == F.LABEL_REPEATED \
                    or fields[field].type == F.TYPE_BYTES:
                raise GatewayError(f"Invalid scalar DDS key: {name}.{field}")
        keys[name] = chosen
    fixed = {"python", "orientation", "string_bound", "sequence_bound",
             "output_directory", *RUNTIME_DEFAULTS}
    for key in config.properties:
        if key in consumed or key.removeprefix("gateway.") in fixed \
                or re.fullmatch(r"gateway\.(source|import)\.\d+", key):
            continue
        raise GatewayError(f"Unknown gateway property or method/type mapping: {key}")
    if config.value("orientation", "server") != "server":
        raise GatewayError("Only gateway.orientation=server is currently implemented")
    python = config.value("python", "true")
    if python not in {"true", "false"}:
        raise GatewayError("gateway.python must be true or false")
    config.integer("domain_id", "0", 0, 232)
    config.integer("rpc_timeout_ms", "5000", 1, 1200000)
    config.integer("max_calls", "32", 1, 1024)
    if not config.value("listen_address", RUNTIME_DEFAULTS["listen_address"]):
        raise GatewayError("gateway.listen_address must not be empty")
    profiles = {f'{library.get("name")}::{profile.get("name")}'
                for library in config.qos for profile in library.findall("qos_profile")}
    for kind in ("reader_qos", "writer_qos"):
        profile = config.value(kind, RUNTIME_DEFAULTS[kind])
        if profile not in profiles and not profile.startswith(("BuiltinQosLib::", "BuiltinQosLibExp::")):
            raise GatewayError(f"Unknown {kind} profile: {profile}. Define it in the XML qos_library or use BuiltinQosLib.")
    topics: dict[str, str] = {}
    for method in methods:
        for topic, type_name in ((method.input_topic, method.request),
                                 (method.output_topic, method.response)):
            if not topic:
                continue
            if topic in topics and topics[topic] != type_name:
                raise GatewayError(f"Conflicting types for DDS topic {topic}")
            topics[topic] = type_name
    return Model(config, files, messages, methods, sources, keys,
                 config.integer("string_bound", "255", 1, 1048576),
                 config.integer("sequence_bound", "1024", 1, 1048576),
                 python == "true", descriptor)


def _dds(name: str) -> str:
    return "::GatewayDds::" + name.replace(".", "::")


def _proto(name: str) -> str:
    return "::" + name.replace(".", "::")


def _schema(model: Model, stage: Path, progress: Progress | None) -> None:
    """Convert .proto files to DDS XML/IDL, apply keys and bounds, and generate C++/Python DDS types."""
    _initialize_rti(progress)
    idl_dir = stage / "converter"
    idl_dir.mkdir()
    includes = list(dict.fromkeys(model.config.paths("import") +
                                  [item.parent for item in model.config.paths("source")]))
    home = os.environ.get("NDDSHOME")
    if not home:
        raise GatewayError("NDDSHOME is required; run inside the Connext 7.7 container")
    _tool(["protoc", *[f"--proto_path={path}" for path in includes],
           f"--plugin=protoc-gen-idl4={home}/bin/protoc-gen-idl4",
           f"--idl4_out={idl_dir}", *model.sources.values()], progress=progress)
    # Empty is a control message, not a Protobuf payload field in the supported subset.
    empty_include = idl_dir / "google/protobuf/empty.idl"
    empty_include.parent.mkdir(parents=True)
    empty_include.write_text(
        "module google { module protobuf { @mutable struct Empty { octet unused; }; }; };\n")
    xml_dir = stage / "converter_xml"
    xml_dir.mkdir()
    for idl in sorted(idl_dir.rglob("*.idl")):
        if idl == empty_include:
            continue
        _tool(["rtiddsgen", "-convertToXML", "-I", idl_dir, "-d", xml_dir, idl],
              progress=progress)
    root = ET.Element("dds", {
        "xmlns:xsi": "http://www.w3.org/2001/XMLSchema-instance",
        "xsi:noNamespaceSchemaLocation":
            "https://community.rti.com/schema/7.7.0/rti_dds_topic_types.xsd"})
    types = ET.SubElement(root, "types")
    outer = ET.SubElement(types, "module", name="GatewayDds")

    def merge(parent: ET.Element, element: ET.Element) -> None:
        if element.tag in {"forward_dcl", "include"}:
            return
        match = next((item for item in parent
                      if item.tag == element.tag and item.get("name") == element.get("name")), None)
        if element.tag == "module":
            target = match if match is not None else ET.SubElement(
                parent, "module", dict(element.attrib))
            for child in element:
                merge(target, child)
        elif match is None:
            parent.append(copy.deepcopy(element))
        elif ET.tostring(match) != ET.tostring(element):
            raise GatewayError(f"Conflicting generated DDS definition: {element.get('name')}")

    for xml in sorted(xml_dir.glob("*.xml")):
        for element in ET.parse(xml).getroot().findall("./types/*"):
            merge(outer, element)
    google = ET.SubElement(outer, "module", name="google")
    protobuf = ET.SubElement(google, "module", name="protobuf")
    empty = ET.SubElement(protobuf, "struct", name="Empty", extensibility="mutable")
    ET.SubElement(empty, "member", name="unused", type="byte")

    def annotate(element: ET.Element, scope: list[str]) -> None:
        for child in element:
            if child.tag == "module":
                annotate(child, [*scope, child.attrib["name"]])
            elif child.tag == "struct":
                full = ".".join([*scope, child.attrib["name"]])
                for member in child.findall("member"):
                    member.attrib.pop("key", None)
                    if member.get("name") in model.keys.get(full, []):
                        member.set("key", "true")
                    if "stringMaxLength" in member.attrib:
                        member.set("stringMaxLength", str(model.string_bound))
                    if "sequenceMaxLength" in member.attrib:
                        member.set("sequenceMaxLength", str(model.sequence_bound))
    annotate(outer, [])
    assets = stage / "dds"
    assets.mkdir()
    ET.indent(root)
    ET.ElementTree(root).write(assets / "model.xml", encoding="unicode")
    _tool(["rtiddsgen", "-convertToIdl", "-inputXml", assets / "model.xml",
           "-d", assets], progress=progress)
    rpc = ['#include "model.idl"']
    for service in sorted({method.service for method in model.methods if method.kind == "unary"}):
        methods = [method for method in model.methods
                   if method.service == service and method.kind == "unary"]
        # Unscoped interfaces preserve RPC wire names across the C++ and Python mappings.
        rpc.append(f'@service("DDS") interface {methods[0].interface} {{')
        for method in methods:
            rpc.append(f"        {_dds(method.response)} {method.name}(in {_dds(method.request)} input);")
        rpc.append("    };")
    (assets / "gateway_services.idl").write_text("\n".join(rpc) + "\n")
    for output, language in (("cxx", "C++11"), ("python", "Python")):
        if language == "Python" and not model.python:
            continue
        directory = assets / output
        directory.mkdir()
        native_sources = [assets / "model.idl"]
        if any(method.kind == "unary" for method in model.methods):
            native_sources.append(assets / "gateway_services.idl")
        for source in native_sources:
            _tool(["rtiddsgen", "-language", language, "-I", assets, "-d", directory, source],
                  progress=progress)


def _runtime_xml(model: Model) -> str:
    root = ET.Element("dds")
    if model.config.defaults:
        variables = ET.SubElement(ET.SubElement(root, "configuration_variables"), "value")
        for name, value in model.config.defaults.items():
            item = ET.SubElement(variables, "element")
            ET.SubElement(item, "name").text = name
            ET.SubElement(item, "value").text = value
    if any(qos.get("name") == RUNTIME_LIBRARY for qos in model.config.qos):
        raise GatewayError(f"QoS library {RUNTIME_LIBRARY} is reserved for bridge settings")
    library = ET.SubElement(root, "qos_library", name=RUNTIME_LIBRARY)
    profile = ET.SubElement(library, "qos_profile", name=model.config.name)
    participant = ET.SubElement(profile, "domain_participant_qos")
    properties = ET.SubElement(ET.SubElement(participant, "property"), "value")
    for name, default in RUNTIME_DEFAULTS.items():
        item = ET.SubElement(properties, "element")
        ET.SubElement(item, "name").text = "gateway." + name
        ET.SubElement(item, "value").text = model.config.raw(name, default)
        ET.SubElement(item, "propagate").text = "false"
    for qos in model.config.qos:
        root.append(copy.deepcopy(qos))
    ET.indent(root)
    return ET.tostring(root, encoding="unicode") + "\n"


def _hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _owned_path(root: Path, relative: str) -> Path:
    path = (root / relative).resolve()
    if path == root or not path.is_relative_to(root):
        raise GatewayError(f"Unsafe manifest/output path: {relative}")
    return path


def _sample(message: pb.DescriptorProto, string_bound: int) -> dict:
    """JSON-format values chosen to survive exact scalar round trips."""
    result = {}
    for field in message.field:
        if field.type == F.TYPE_STRING:
            value = "demo"[:string_bound]
        elif field.type == F.TYPE_BYTES:
            value = base64.b64encode(b"\x17").decode("ascii")
        elif field.type == F.TYPE_BOOL:
            value = True
        elif field.type in {F.TYPE_FLOAT, F.TYPE_DOUBLE}:
            value = 1.25
        elif field.type in {F.TYPE_INT32, F.TYPE_INT64, F.TYPE_SINT32,
                            F.TYPE_SINT64, F.TYPE_SFIXED32, F.TYPE_SFIXED64}:
            value = -17
        else:
            value = 17
        result[field.name] = [value] if field.label == F.LABEL_REPEATED else value
    return result


def _python_bindings(model: Model, stage: Path, progress: Progress | None) -> None:
    try:
        import grpc_tools
    except ImportError as error:
        raise GatewayError("Generating Python gRPC bindings requires grpcio-tools. "
                           "Use the setup container or reinstall grpc-dds-gateway "
                           "with its declared dependencies.") from error
    target = stage / "grpc/python"
    target.mkdir(parents=True)
    includes = Path(grpc_tools.__file__).parent / "_proto"
    _tool([sys.executable, "-m", "grpc_tools.protoc", f"-I{stage / 'proto'}",
           f"-I{includes}", f"--python_out={target}", f"--grpc_python_out={target}",
           *[stage / "proto" / name for name in sorted(model.sources)]],
          progress=progress)
    samples = [{"method": method.full_name, "kind": method.kind,
                "request": _sample(model.messages[method.request], model.string_bound)}
               for method in model.methods]
    (stage / "python").mkdir(exist_ok=True)
    (stage / "python/requests.json").write_text(json.dumps(samples, indent=2) + "\n")


def generate(config_path: Path | str, output: Path | str,
             config_name: str | None = None, *,
             environment: Mapping[str, str] | None = None,
             progress: Progress | None = None) -> dict:
    """Generate the complete standalone C++ bridge project, runtime XML, and manifest."""
    model = validate(config_path, config_name, environment=environment)
    output = Path(output).resolve()
    if output == model.config.path.parent or output in model.config.path.parents:
        raise GatewayError("Output must be separate from customer source/configuration directories")
    previous: dict = {}
    if output.exists():
        if not (output / MANIFEST).is_file() and any(output.iterdir()):
            raise GatewayError(f"Refusing nonempty, unowned output directory: {output}")
        if (output / MANIFEST).exists():
            try:
                previous = json.loads((output / MANIFEST).read_text())
            except json.JSONDecodeError as error:
                raise GatewayError(f"Invalid output manifest: {error}") from error
            if not isinstance(previous, dict) or previous.get("format") != 1 \
                    or not isinstance(previous.get("files"), dict) \
                    or not all(isinstance(key, str) and isinstance(value, str)
                               for key, value in previous["files"].items()):
                raise GatewayError("Unrecognized output manifest")
            for relative, expected in previous["files"].items():
                path = _owned_path(output, relative)
                if not path.is_file() or _hash(path) != expected:
                    raise GatewayError(f"Generated file was modified or removed: {path}")
    with tempfile.TemporaryDirectory(prefix="grpc-gateway-") as temporary:
        stage = Path(temporary)
        _schema(model, stage, progress)
        for name, path in model.sources.items():
            target = _owned_path(stage / "proto", name)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
        _python_bindings(model, stage, progress)
        (stage / "schema.pb").write_bytes(model.descriptor)
        env = Environment(loader=FileSystemLoader(TEMPLATES), undefined=StrictUndefined,
                          autoescape=False, keep_trailing_newline=True)
        env.filters["cpp"] = lambda value: json.dumps(value, ensure_ascii=True)
        context = dict(model=model, methods=model.methods, dds=_dds, proto=_proto,
                       scalar=SCALARS, F=F,
                       services=sorted({m.service for m in model.methods}),
                       unary=[m for m in model.methods if m.kind == "unary"])
        context["runtime_defaults"] = {
            name: model.config.raw(name, value) for name, value in RUNTIME_DEFAULTS.items()}
        targets = {
            "gateway.cxx.j2": "src/gateway.cxx", "runtime.hpp.j2": "src/runtime.hpp",
            "CMakeLists.txt.j2": "CMakeLists.txt", "run.sh.j2": "run.sh",
            "subscriber.py.j2": "python/subscriber.py",
            "rpc_client.py.j2": "python/rpc_client.py",
            "example_service.cxx.j2": "src/example_service.cxx",
            "self_test.cxx.j2": "src/self_test.cxx",
            "README.md.j2": "README.md",
            "runtime_config.py.j2": "runtime_config.py",
        }
        for template, relative in targets.items():
            if relative.startswith("python/") and not model.python:
                continue
            if template in {"rpc_client.py.j2", "example_service.cxx.j2"} and not context["unary"]:
                continue
            target = stage / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(env.get_template(template).render(**context))
        (stage / "gateway.xml").write_text(_runtime_xml(model))
        (stage / "python" / "topics.json").parent.mkdir(exist_ok=True)
        (stage / "python" / "topics.json").write_text(json.dumps(
            [{"topic": topic, "type": name, "keys": model.keys.get(name, [])}
             for topic, name in sorted({
                 (m.input_topic, m.request) for m in model.methods if m.input_topic
             } | {(m.output_topic, m.response) for m in model.methods if m.output_topic})],
            indent=2) + "\n")
        generated = {str(path.relative_to(stage)): _hash(path) for path in stage.rglob("*")
                     if path.is_file() and not path.is_relative_to(stage / "converter")
                     and not path.is_relative_to(stage / "converter_xml")}
        for relative in generated:
            target = _owned_path(output, relative)
            if target.exists() and relative not in previous.get("files", {}):
                raise GatewayError(f"Refusing to overwrite an unowned file: {target}")
        manifest = {"format": 1, "configuration": model.config.name,
                    "model": model.summary(), "files": generated,
                    "inputs": {name: _hash(path) for name, path in model.sources.items()},
                    "tools": {"protoc": _tool(["protoc", "--version"]).strip(),
                              "rtiddsgen": _tool(["rtiddsgen", "-version"]).strip()}}
        output.mkdir(parents=True, exist_ok=True)
        for relative in previous.get("files", {}).keys() - generated.keys():
            _owned_path(output, relative).unlink()
        for relative in generated:
            target = _owned_path(output, relative)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(stage / relative, target)
        _atomic_json(output / MANIFEST, manifest)
    return {"output": str(output), "configuration": model.config.name,
            "files": len(generated), "model": model.summary()}


def build(output: Path | str, *, jobs: int = 2,
          progress: Progress | None = None) -> dict:
    output = Path(output).resolve()
    if not (output / MANIFEST).is_file():
        raise GatewayError("Generate the gateway before building it")
    if not 1 <= jobs <= 64:
        raise GatewayError("jobs must be in [1, 64]")
    (output / "build/gateway_build.json").unlink(missing_ok=True)
    (output / "build/gateway_build.sha256").unlink(missing_ok=True)
    _tool(["cmake", "-S", output, "-B", output / "build",
           "-DCMAKE_BUILD_TYPE=Release"], progress=progress)
    _tool(["cmake", "--build", output / "build", "-j", str(jobs)], progress=progress)
    _atomic_json(output / "build/gateway_build.json", {
        "manifest": _hash(output / MANIFEST),
        "executable": _hash(output / "build/grpc_dds_bridge")})
    manifest = json.loads((output / MANIFEST).read_text())
    hashes = {**manifest["files"], MANIFEST: _hash(output / MANIFEST),
              "build/grpc_dds_bridge": _hash(output / "build/grpc_dds_bridge")}
    records = []
    for relative, digest in sorted(hashes.items()):
        escaped = relative.replace("\\", "\\\\").replace("\n", "\\n")
        records.append(("\\" if escaped != relative else "") + f"{digest}  {escaped}\n")
    (output / "build/gateway_build.sha256").write_text("".join(records))
    return {"output": str(output), "built": True}


def _stop(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        process.wait(timeout=5)
        return
    try:
        process.wait(timeout=12)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait(timeout=5)


def _foreground(output: Path, runtime: Path | None = None) -> int:
    command = ["bash", str(output / "run.sh")]
    if runtime is not None:
        command.append(str(runtime))
    process = subprocess.Popen(command, cwd=output, start_new_session=True)
    main_thread = threading.current_thread() is threading.main_thread()
    previous = None

    def terminate(signum, _frame):
        try:
            os.killpg(process.pid, signum)
        except ProcessLookupError:
            pass

    if main_thread:
        previous = signal.signal(signal.SIGTERM, terminate)
    try:
        return process.wait()
    finally:
        try:
            _stop(process)
        finally:
            if main_thread:
                signal.signal(signal.SIGTERM, previous)


def run(output: Path | str, *, listen_address: str | None = None) -> int:
    """Run the compiled bridge in the foreground, optionally overriding the gRPC listener address."""
    output = Path(output).resolve()
    if not (output / "build/grpc_dds_bridge").is_file():
        raise GatewayError("Build the gateway before running it")
    _check_build(output)
    if listen_address is None:
        return _foreground(output)
    if not listen_address.strip():
        raise GatewayError("Listener override must not be empty")
    with tempfile.TemporaryDirectory(prefix="gateway-run-") as directory:
        tree = ET.parse(output / "gateway.xml")
        for item in tree.findall(".//domain_participant_qos/property/value/element"):
            if item.findtext("name") == "gateway.listen_address":
                item.find("value").text = listen_address
                break
        else:
            raise GatewayError("Generated runtime QoS has no listener property")
        runtime = Path(directory) / "gateway.xml"
        tree.write(runtime, encoding="unicode", xml_declaration=True)
        return _foreground(output, runtime)


def test(output: Path | str, *, progress: Progress | None = None) -> dict:
    """Run the generated C++ conversion and bounds self-tests via ctest."""
    output = Path(output).resolve()
    if not (output / "build/gateway_self_test").is_file():
        raise GatewayError("Build the gateway before testing it")
    _check_build(output)
    _tool(["ctest", "--test-dir", output / "build", "--output-on-failure"],
          progress=progress)
    return {"output": str(output), "tested": True}


def demo(output: Path | str, *, progress: Progress | None = None) -> dict:
    """Run opt-in isolated live gRPC/DDS checks against the built generated model."""
    from .demo import demo as run_demo
    return run_demo(output, progress=progress)


def simulate(output: Path | str, *, duration: int = 1200, interval: float = 1.0,
             progress: Progress | None = None) -> dict:
    """Run continuous diagnostic traffic with saved deployment settings."""
    from .simulation import simulate as run_simulation
    return run_simulation(output, duration=duration, interval=interval, progress=progress)


def _atomic_json(path: Path, content: dict) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix="." + path.name + "-",
                                     delete=False, mode="w") as stream:
        staged = Path(stream.name)
        try:
            json.dump(content, stream, indent=2, sort_keys=True)
            stream.write("\n")
        except BaseException:
            staged.unlink(missing_ok=True)
            raise
    try:
        staged.replace(path)
    finally:
        staged.unlink(missing_ok=True)


def _check_build(output: Path) -> None:
    """Verify the compiled bridge and generated files still match their recorded SHA-256 hashes."""
    try:
        manifest_path = output / MANIFEST
        built = json.loads((output / "build/gateway_build.json").read_text())
        if built["manifest"] != _hash(manifest_path) or built["executable"] != _hash(
                output / "build/grpc_dds_bridge"):
            raise ValueError("generation or native executable changed")
        manifest = json.loads(manifest_path.read_text())
        for relative, expected in manifest["files"].items():
            if _hash(_owned_path(output, relative)) != expected:
                raise ValueError("generated file changed: " + relative)
    except (OSError, KeyError, TypeError, ValueError) as error:
        raise GatewayError(f"Gateway build is missing or stale; rebuild with "
                           f"grpc-dds-gateway build: {error}") from error
