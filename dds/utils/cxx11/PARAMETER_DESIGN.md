# DDS parameter management

Each node owns its own parameter store. Clients use three operations: **list**
the names, **get** values, and **set** values. Each operation has one request
topic and one reply topic shared across all nodes. The client sets `node_id`;
each server's DDS content filter selects requests for its own node. Adding a
node does not require adding topic names, but its endpoints still use discovery.

## Server: load the initial values

`DDSParameterSetup.hpp` is a convenience header, not a class. In the
[working application](../../../apps/cxx11/parameter_app/parameter_app.cxx),
`participant_setup` is a `std::shared_ptr<DDSParticipantSetup>` configured with
the repository QoS XML. Given that participant, a node name, and a YAML path:

```cpp
DDSServerParameterSetup server(participant_setup, node_name);
auto initial_params = DDSParameterUtils::load_from_yaml(params_file);
server.set_parameters(initial_params);
```

Keep `server` alive while serving requests. Its constructor installs async
handlers; the application does not need to poll for requests.

## Client: query a running node

```cpp
DDSClientParameterSetup client(participant_setup);
// Once the endpoints have discovered each other:
auto names = client.list_parameters(target_service);
auto values = client.get_parameters(target_service, names);
auto changes = DDSParameterUtils::load_from_yaml(params_file);
auto response = client.set_parameters(target_service, changes);
```

Here `target_service` is the server's **node name**, not a separate topic or a
Requester/Replier service. The same client can address another node by passing
a different name. The server copies the request's DDS sample identity into
the reply's related sample identity so clients can distinguish their replies.
The client serializes calls sharing one response reader. The timeout bounds
the reply wait after writing, not time spent queuing or sending.

## Observe parameter changes

Pass an optional event callback to the client constructor, as shown in the
[client example](../../../apps/cxx11/parameter_app/parameter_app.cxx).
`ParameterEvents` broadcasts change batches keyed by node. A late joiner can
receive the latest retained event per node while its writer is alive; an event
is not a snapshot of the whole store. Use list and get for current values.

If publishing an event fails, the next `publish_event()` retries that batch
before newer changes. Destroy endpoints from an application thread, not from
their own wait-set callback: teardown waits for an in-flight handler to finish.

For the [message types](../../datamodel/idl/ExampleTypes.idl), [sample YAML and
terminal walkthrough](../../../apps/cxx11/parameter_app/README.md), follow the links.
To run the live regression from the repository root in the Connext container
using an existing build and an unused test domain:

```sh
cmake --build /tmp/connext-build --target dds_utility_test
/tmp/connext-build/apps/cxx11/parameter_app/dds_utility_test 183
```
