# Standalone gRPC / DDS Bridge

This folder contains the standalone gRPC-to-DDS bridge generator, simple XML
configuration, and guided setup wizard. It is separate from the
[native Routing Service adapter](../plugins/adapters/grpc) and is not part of the
main repository build.

## What this tool does

If you have an existing gRPC API defined in a `.proto` file, this tool lets
gRPC clients talk to RTI Connext DDS applications without you having to write
any C++ bridge code by hand.

You give it:
1. Your `.proto` file (which describes your gRPC services and messages).
2. A small XML configuration file (which maps each gRPC method to a DDS topic or
   request/reply service).

It automatically generates, compiles, and runs a standalone C++ bridge program
that translates between gRPC calls and DDS data. You do not need RTI Routing
Service to build or run this bridge.

> **Note:** This is an example/starter tool for local development and testing.
> Encrypted connections (TLS) and user authentication are not included.

## What is in this folder

- `grpc_gateway/cli.py`: The command-line tool and interactive setup wizard.
- `grpc_gateway/config.py`: Reads the XML configuration file and fills in any
  `$(NAME)` variables.
- `grpc_gateway/setup.py`: The core Python functions that inspect `.proto`
  files, check your settings, generate the C++ bridge project, compile it, and
  run it.
- `grpc_gateway/templates/`: The template files used to build each generated
  C++ bridge, its self-tests, and optional Python test helpers.
- `grpc_gateway/demo.py` and `simulation.py`: Built-in tools to run an isolated
  live test (`demo`) or continuous test traffic (`simulate`).
- `examples/grpc/`: Ready-to-use sample `.proto` files and XML configurations.
- `resource/docker/`: The Docker setup, launcher script (`run-gw-setup.sh`), and
  launcher tests.
- `test/`: Automated tests for configuration, validation, and code generation.

## How the four gRPC call patterns map to DDS

Every method in your `.proto` file falls into one of four patterns:

| gRPC Pattern | Plain-English Meaning | How It Works in DDS |
|---|---|---|
| **Request / Reply** *(unary)* | Client sends one request and waits for one reply. | Calls a named DDS request/reply service and returns its answer. |
| **Upload Stream** *(client streaming)* | Client sends a stream of messages and gets an empty "done" reply. | Writes each message to a DDS **input topic**. |
| **Watch Stream** *(server streaming)* | Client sends one request and receives a continuous stream of updates. | Reads from a DDS **output topic** (optionally filtered by one matching field, such as `device_id`) and streams updates back. |
| **Two-Way Stream** *(bidirectional)* | Client sends messages and receives updates at the same time. | Writes incoming messages to a DDS **input topic** and streams updates from a DDS **output topic** back to the client. |

## Quickstart using Docker (recommended)

You do not need Connext installed on your computer to try this. The Docker
launcher builds an Ubuntu 24.04 container with Connext 7.7.0, CMake, C++,
gRPC, Protobuf, and Python already set up.

**What you need:**
- Docker installed and running.
- Internet access the first time you build the container image.
- A valid RTI Connext license file (for example, `~/rti_license.dat`).

Run these commands from inside this `grpc bridge` folder:

```sh
export RTI_LICENSE_HOST_PATH="$HOME/rti_license.dat"
./resource/docker/run-gw-setup.sh
```

