# Connext Autonomy Reference

Build and run C++ and Python examples that exchange data over RTI Connext DDS.

## Table of Contents - What Do You Want to Do?

### 🚀 Getting Started
- [I want to learn basic DDS patterns with example apps](apps/cxx11/example_io_app/README.md)
- [I want to understand the system architecture](ARCHITECTURE.md)

### Integration
- [I want to connect a gRPC client to DDS using my existing Protobuf schema](bridges/grpc-proto/README.md#try-the-maritime-ctd-example)

### 🎯 Advanced DDS Patterns
- [I want to implement priority-based message control](apps/cxx11/command_override/README.md)
- [I want to transfer large data efficiently with shared memory](apps/cxx11/large_data_app/README.md)
- [I want maximum performance with zero-copy transfer](apps/cxx11/fixed_image_flat_zc/README.md)
- [I want to send high-rate burst traffic over LAN](apps/cxx11/burst_large_data_app/README.md)
- [I want to downsample high-frequency data for GUIs](apps/python/downsampled_reader/README.md)
- [I want to isolate test environments with partitions](apps/cxx11/dynamic_partition_qos/README.md)
- [I want ROS2-style parameter management over DDS](apps/cxx11/parameter_app/README.md)

### 📡 Foxglove Visualization
- [I want to publish GeoJSON map data to Foxglove](apps/cxx11/foxglove_geojson/README.md)
- [I want to stream raw images to Foxglove](apps/cxx11/foxglove_rawimage/README.md)
- [I want to stream H.264 video to Foxglove via GStreamer](apps/cxx11/foxglove_gstreamvideo_app/README.md)
- [I want to visualize 3D point clouds in Foxglove](apps/cxx11/foxglove_pointcloud/README.md)

### 📊 Data Recording and Analysis
- [I want to record DDS topics for debugging](services/README.md#i-want-to-record-a-selective-group-of-topics)
- [I want to convert recorded data to JSON/CSV](services/README.md#i-want-to-convert-my-recorded-data-to-json-for-post-processing)
- [I want to replay recorded data](services/README.md#i-want-to-replay-my-recorded-data)
- [I want to record DDS data, tag events, and replay recordings with a Python Recording Service GUI](services/rs_gui/README.md#start-the-gui)

### 🔧 Development Tools
- [I want to inspect and debug a live DDS system and test interoperability with other DDS vendors using RTI Doctor's Python terminal UI](tools/rti_doctor/README.md#quick-start)
- [I want to monitor DDS topics in real-time](tools/README.md)
- [I want to generate plotter visuals that can dynamically subscribe to data](tools/README.md#rti_view)
- [I want to use distributed logging](tools/README.md)

## Documentation

### Core Documentation
- **[System Architecture](ARCHITECTURE.md)** - Technical implementation details and patterns
- **[DDS Layer](dds/README.md)** - Data models, utilities, and QoS profiles
- **[C++ Applications](apps/cxx11/README.md)** - C++ development guide
- **[Python Applications](apps/python/README.md)** - Python setup and development

### Tools and Services
- **[Recording/Replay Services](services/README.md)** - Data capture and playback
- **[Monitoring Tools](tools/README.md)** - Real-time monitoring and debugging

### Reference
- **[RTI Community](https://community.rti.com/)** - Support and resources
- **[RTI Documentation](https://community.rti.com/static/documentation/)** - Official documentation
