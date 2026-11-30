from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shlex
import sys
import tempfile
import xml.etree.ElementTree as ET

from . import setup as workflow
from .config import GatewayError, create_config, expand, load


def _interactive():
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise GatewayError("Guided setup requires a terminal. Use init/inspect and XML configuration in CI.")
    try:
        import questionary
    except ImportError as error:
        raise GatewayError("Install grpc-dds-gateway[interactive] for guided setup") from error

    return questionary


def _answer(value):
    if value is None:
        raise GatewayError("Setup cancelled.")
    return value


def _required(value: str) -> bool | str:
    return bool(value.strip()) or "Enter a nonempty value."


def _integer(value: str, minimum: int, maximum: int) -> bool | str:
    return (value.isascii() and value.isdecimal() and len(value) <= len(str(maximum))
            and minimum <= int(value) <= maximum
            or f"Enter an integer from {minimum} through {maximum}.")


def _workspace_path(value: str) -> Path:
    path = Path(value).expanduser()
    workspace = os.environ.get("GATEWAY_WORKSPACE")
    host_root = os.environ.get("GATEWAY_HOST_ROOT")
    if workspace and host_root and path.is_absolute() and path.is_relative_to(Path(host_root)):
        path = Path(workspace) / path.relative_to(Path(host_root))
    return path.resolve()


def _source_file(value: str) -> bool | str:
    path = _workspace_path(value)
    return (path.is_file() and path.suffix == ".proto"
            and _persistent_path(value) or "Select an existing .proto file in the persistent workspace.")


def _persistent_path(value: str) -> bool | str:
    workspace = os.environ.get("GATEWAY_WORKSPACE")
    if workspace and not _workspace_path(value).is_relative_to(Path(workspace).resolve()):
        return f"Choose a path under {workspace}; other container files are deleted on exit."
    return True


def _configuration_path(value: str) -> bool | str:
    if _required(value) is not True:
        return "Choose a configuration file."
    if _workspace_path(value).exists():
        return "This file exists. Open the existing configuration instead."
    return _persistent_path(value)


def _output_directory(value: str, config: Path) -> bool | str:
    if _required(value) is not True:
        return "Choose an output directory."
    persistent = _persistent_path(value)
    if persistent is not True:
        return persistent
    output = _workspace_path(value)
    if output.exists() and not output.is_dir():
        return "The output path is an existing file."
    if output == config.parent or output in config.parents:
        return "Choose an output directory separate from the configuration directory and its parents."
    return True


def _command(arguments: list[str]) -> str:
    workspace = os.environ.get("GATEWAY_WORKSPACE")
    host_root = os.environ.get("GATEWAY_HOST_ROOT")
    if workspace and host_root:
        arguments = [
            str(Path(value).relative_to(workspace)) if Path(value).is_absolute()
            and Path(value).is_relative_to(workspace) else value for value in arguments]
        arguments.insert(0, str(Path(host_root) / "resource/docker/run-gw-setup.sh"))
    return shlex.join(arguments)


def _shape(method: dict) -> str:
    if method["client_streaming"] and method["server_streaming"]:
        return "bidirectional stream"
    if method["client_streaming"]:
        return "gRPC stream -> DDS"
    if method["server_streaming"]:
        return "DDS -> gRPC stream"
    return "DDS request/reply"


def _step(title: str, description: str) -> None:
    print(f"\n{title}\n{description}")


def _select_filter(questionary, label: str, candidates: list[str], current: str) -> str:
    choices = ["", *candidates]
    if current not in choices:
        current = ""
    print("Type a choice number and press Enter (this is not a checkbox).")
    for number, field in enumerate(choices, 1):
        print(f"  {number}. {field or 'No filter (accept all)'}")
    selected = _answer(questionary.text(
        label, default=str(choices.index(current) + 1),
        validate=lambda value: _integer(value, 1, len(choices))).ask())
    field = choices[int(selected) - 1]
    print(f"Selected DDS subscription filter: {field or 'No filter (accept all)'}")
    return field