On the first run, the [launcher script](resource/docker/run-gw-setup.sh) asks
you to review the [RTI license terms](https://www.rti.com/terms) and type
`accepted` to build the `connext-grpc-bridge:7.7.0` Docker image. (For
automated scripts, you can set `RTI_LICENSE_AGREEMENT_ACCEPTED=accepted`.)

Once the container starts, the interactive setup wizard walks you through:
1. Choosing an existing XML configuration or starting from a `.proto` file.
2. Picking which gRPC services to enable.
3. Assigning DDS topics, service names, and optional filters for each method.
4. Picking key fields for DDS messages (fields that uniquely identify an item,
   like `device_id`, or leaving a message unkeyed).
5. Choosing the DDS domain ID (a number from 0 to 232 that keeps DDS systems
   separate) and the gRPC network address (for example, `127.0.0.1:50071`).
6. Saving the XML file, generating the C++ bridge, compiling it, and running
   self-tests.
7. Optionally running an isolated live demo or starting the bridge.

**Tip for Docker users:** Keep your `.proto` files, XML files, and generated
output folders inside this `grpc bridge` folder so your work is saved on your
computer after the container exits.

## Try the maritime CTD example

The [maritime CTD example](examples/grpc/maritime-demo/ctd.proto) includes a
ready-to-use [configuration file](examples/grpc/maritime-demo/gateway.xml)
with all four call patterns on DDS domain `175` and gRPC address
`127.0.0.1:50071`.

Each reading identifies a CTD sensor and reports seawater conductivity in
siemens per meter, temperature in degrees Celsius, and depth in meters below
the surface. For example, a shipboard client can upload readings from several
instruments, while a watch client selects updates for one `sensor_id`.

Inside the container (or after opening a shell with
`./resource/docker/run-gw-setup.sh --shell`), you can generate, build, test, and
run it with four commands:

```sh
grpc-dds-gateway generate --config examples/grpc/maritime-demo/gateway.xml \
    --output build-grpc/standalone-maritime
grpc-dds-gateway build --output build-grpc/standalone-maritime --jobs 3
grpc-dds-gateway test --output build-grpc/standalone-maritime
grpc-dds-gateway run --output build-grpc/standalone-maritime
```

You can also run an isolated live demo that automatically starts temporary test
programs and verifies all four methods end-to-end:

```sh
./resource/docker/run-gw-setup.sh grpc-dds-gateway demo \
    --output build-grpc/standalone-maritime
```

### Connecting a gRPC client from your host computer

Leave the bridge running and point your host gRPC client at `127.0.0.1:50071`.
On Linux the launcher uses the host network, so no port mapping is needed and
DDS discovery shares the host network. Press `Ctrl+C` to stop the bridge.

## Try the Telemetry example

The [telemetry configuration](examples/grpc/generated-telemetry/gateway.xml)
shows a `.proto` file that imports another `.proto` file. It defaults to DDS
domain `174` and gRPC address `127.0.0.1:50061`.

After generating and building it into `build-grpc/generated-telemetry`, you can
test it by hand from another shell in the running container:

```sh
# Start the sample DDS request/reply responder on domain 174
build-grpc/generated-telemetry/build/example_service 174

# Watch DDS samples arriving from the Upload stream
python build-grpc/generated-telemetry/python/subscriber.py \
    --topic FactoryMeasurements --domain 174 --count 2 --timeout 30

# Call the DDS request/reply service directly from Python
python build-grpc/generated-telemetry/python/rpc_client.py \
    --method plant.Telemetry.Echo --input '{"value": 314}' --domain 174
```

## Continuous test traffic (`simulate`)

If you want to watch continuous traffic flowing across your saved DDS domain,
topics, and services, you can run `simulate`:

```sh
./resource/docker/run-gw-setup.sh grpc-dds-gateway simulate \
    --output build-grpc/standalone-maritime --confirm-live-traffic --duration 1200
```

> **Warning:** Unlike `demo`, `simulate` sends real test messages onto your
> **saved** DDS domain and topics. Do not run it on a live production domain, and
> stop any real DDS request/reply service with the same name before starting.

## Using your own `.proto` files

### Native installation (without Docker)

If you already have RTI Connext 7.7.0+, CMake, a C++ compiler, gRPC, Protobuf,
and Python 3.10+ installed on your machine:

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install '.[interactive]'
grpc-dds-gateway env-check
```

### Creating a configuration from the command line

To create a starter XML file without the interactive wizard:

```sh
grpc-dds-gateway init --config customer/gateway.xml \
    --source protos/service.proto --import-path protos
```

Paths inside the XML file are always relative to the XML file's own folder, so
you can move the folder and its `.proto` files together without breaking paths.

### XML settings reference

Settings live in standard `<element><name>...</name><value>...</value></element>`
entries inside the XML file. The setup XML uses the Routing Service XML layout
only as a storage format for these settings; Routing Service itself is never
loaded.

| Setting | What It Controls |
|---|---|
| `gateway.source.0`, `.1`, ... | Input `.proto` files. |
| `gateway.import.0`, `.1`, ... | Folders searched when a `.proto` file imports another file. |
| `gateway.method.PACKAGE.Service.Method.enabled` | Set to `true` to turn on a method, or `false` to skip it. |
| Method `.service_name` | DDS service name (for Request / Reply methods). |
| Method `.input_topic` | DDS topic where incoming gRPC messages are written. |
| Method `.output_topic` | DDS topic read and streamed back to gRPC clients. |
| Method `.filter_field` | Optional single field name used to filter streamed updates (for example, `device_id`). |
| `gateway.type.PACKAGE.Message.keys` | Comma-separated list of key fields for a DDS message, or blank for unkeyed. |
| `gateway.string_bound` | Maximum string length in DDS (default: `255`). |
| `gateway.sequence_bound` | Maximum list or `bytes` length in DDS (default: `1024`). |
| `gateway.python` | Set to `true` to also generate Python helper scripts (default: `true`). |
| `gateway.output_directory` | Output folder remembered by the setup wizard. |
| `gateway.domain_id` | DDS domain number from `0` to `232` (default: `0`). |
| `gateway.listen_address` | Network address and port for gRPC clients (default: `127.0.0.1:50051`). |
| `gateway.rpc_timeout_ms` | How long to wait for a DDS reply in milliseconds, `1`–`1200000` (default: `5000`). |
| `gateway.max_calls` | Maximum number of simultaneous gRPC calls allowed (default: `32`). |
| `gateway.reader_qos`, `.writer_qos` | Named DDS quality-of-service profiles (default: `BuiltinQosLib::Generic.KeepLastReliable.TransientLocal`). |

You can use `$(VARIABLE_NAME)` placeholders in settings and define their defaults
in `<configuration_variables>`. Environment variables override those defaults.

If you change `.proto` files, enabled methods, topic/service names, keys, or
size bounds, regenerate and rebuild the bridge. The executable reads the
**generated runtime XML**, not the original setup XML. From the generated
maritime directory, choose one of these alternatives:

```sh
# Override a runtime value that references $(DDS_DOMAIN_ID).
bash run.sh -DDDS_DOMAIN_ID=176

# For literal runtime settings, copy the file, edit the copy, then launch it.
cp gateway.xml local-runtime.xml
# For example, change gateway.rpc_timeout_ms in local-runtime.xml.
bash run.sh local-runtime.xml
```

Leave the generated `gateway.xml` unchanged: the launcher checks its build
fingerprint. Neither alternative requires rebuilding.

## Running the compiled bridge directly

Once built, the generated folder has a `run.sh` helper and a native C++
executable (`build/grpc_dds_bridge`) with no Python dependency at runtime:

```sh
cd build-grpc/standalone-maritime
bash run.sh -DDDS_DOMAIN_ID=175 -DGRPC_LISTEN_ADDRESS=127.0.0.1:50071
```

You can also run the executable directly:

```sh
./build/grpc_dds_bridge --config gateway.xml \
    --profile GrpcBridgeRuntime::Gateway -DDDS_DOMAIN_ID=175
```

Command-line `-DNAME=value` flags override environment variables, which override
the defaults in XML.

## What `.proto` features are supported

- **Supported:** `proto3` syntax, top-level messages with simple fields
  (numbers, booleans, strings, `bytes`), and `repeated` lists of numbers,
  booleans, or strings.
- **Not supported yet:** nested messages, `enum`, `oneof`, `map`, `repeated
  bytes`, custom `.proto` options, or non-empty replies for client-streaming
  methods (client-streaming methods must return `google.protobuf.Empty`).
- **Naming:** message field names must be lowercase `snake_case`, and names
  cannot collide with C++ or IDL reserved words.
- **Filtering rules:** when `.filter_field` is set on a stream, DDS filters the
  data using that field's value. String filter values cannot contain apostrophes
  (`'`) or NUL characters, and floating-point filter values must be finite
  numbers.

## Python API

If you want to automate bridge creation from your own Python script instead of
using the CLI, `grpc_gateway` exports:

`env_check`, `create_config`, `inspect`, `configure`, `validate`, `generate`,
`build`, `test`, `demo`, `simulate`, and `run`.

## Advanced networking: publish only the gRPC port

If you want a host gRPC client to reach the bridge **without sharing the host
network for DDS discovery**, stop the running bridge and run this from the
bridge folder on the host:

```sh
./resource/docker/run-gw-setup.sh --run build-grpc/standalone-maritime --port 50071
```

Docker publishes `127.0.0.1:50071` on the host. This mode does not configure
external DDS discovery or start a DDS responder. If the bridge reports ready
but the host connection resets, check Docker's localhost port publishing.
The launcher does not switch to host networking automatically.

## Automated tests

Run the configuration and code-generation tests inside the container:

```sh
env -u GATEWAY_WORKSPACE -u GATEWAY_HOST_ROOT GATEWAY_CODEGEN_TESTS=1 \
    python -m unittest discover -s test -p 'test_*.py' -v
```

Run the Docker launcher tests on your host computer (only Python 3 is required):

```sh
python3 -m unittest discover -s resource/docker -p 'test_run_gw_setup.py' -v
```
