"""Read, create, and validate the XML configuration file for the bridge.

The setup XML uses the standard RTI `<dds>` / `<routing_service>` layout as a
container for `gateway.*` properties and `$(NAME)` variables, without requiring
Routing Service itself at runtime.
"""

from __future__ import annotations

import os
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping


class GatewayError(ValueError):
    """Actionable configuration or tool failure."""


VARIABLE = re.compile(r"\$\(([A-Za-z_][A-Za-z0-9_]*)\)")
PREFIX = "gateway."


def create_config(path: Path | str, sources: list[str], imports: list[str],
                  name: str = "Gateway") -> None:
    """Create a new starter XML configuration file; never overwrites an existing file."""
    path = Path(path)
    if path.exists():
        raise GatewayError(f"Refusing to overwrite configuration: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    root = ET.Element("dds")
    variables = ET.SubElement(ET.SubElement(root, "configuration_variables"), "value")
    for key, value in (("DDS_DOMAIN_ID", "0"), ("GRPC_LISTEN_ADDRESS", "127.0.0.1:50051")):
        entry = ET.SubElement(variables, "element")
        ET.SubElement(entry, "name").text = key
        ET.SubElement(entry, "value").text = value
    library = ET.SubElement(root, "plugin_library", name="GatewayPlugins")
    plugin = ET.SubElement(library, "adapter_plugin", name="GeneratedGateway")
    ET.SubElement(plugin, "dll").text = "generated_gateway"
    ET.SubElement(plugin, "create_function").text = "GeneratedGateway_create_adapter_plugin"
    service = ET.SubElement(root, "routing_service", name=name)
    route = ET.SubElement(service, "domain_route", name="Gateway")
    connection = ET.SubElement(route, "connection", name="Gateway",
                               plugin_name="GatewayPlugins::GeneratedGateway")
    values = ET.SubElement(ET.SubElement(connection, "property"), "value")
    entries = {"gateway.domain_id": "$(DDS_DOMAIN_ID)",
               "gateway.listen_address": "$(GRPC_LISTEN_ADDRESS)",
               "gateway.python": "true", "gateway.string_bound": "255",
               "gateway.sequence_bound": "1024"}
    for prefix, paths in (("source", sources), ("import", imports)):
        for index, value in enumerate(paths):
            entries[f"gateway.{prefix}.{index}"] = value
    for key, value in entries.items():
        entry = ET.SubElement(values, "element")
        ET.SubElement(entry, "name").text = key
        ET.SubElement(entry, "value").text = value
    ET.indent(root)
    with path.open("x") as stream:
        ET.ElementTree(root).write(stream, encoding="unicode", xml_declaration=True)


@dataclass(frozen=True)
class Configuration:
    """In-memory view of one selected `<routing_service>` block in the setup XML."""

    path: Path
    name: str
    properties: dict[str, str]
    defaults: dict[str, str]
    environment: Mapping[str, str]
    qos: tuple[ET.Element, ...]

    def value(self, name: str, default: str | None = None) -> str:
        """Return a `gateway.<name>` setting with `$(VAR)` placeholders expanded."""
        raw = self.properties.get(PREFIX + name, default)
        if raw is None:
            raise GatewayError(f"Missing XML property: {PREFIX}{name}")
        return expand(raw, {**self.defaults, **self.environment})

    def raw(self, name: str, default: str) -> str:
        """Return the raw unexpanded `gateway.<name>` setting (keeping `$(VAR)` intact)."""
        return self.properties.get(PREFIX + name, default)

    def paths(self, prefix: str) -> list[Path]:
        """Resolve numbered path properties (e.g. `gateway.source.0`) relative to the XML file."""
        entries = [(key, value) for key, value in self.properties.items()
                   if key.startswith(PREFIX + prefix + ".")]
        paths = []
        for key, value in sorted(entries):
            if not key.removeprefix(PREFIX + prefix + ".").isdigit():
                raise GatewayError(f"Expected numbered property, got {key}")
            resolved = Path(expand(value, {**self.defaults, **self.environment}))
            paths.append((self.path.parent / resolved).resolve())
        return paths

    def integer(self, name: str, default: str, low: int, high: int) -> int:
        """Read a `gateway.<name>` setting as an integer and check that it is within [low, high]."""
        text = self.value(name, default)
        if not text.isdecimal() or not low <= int(text) <= high:
            raise GatewayError(f"{PREFIX}{name} must be an integer in [{low}, {high}]")
        return int(text)


def expand(text: str, values: Mapping[str, str]) -> str:
    """Substitute `$(NAME)` placeholders using defaults/environment, rejecting cycles or missing vars."""
    seen = {text}
    for _ in range(32):
        def substitute(match: re.Match[str]) -> str:
            name = match.group(1)
            if name not in values:
                raise GatewayError(f"Undefined configuration variable: {name}")
            return values[name]
        result = VARIABLE.sub(substitute, text)
        if result == text:
            if VARIABLE.search(result):
                raise GatewayError(f"Cyclic configuration variable: {text}")
            return result
        if result in seen:
            raise GatewayError(f"Cyclic configuration variable: {text}")
        seen.add(result)
        text = result
    raise GatewayError("Configuration variable expansion is too deeply nested")


def properties(parent: ET.Element | None) -> dict[str, str]:
    """Extract `<value><element><name>...</name><value>...</value></element></value>` pairs."""
    result: dict[str, str] = {}
    if parent is None:
        return result
    for element in parent.findall("./value/element"):
        name = (element.findtext("name") or "").strip()
        if not name or name in result:
            raise GatewayError(f"Missing or duplicate property name: {name!r}")
        result[name] = element.findtext("value") or ""
    return result


def load(path: Path | str, name: str | None = None,
         environment: Mapping[str, str] | None = None) -> Configuration:
    """Load and validate the selected `<routing_service>` configuration from an XML file."""
    path = Path(path).resolve()
    try:
        content = path.read_text()
        if "<!DOCTYPE" in content or "<!ENTITY" in content:
            raise GatewayError("XML DTDs/entities are not supported")
        root = ET.fromstring(content)
    except (OSError, ET.ParseError) as error:
        raise GatewayError(f"Cannot read gateway XML {path}: {error}") from error
    if root.tag != "dds":
        raise GatewayError("Expected a <dds> XML root without a default namespace")
    configs = root.findall("routing_service")
    selected = [item for item in configs if name is None or item.get("name") == name]
    if len(selected) != 1:
        raise GatewayError("Select exactly one routing_service using --config-name")
    connections = [item for item in selected[0].findall("./domain_route/connection")
                   if any(key.startswith(PREFIX)
                          for key in properties(item.find("property")))]
    if len(connections) != 1:
        raise GatewayError("Expected one gateway connection with gateway.* properties")
    defaults = properties(root.find("configuration_variables"))
    config = Configuration(path, selected[0].get("name") or "", properties(
        connections[0].find("property")), defaults,
        dict(os.environ if environment is None else environment),
        tuple(root.findall("qos_library")))
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", config.name):
        raise GatewayError("Configuration name must be an ASCII identifier")
    return config
