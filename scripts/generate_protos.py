"""Generate Python gRPC bindings (all contracts by default).

Usage: python scripts/generate_protos.py [--output .generated] [health/v1/health.proto ...]
Docker builds may override --proto-root to point at their copied contracts.
"""

import argparse
from pathlib import Path

from grpc_tools import protoc


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--proto-root", type=Path, default=root / "packages/api-contracts/proto")
    parser.add_argument("--output", type=Path, default=root / ".generated")
    parser.add_argument("protos", nargs="*", help="Contract paths relative to --proto-root")
    args = parser.parse_args()
    proto_root = args.proto_root.resolve()
    protos = [proto_root / path for path in args.protos] if args.protos else sorted(proto_root.rglob("*.proto"))
    if not protos:
        parser.error("No Protobuf contracts found")
    args.output.mkdir(parents=True, exist_ok=True)
    return protoc.main([
        "grpc_tools.protoc",
        f"-I{proto_root}",
        f"--python_out={args.output}",
        f"--grpc_python_out={args.output}",
        *(str(path) for path in protos),
    ])


if __name__ == "__main__":
    raise SystemExit(main())