def setup(path: Path | None, config_name: str | None, *, output: Path | None = None) -> dict:
    questionary = _interactive()
    if output is not None:
        output = _workspace_path(str(output))
    print("\ngRPC <-> DDS Gateway Setup")
    print("Create a gateway connecting gRPC clients and DDS applications from your Protobuf schema.")
    print("Choose services, confirm DDS mappings, then generate, build and test the gateway.")
    print("Live demos and starting the gateway are optional and require your confirmation.\n")
    with tempfile.TemporaryDirectory(prefix="gateway-setup-") as temporary:
        source = None
        if path is None:
            _step("Configuration", "Start from a Protobuf schema, or reopen a saved gateway configuration.")
            action = _answer(questionary.select("Gateway configuration:", choices=[
                "Create from a Protobuf file", "Open an existing configuration"]).ask())
            if action == "Open an existing configuration":
                _step("Saved configuration", "Load the XML containing your saved DDS mappings and settings.")
                path = _workspace_path(_answer(questionary.path(
                    "Gateway XML file:", validate=lambda value: _workspace_path(value).is_file()
                    or "Select an existing XML configuration.").ask())).resolve()
            else:
                _step("Protobuf schema", "Choose the .proto file defining the services you want to bridge.")
                source = _workspace_path(_answer(questionary.path(
                    "Protobuf source file:", validate=_source_file).ask()))
                _step("Configuration file", "Choose where to save your mappings and settings for future runs.")
                path = _workspace_path(_answer(questionary.path(
                    "Save gateway XML as:", default=str(source.parent / "gateway.xml"),
                    validate=_configuration_path).ask()))
        else:
            path = _workspace_path(str(path))
        persistent = _persistent_path(str(path))
        if persistent is not True:
            raise GatewayError(str(persistent))
        working = path
        if not path.exists():
            if source is None:
                _step("Protobuf schema", "Choose the .proto file defining the services you want to bridge.")
                source = _workspace_path(_answer(questionary.path(
                    "Protobuf source file:", validate=_source_file).ask()))
            imports = [str(source.parent)]
            _step("Protobuf imports", "Add folders containing imported .proto files, if needed. "
                  "The schema's own folder is already included.")
            while _answer(questionary.confirm("Add another Protobuf import directory?",
                                              default=False).ask()):
                imports.append(str(_workspace_path(_answer(questionary.path(
                    "Import directory:", validate=lambda value: _workspace_path(value).is_dir()
                    and _persistent_path(value) or
                    "Select an existing directory in the persistent workspace.").ask()))))
            working = Path(temporary) / "gateway.xml"
            create_config(working, [str(source)], imports, config_name or "Gateway")
        else:
            config = load(path, config_name)
            saved_output = config.value("output_directory", "")
            if saved_output:
                try:
                    model = workflow.validate(path, config.name)
                except GatewayError as error:
                    print(f"Saved settings need editing: {error}")
                else:
                    chosen_output = output.resolve() if output is not None else (
                        path.parent / saved_output).resolve()
                    valid_output = _output_directory(str(chosen_output), path)
                    if valid_output is True:
                        print(f"\nGateway: {config.name}\nConfiguration: {path}"
                              f"\nOutput: {chosen_output}"
                              f"\nDDS domain: {config.value('domain_id', '0')}"
                              f"\ngRPC listener: {config.value('listen_address', '127.0.0.1:50051')}")
                        for method in model.methods:
                            print(f"  {method.full_name} ({method.kind})"
                                  f": service={method.service_name or '-'},"
                                  f" input={method.input_topic or '-'}, output={method.output_topic or '-'},"
                                  f" filter={method.filter_field or '-'}")
                        _step("Reuse or edit", "Keep your saved settings and skip configuration questions, "
                              "or edit the service mappings and gateway settings.")
                        if _answer(questionary.confirm(
                                "Use existing settings without editing?", default=True).ask()):
                            if chosen_output != (path.parent / saved_output).resolve():
                                workflow.configure(path, {"gateway.output_directory":
                                                   os.path.relpath(chosen_output, path.parent)}, config.name)
                            return {"configuration": str(path), "config_name": config.name,
                                    "output": str(chosen_output), "saved": True}
                    else:
                        print(f"Saved output needs editing: {valid_output}")
        result = _configure(working, path, config_name, output, questionary)
        if working != path:
            tree = ET.parse(working)
            for element in tree.findall(".//connection/property/value/element"):
                if element.findtext("name", "").startswith(("gateway.source.", "gateway.import.")):
                    element.find("value").text = os.path.relpath(
                        element.findtext("value"), path.parent)
            ET.indent(tree)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("x") as stream:
                tree.write(stream, encoding="unicode", xml_declaration=True)
        return result


