"""Generate Catalog contracts with protoc for standalone service test execution.

PostgreSQL integration tests run when CATALOG_TEST_DATABASE_URL points at a disposable
database (it is dropped and recreated per test session); otherwise they are skipped.
"""
from pathlib import Path
import sys

from grpc_tools import protoc

ROOT = Path(__file__).resolve().parents[3]
PROTO = ROOT / "packages/api-contracts/proto"
GENERATED = ROOT / ".generated"
GENERATED.mkdir(exist_ok=True)
if protoc.main(["grpc_tools.protoc", f"-I{PROTO}", f"--python_out={GENERATED}", f"--grpc_python_out={GENERATED}",
                str(PROTO / "catalog/v1/catalog.proto"), str(PROTO / "health/v1/health.proto")]):
    raise RuntimeError("Catalog contract generation failed")
sys.path.insert(0, str(GENERATED))
sys.path.insert(0, str(ROOT / "packages/observability/src"))
sys.path.insert(0, str(ROOT / "services/catalog-service/src"))
