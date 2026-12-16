"""One lock order for Silver mutations, resolution and publication."""
from . import db

BUILD_LOCK_KEY = 0x43415441


async def lock_catalog(conn):
    """Take before locking plant/job rows; held until the outer transaction ends."""
    await db.execute(conn, "catalog_lock", "SELECT pg_advisory_xact_lock($1)", BUILD_LOCK_KEY)