def _configure(working: Path, path: Path, config_name: str | None,
               output: Path | None, questionary) -> dict:
    answer = _answer
    config = load(working, config_name)
    discovered = workflow.inspect(working, config.name)
    entries = dict(config.properties)

    def remember(key: str, value: str, default: str = "") -> None:
        entries[key] = (config.properties.get(key, value)
                        if value == config.value(key.removeprefix("gateway."), default) else value)

    methods = [(f'{service["name"]}.{method["name"]}', method)
               for service in discovered["services"] for method in service["methods"]]
    if not methods:
        raise GatewayError("No RPC methods found. Select a Protobuf service definition.")
    choices = [name for name, _ in methods]
    obsolete = [key for key in entries
                if (key.startswith("gateway.method.") and
                    key.removeprefix("gateway.method.").rsplit(".", 1)[0] not in choices)
                or (key.startswith("gateway.type.") and
                    key.removeprefix("gateway.type.").rsplit(".", 1)[0] not in discovered["types"])]
    if obsolete:
        _step("Schema changes", "These mappings refer to methods or types no longer in the schema. "
              "Confirm their removal before configuring replacements.")
        if not answer(questionary.confirm(
                "Remove mappings absent from the current schema: " + ", ".join(obsolete) + "?",
                default=True).ask()):
            raise GatewayError("Resolve obsolete mappings before continuing setup")
    for key in obsolete:
        del entries[key]
    unsupported = {name for name, method in methods
                   if method["client_streaming"] and not method["server_streaming"]
                   and method["response"] != "google.protobuf.Empty"}
    for name in sorted(unsupported):
        print(f"{name}: not available in guided setup; client-stream completion "
              "currently requires google.protobuf.Empty.")
    services = [service for service in discovered["services"]
                if any(service["name"] + "." + method["name"] not in unsupported
                       for method in service["methods"])]
    if not services:
        raise GatewayError("No supported RPC methods found. Client-stream completion "
                           "currently requires google.protobuf.Empty.")
    _step("Select services", "Choose which Protobuf services to bridge. "
          "All supported methods in each selected service will be enabled.")
    selected = answer(questionary.checkbox("Services to support:", choices=[
        questionary.Choice(service["name"], value=service["name"], checked=any(
            config.value(f'method.{service["name"]}.{method["name"]}.enabled', "false") == "true"
            for method in service["methods"] if service["name"] + "." + method["name"] not in unsupported))
        for service in services],
        validate=lambda values: bool(values) or "Select at least one service.").ask())
    if not selected:
        raise GatewayError("Select at least one service to support")
    configured_types = set()
    method_descriptions = {
        "DDS request/reply": "One gRPC request calls a DDS-RPC service and returns its correlated reply.",
        "gRPC stream -> DDS": "Each incoming gRPC message is written to DDS. "
        "The Empty final response confirms writes, not business completion.",
        "DDS -> gRPC stream": "One gRPC request opens a DDS reader; received samples stream back "
        "until the call is cancelled.",
        "bidirectional stream": "Incoming gRPC messages are written to DDS while an independent "
        "DDS reader streams responses back.",
    }
    for service in discovered["services"]:
        section = f'{service["name"]} Setup:'
        if service["name"] in selected:
            print(f"\n{section} configuring all supported methods")
        for method in service["methods"]:
            full = service["name"] + "." + method["name"]
            prefix = f"gateway.method.{full}."
            enabled = service["name"] in selected and full not in unsupported
            remember(prefix + "enabled", "true" if enabled else "false", "false")
            if not enabled:
                continue
            _step(f'{section} {method["name"]} ({_shape(method)})',
                  method_descriptions[_shape(method)])
            required = (["input_topic"] if method["client_streaming"] else []) + (
                ["output_topic"] if method["server_streaming"] else [])
            if not method["client_streaming"] and not method["server_streaming"]:
                required = ["service_name"]
            for key in ("input_topic", "output_topic", "service_name", "filter_field"):
                if key not in required and not (key == "filter_field" and method["server_streaming"]):
                    entries.pop(prefix + key, None)
            for key in required:
                suggestion = (service["name"].rsplit(".", 1)[-1] + "Service"
                              if key == "service_name" else method["name"] +
                              ("Requests" if key == "input_topic" else "Responses"))
                label = {
                    "service_name": "DDS-RPC service name (request/reply topics):",
                    "input_topic": "DDS topic receiving messages from gRPC",
                    "output_topic": "DDS topic supplying messages to gRPC",
                }[key]
                description = {
                    "service_name": "The DDS-RPC service name determines this method's request/reply topics.",
                    "input_topic": "The gateway writes incoming gRPC messages to this DDS topic.",
                    "output_topic": "The gateway reads this DDS topic and sends samples to the gRPC client.",
                }[key]
                print(f"{section} {description}")
                remember(prefix + key, answer(questionary.text(
                    f'{section} {method["name"]}: {label}', default=config.value(
                        f"method.{full}.{key}", suggestion), validate=_required).ask()), suggestion)
            if method["server_streaming"]:
                request = discovered["types"][method["request"]]
                response = discovered["types"][method["response"]]
                candidates = [field for field in request["key_candidates"]
                              if field in response["key_candidates"]
                              and request["fields"][field] == response["fields"][field]]
                if not method["client_streaming"] and len(request["fields"]) != 1:
                    candidates = []
                default_filter = config.value(f"method.{full}.filter_field", "")
                _step(f"{section} Subscription filter",
                      "No filter accepts all samples on the output topic. A selected field matches "
                      "its value from the gRPC request. " +
                      ("Later incoming messages update that value and are also written to DDS."
                       if method["client_streaming"] else
                       "Reopen the stream to change a configured filter value. "
                       "With no filter, request fields do not select samples."))
                selected_filter = _select_filter(questionary,
                    f'{section} {method["name"]}: DDS subscription filter field:',
                    candidates, default_filter)
                remember(prefix + "filter_field", selected_filter)
                if not selected_filter:
                    print(f'{section} {method["name"]}: no DDS subscription filter; '
                          "request fields do not select outgoing samples.")
            for key in ("request", "response"):
                name = method[key]
                if name == "google.protobuf.Empty" or name in configured_types:
                    continue
                configured_types.add(name)
                property_name = f"gateway.type.{name}.keys"
                candidates = discovered["types"][name]["key_candidates"]
                if not candidates:
                    print(f"{section} {name}: no eligible key fields; this type will be unkeyed.")
                    remember(property_name, "")
                    continue
                current = [value.strip() for value in config.value(
                    f"type.{name}.keys", "").split(",") if value.strip()]
                _step(f"{section} DDS instance keys",
                      "Keys identify a DDS instance, such as a device; they do not filter subscriptions. "
                      "Leave none selected for an unkeyed type. Shared types are configured once.")
                chosen = answer(questionary.checkbox(
                    f"{section} {name}: fields identifying a device/instance (none = unkeyed)", choices=[
                        questionary.Choice(field, checked=field in current)
                        for field in candidates]).ask())
                if chosen != current:
                    entries[property_name] = ",".join(chosen)
    for key, default, label, validator, description in (
            ("domain_id", "0", "DDS domain ID (0-232)", lambda value: _integer(value, 0, 232),
             "Use the same DDS domain as the applications this gateway should communicate with."),
            ("listen_address", "127.0.0.1:50051", "gRPC listen address", _required,
             "Choose the address and port for gRPC clients. A 127.0.0.1 listener accepts local connections only.")):
        _step("Gateway connection", description)
        name = "gateway." + key
        resolved = config.value(key, default)
        value = answer(questionary.text(label, default=resolved, validate=validator).ask())
        remember(name, value, default)
    _step("Advanced settings", "Optionally change DDS QoS profiles, data bounds and Python DDS helpers. "
          "Keep the defaults for a first run.")
    if answer(questionary.confirm("Configure advanced settings?", default=False).ask()):
        for key, default, description in (
                ("reader_qos", "BuiltinQosLib::Generic.KeepLastReliable.TransientLocal",
                 "DDS QoS profile used when receiving samples."),
                ("writer_qos", "BuiltinQosLib::Generic.KeepLastReliable.TransientLocal",
                 "DDS QoS profile used when writing samples."),
                ("string_bound", "255", "Maximum size of generated DDS strings."),
                ("sequence_bound", "1024", "Maximum number of elements in generated DDS sequences and byte fields.")):
            print(description)
            validator = (lambda value: _integer(value, 1, 1048576)
                         ) if key.endswith("_bound") else _required
            name = "gateway." + key
            remember(name, answer(questionary.text(
                key.replace("_", " ").capitalize(), default=config.value(key, default),
                validate=validator).ask()), default)
        print("Optional Python DDS helpers let you publish/receive samples and call DDS-RPC services.")
        remember("gateway.python", "true" if answer(questionary.confirm(
            "Generate Python DDS examples?", default=config.value(
                "python", "true") == "true").ask()) else "false", "true")
    saved_output = config.value("output_directory", "")
    suggested_output = (path.parent / saved_output).resolve() if saved_output else (
        Path.cwd() / "build-grpc" / path.parent.name).resolve()
    _step("Generated adapter output", "Choose where generated source, build files and test helpers "
          "will be saved. Keep this directory in your persistent workspace.")
    output = output.resolve() if output is not None else _workspace_path(answer(questionary.path(
        "Generated adapter output directory:", default=str(suggested_output),
        validate=lambda value: _output_directory(value, path)).ask()))
    output_validation = _output_directory(str(output), path)
    if output_validation is not True:
        raise GatewayError(str(output_validation))
    remember("gateway.output_directory", os.path.relpath(output, path.parent))
    updates: dict[str, str | None] = dict(entries)
    updates.update({key: None for key in config.properties if key not in entries})
    workflow.configure(working, updates, config.name, save=False)
    _step("Review and save", "Check the mappings and settings below. Saving writes the configuration; "
          "it does not build the adapter or start the gateway.")
    print(f"\nGateway: {config.name}\nConfiguration: {path}\nOutput: {output}")
    variables = {**config.defaults, **config.environment}
    print(f"DDS domain: {expand(entries['gateway.domain_id'], variables)}"
          f"\ngRPC listener: {expand(entries['gateway.listen_address'], variables)}")
    for name, method in methods:
        if name.rsplit(".", 1)[0] in selected and name not in unsupported:
            prefix = f"gateway.method.{name}."
            mappings = ", ".join(f"{key.removesuffix('_name')}={entries[prefix + key]}"
                                 for key in ("service_name", "input_topic", "output_topic", "filter_field")
                                 if entries.get(prefix + key))
            print(f"  {name} ({_shape(method)}): {mappings}")
    if not answer(questionary.confirm("Save this configuration?", default=True).ask()):
        raise GatewayError("Setup cancelled; original configuration retained")
    workflow.configure(working, updates, config.name)
    return {"configuration": str(path), "config_name": config.name,
            "output": str(output), "saved": True}


