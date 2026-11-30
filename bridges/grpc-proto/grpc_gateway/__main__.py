"""Run the grpc-dds-gateway CLI when invoked via `python -m grpc_gateway`."""

from .cli import main

raise SystemExit(main())
