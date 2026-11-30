# Generate DDS IDL from Protobuf and bridge gRPC to Connext DDS

**Use your existing `.proto` schema instead of writing a second data model for DDS.**
RTI's `protoc-gen-idl4` plugin for the Protobuf compiler converts message
definitions to IDL. The bridge generator applies DDS keys and size bounds from
your XML configuration, then invokes RTI Code Generator (`rtiddsgen`) to generate
DDS language bindings. The standalone C++ bridge uses those types to connect
gRPC clients to DDS topics and services; it does not require RTI Routing Service.
The example uses plaintext gRPC without authentication: keep it on a trusted local system.

## Try the maritime CTD example

The [CTD sensor API](examples/grpc/maritime-demo/ctd.proto) reports seawater
conductivity (S/m), temperature (°C), and depth (m). Start with the isolated
demo: it supplies both the gRPC client and the DDS peers, so you don't need a
sensor or a running DDS application.

**On your Linux host**, you need Docker with Compose, internet access for the
first image build, and a valid Connext license. Review the
[RTI license terms](https://www.rti.com/terms). If your license isn't already
at `shared/rti_license.dat` in the repository, set `RTI_LICENSE_HOST_PATH` to
its absolute path. From the repository root, run the complete example:

```sh
./bridges/grpc-proto/resource/docker/run-gw-setup.sh --demo
```

Look for **four `PASS` lines**: echo, upload, watch, and bidirectional exchange.
This command generates, builds, tests, and runs the example in a disposable
container; it leaves no generated project to clean up. Use `--demo` for this
first run. The `run` command described below starts only the bridge, without peers.

### Walk through generation and keep the result

To see how Protobuf becomes DDS IDL or keep the bridge for your own client,
run the same steps interactively. On the host, from the repository root:

```sh
cd bridges/grpc-proto
./resource/docker/run-gw-setup.sh --shell
```

**In the container shell**, run these commands in order:

```sh
out=build-grpc/standalone-maritime
grpc-dds-gateway generate --config examples/grpc/maritime-demo/gateway.xml --output "$out"
cat "$out/dds/model.idl"
```

Compare the generated `CtdReading` struct with the message in
[ctd.proto](examples/grpc/maritime-demo/ctd.proto). The `sensor_id` field
comes from Protobuf; its DDS key designation comes from
[gateway.xml](examples/grpc/maritime-demo/gateway.xml). No hand-written IDL
is needed. Now build and run the bridge in the same shell:

```sh
grpc-dds-gateway build --output "$out" --jobs 3
grpc-dds-gateway test --output "$out"
grpc-dds-gateway demo --output "$out"
```

`test` checks the generated code. `demo` starts a temporary bridge on an
isolated DDS domain and loopback port. Look for **four `PASS` lines**:

| RPC | What the client does | What DDS does |
|---|---|---|
| `EchoReading` | Sends one reading and waits for its echo. | Calls the `CtdEchoService` request/reply service. |
| `UploadReadings` | Sends readings, then finishes writing. | Writes each reading to `CtdReadings`. Success confirms writes and applicable acknowledgments, not application processing. |
| `WatchReadings` | Selects one `sensor_id` and receives updates. | Reads matching samples from `CtdUpdates`. |
| `ExchangeReadings` | Sends readings while receiving updates for the selected sensor. | Writes to `CtdExchangeReadings` and reads from `CtdFeedback`. A new sensor ID changes the filter. Finishing writes does not end responses; cancel to stop. |

The demo stops its processes when it finishes. Generated files remain under
`build-grpc/standalone-maritime` on your host.

### Connect your own client

In the same container shell, run `grpc-dds-gateway run --output "$out"`.
Wait for `GATEWAY_READY`, then connect your host client to `127.0.0.1:50071`.
On Linux the launcher shares the host network, so no port mapping is needed.
Unlike `demo`, `run` starts **only the bridge**: provide the corresponding DDS
responder, publisher or subscriber on domain `175`. For an echo responder,
open a second container shell and run `build-grpc/standalone-maritime/build/example_service 175`.
Press `Ctrl+C` in each terminal to stop its process.

### Use your own schema

On the host, from `bridges/grpc-proto`, run `./resource/docker/run-gw-setup.sh`
**without arguments** for the wizard. Choose **Create from a Protobuf file**
or **Open an existing configuration**. The wizard lets you choose services,
map methods, select keys and filters, and save the XML before generating code.
Keep inputs and output inside the bridge directory: the launcher mounts it at
`/gateway` in the [shared Connext container](../../docker-compose.connext-7.7.yml).

A **key** identifies a DDS instance. A **filter** selects which updates a gRPC
stream receives. The [CTD configuration](examples/grpc/maritime-demo/gateway.xml)
uses `sensor_id` for both. The [telemetry example](examples/grpc/generated-telemetry/gateway.xml)
also shows how to import messages from another `.proto` file.

## Configuration reference

Edit the **source XML** before generating. Its Routing Service layout stores the
mappings; it does not load a plugin. Relative schema paths resolve from this XML.

| XML property | Purpose |
|---|---|
| `gateway.source.0`, `gateway.import.0` | Input schema and import directory. Number additional entries `.1`, `.2`, etc. |
| `gateway.method.PACKAGE.Service.Method.enabled` | Enable the method. Under the same prefix set `service_name` for unary, `input_topic` for incoming streams, or `output_topic` for outgoing streams. Bidirectional methods use both topics. |
| Method `filter_field` | Optional matching scalar field in the request and response. For a filtered server stream it must be the only request field. |
| `gateway.type.PACKAGE.Message.keys` | Comma-separated key fields; leave empty for an unkeyed type. |
| `gateway.string_bound`, `gateway.sequence_bound` | Maximum string length (default `255`) and sequence or byte-array length (default `1024`). |
| `gateway.python`, `gateway.output_directory` | Generate DDS Python helpers (default `true`); remember the wizard output directory. |
| `gateway.domain_id`, `gateway.listen_address` | DDS domain (`0`–`232`, default `0`) and gRPC listener (default `127.0.0.1:50051`). |
| `gateway.rpc_timeout_ms`, `gateway.max_calls` | DDS reply timeout (`1`–`1200000` ms, default `5000`) and concurrent call limit (default `32`). |
| `gateway.reader_qos`, `gateway.writer_qos` | Named DDS QoS profiles; both default to `BuiltinQosLib::Generic.KeepLastReliable.TransientLocal`. |

Regenerate and rebuild after changing schemas, mappings, keys or bounds.
For runtime settings, the executable reads the **generated** `gateway.xml`, not
the source XML. In the generated directory, use one of these alternatives:

```sh
# Override a value that references $(DDS_DOMAIN_ID).
bash run.sh -DDDS_DOMAIN_ID=176

# Or copy the runtime XML, edit a literal value in the copy, and use that file.
cp gateway.xml local-runtime.xml
# Edit local-runtime.xml before running the next command.
bash run.sh local-runtime.xml
```

Do not edit the generated original; the launcher checks it against the build.
For placeholders, `-D` takes precedence over environment variables, then XML
defaults. For native executable options and generated Python client examples,
see the README **in your generated directory**.

**Schema limits:** Use `proto3` top-level messages with scalar fields (numbers,
bools, strings, bytes) or repeated numbers, bools and strings. Nested messages,
enums, maps, presence/`oneof`, repeated bytes and custom options are unsupported.
Use lowercase `snake_case` fields and avoid C++/IDL reserved names. Client
streams must return `google.protobuf.Empty`. String filter values cannot contain
apostrophes or NUL; numeric floating-point filters must be finite.

## Optional workflows

- **Continuous traffic:** `simulate` uses the **saved domain, topics and service
  names**, unlike the isolated demo. On a nonproduction domain, stop the bridge
  and any responder with the same service name first. In the container shell run
  `grpc-dds-gateway simulate --output "$out" --confirm-live-traffic --duration 30`.
- **Publish only the gRPC port:** If you explicitly want Docker port forwarding
  instead of host networking, stop the bridge and run
  `./resource/docker/run-gw-setup.sh --run build-grpc/standalone-maritime --port 50071`
  on the host from `bridges/grpc-proto`. This publishes to host loopback only;
  it does not configure external DDS discovery. If connections reset, check
  Docker's localhost port forwarding. There is no automatic network fallback.
- **Without Docker:** With Connext 7.7, CMake, a C++ compiler, Protobuf, gRPC
  and Python 3.10+ installed, run `python -m pip install '.[interactive]'` in a
  virtual environment from this folder, then `grpc-dds-gateway env-check`.
- **Automation:** `grpc-dds-gateway --help` lists the commands.
  The [Python API](grpc_gateway/__init__.py) exposes the same workflow.

## For contributors

The [wizard](grpc_gateway/cli.py) collects settings, the
[generator](grpc_gateway/setup.py) validates and builds the project, and the
[templates](grpc_gateway/templates/) produce its runtime, helpers and documentation.
Run both test suites from `/gateway` in the container:

```sh
env -u GATEWAY_WORKSPACE -u GATEWAY_HOST_ROOT GATEWAY_CODEGEN_TESTS=1 \
    python -m unittest discover -s test -v
python -m unittest discover -s resource/docker -v
```