def _complete_setup(result: dict, jobs: int) -> bool:
    questionary = _interactive()
    config = Path(result["configuration"])
    output = Path(result["output"])
    commands = [
        ["grpc-dds-gateway", "generate", "--config", str(config),
         "--config-name", result["config_name"], "--output", str(output)],
        ["grpc-dds-gateway", "build", "--output", str(output), "--jobs", str(jobs)],
        ["grpc-dds-gateway", "test", "--output", str(output)],
    ]
    _step("Generate, build and test", "Generate the adapter, compile it and run local self-tests. "
          "This does not send live application traffic.")
    if not _answer(questionary.confirm(
            "Generate, build, and run self-tests?", default=True).ask()):
        print("\nResume commands:\n" + "\n".join(_command(command) for command in commands))
        return False
    operations = [
        lambda: workflow.generate(config, output, result["config_name"],
                                  progress=lambda text: print(text, file=sys.stderr)),
        lambda: workflow.build(output, jobs=jobs, progress=lambda text: print(text, file=sys.stderr)),
        lambda: workflow.test(output, progress=lambda text: print(text, file=sys.stderr)),
    ]
    for label, command, operation in zip(
            ("Validation/generation", "Compilation", "Self-tests"), commands, operations):
        print(f"\n{label}...", file=sys.stderr)
        try:
            operation()
        except (GatewayError, OSError) as error:
            raise GatewayError(
                f"{label} failed: {error}\nRetry command: {_command(command)}"
            ) from error
    result.update(built=True, tested=True)
    print(f"\nAdapter ready: {output}\nSelf-tests passed; no live application traffic was sent.")
    print("Live demo command: " + _command(
        ["grpc-dds-gateway", "demo", "--output", str(output)]))
    _step("Isolated live demo", "Optional: start temporary diagnostic peers and send test traffic "
          "over isolated local DDS connections. The demo cleans up its processes afterward.")
    if _answer(questionary.confirm(
            "Run an isolated live demo now? (starts diagnostic processes)", default=False).ask()):
        result["demo"] = workflow.demo(output, progress=lambda text: print(text, file=sys.stderr))
    print("Launch command (saved settings): " + _command(
        ["grpc-dds-gateway", "run", "--output", str(output)]))
    print("Continuous simulation command (saved DDS domain, 20 minutes): " + _command(
        ["grpc-dds-gateway", "simulate", "--output", str(output),
         "--confirm-live-traffic", "--duration", "1200"]))
    _step("Start configured gateway", "Optional: run the gateway with your saved DDS and gRPC settings. "
          "Your application peers must run separately. Press Ctrl+C to stop the gateway.")
    launch = _answer(questionary.confirm(
        "Start the gateway with your saved settings?", default=False).ask())
    if launch:
        _step("Continuous simulated traffic",
              "Optional: start diagnostic DDS peers and repeated gRPC traffic for 20 minutes "
              "on your SAVED DDS domain, topics and service names. This is not isolated: "
              "other applications can receive simulated samples. Stop real service "
              "implementations first. Progress prints verified traffic for each method. "
              "Ctrl+C stops the gateway and all diagnostic processes.")
        result["simulate"] = _answer(questionary.confirm(
            "Start continuous simulated traffic for 20 minutes on the saved DDS domain?",
            default=False).ask())
    return launch


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Protobuf-first gRPC / DDS gateway setup")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("env-check",
                        help="Check setup/build executable prerequisites").add_argument(
        "--json", action="store_true")
    for name in ("init", "setup", "inspect", "validate", "generate"):
        command = commands.add_parser(name)
        command.add_argument("--config", type=Path, required=name != "setup")
        command.add_argument("--config-name")
        command.add_argument("--json", action="store_true", help="Structured result on stdout")
        if name == "init":
            command.add_argument("--source", action="append", required=True)
            command.add_argument("--import-path", action="append", default=[])
        if name == "generate":
            command.add_argument("--output", type=Path, required=True)
        if name == "setup":
            command.add_argument("--output", type=Path)
            command.add_argument("--jobs", type=int, default=2)
    for name in ("build", "run", "test", "demo", "simulate"):
        command = commands.add_parser(name)
        command.add_argument("--output", type=Path, required=True)
        command.add_argument("--json", action="store_true")
        if name == "build":
            command.add_argument("--jobs", type=int, default=2)
        if name == "run":
            command.add_argument("--listen-address",
                                 help="Override the listener in a temporary runtime XML")
        if name == "simulate":
            command.add_argument("--duration", type=int, default=1200,
                                 help="Traffic duration in seconds (default: 1200)")
            command.add_argument("--interval", type=float, default=1.0,
                                 help="Pause between verified traffic rounds (default: 1)")
            command.add_argument("--confirm-live-traffic", action="store_true", required=True,
                                 help="Confirm diagnostic traffic on saved DDS domain/topics/services")
    args = parser.parse_args(argv)
    try:
        progress = lambda message: print(message, file=sys.stderr, flush=True)
        if args.command == "env-check":
            result = workflow.env_check()
        elif args.command == "init":
            create_config(args.config, args.source, args.import_path, args.config_name or "Gateway")
            result = {"configuration": str(args.config), "created": True}
        elif args.command == "setup":
            if not 1 <= args.jobs <= 64:
                raise GatewayError("jobs must be in [1, 64]")
            print("Checking the gateway setup environment...", file=sys.stderr)
            workflow.env_check()
            result = setup(args.config, args.config_name, output=args.output)
            if _complete_setup(result, args.jobs):
                if result.get("simulate"):
                    result["simulation"] = workflow.simulate(
                        Path(result["output"]), progress=progress)
                else:
                    return workflow.run(Path(result["output"]))
        elif args.command == "inspect":
            result = workflow.inspect(args.config, args.config_name)
        elif args.command == "validate":
            result = workflow.validate(args.config, args.config_name).summary()
        elif args.command == "generate":
            result = workflow.generate(args.config, args.output, args.config_name, progress=progress)
        elif args.command == "build":
            result = workflow.build(args.output, jobs=args.jobs, progress=progress)
        elif args.command == "test":
            result = workflow.test(args.output, progress=progress)
        elif args.command == "demo":
            result = workflow.demo(args.output, progress=progress)
        elif args.command == "simulate":
            result = workflow.simulate(args.output, duration=args.duration,
                                       interval=args.interval, progress=progress)
        else:
            return workflow.run(args.output, listen_address=args.listen_address)
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    except KeyboardInterrupt:
        print(json.dumps({"error": "Interrupted"}) if args.json else "Interrupted",
              file=sys.stderr)
        return 130
    except (GatewayError, OSError, json.JSONDecodeError) as error:
        if args.json:
            print(json.dumps({"error": str(error)}), file=sys.stderr)
        else:
            print(f"ERROR: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
