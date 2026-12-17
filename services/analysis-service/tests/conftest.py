"""Generate contracts for standalone Analysis tests.

PostgreSQL tests use ANALYSIS_TEST_DATABASE_URL (or the CI Catalog/Farm test server) with
database-creation privileges; each test creates and drops its own uniquely named database.
"""
from pathlib import Path
import sys

from grpc_tools import protoc

ROOT = Path(__file__).resolve().parents[3]
PROTO = ROOT / "packages/api-contracts/proto"
GENERATED = ROOT / ".generated"
GENERATED.mkdir(exist_ok=True)
if protoc.main(["grpc_tools.protoc", f"-I{PROTO}", f"--python_out={GENERATED}", f"--grpc_python_out={GENERATED}",
                str(PROTO / "analysis/v1/analysis.proto"), str(PROTO / "health/v1/health.proto")]):
    raise RuntimeError("Analysis contract generation failed")
sys.path.insert(0, str(GENERATED))
sys.path.insert(0, str(ROOT / "packages/observability/src"))
sys.path.insert(0, str(ROOT / "services/analysis-service/src"))
