"""Generate diagnostics bindings for standalone shared-package test runs."""


import sys
from pathlib import Path

from grpc_tools import protoc

ROOT = Path(__file__).resolve().parents[3]
GENERATED = ROOT / ".generated"
PROTO = ROOT / "packages/api-contracts/proto"
GENERATED.mkdir(exist_ok=True)
if protoc.main([
    "grpc_tools.protoc",
    f"-I{PROTO}",
    f"--python_out={GENERATED}",
    f"--grpc_python_out={GENERATED}",
    str(PROTO / "health/v1/health.proto"),
]):
    raise RuntimeError("Health contract generation failed")
sys.path.insert(0, str(GENERATED))
sys.path.insert(0, str(ROOT / "packages/observability/src"))
