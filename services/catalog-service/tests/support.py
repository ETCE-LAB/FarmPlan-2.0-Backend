"""Shared helpers: synthetic Trefle fixtures, disposable databases, settings, callers."""
from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import asyncpg
import pytest

SERVICE_ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS = sorted((SERVICE_ROOT / "migrations").glob("*.sql"))
INTERNAL_SECRET = "test-internal-auth-secret-0123456789abcdef"
PAGE_SECRET = "test-page-token-secret-0123456789abcdefgh"
ADMIN_ID = str(uuid.UUID(int=1))
MODERATOR_ID = str(uuid.UUID(int=2))
ALICE_ID = str(uuid.UUID(int=3))
BOB_ID = str(uuid.UUID(int=4))
GUEST_ID = str(uuid.UUID(int=5))


def test_database_url() -> str | None:
    return os.getenv("CATALOG_TEST_DATABASE_URL")


async def fresh_database(name: str) -> str:
    """Drop and recreate a disposable database, apply all migrations twice (repeatable)."""
    admin_url = test_database_url()
    if not admin_url:
        pytest.skip("CATALOG_TEST_DATABASE_URL is not set; PostgreSQL integration tests skipped")
    admin = await asyncpg.connect(admin_url)
    try:
        await admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await admin.execute(f'CREATE DATABASE "{name}"')
    finally:
        await admin.close()
    url = urlunparse(urlparse(admin_url)._replace(path=f"/{name}"))
    conn = await asyncpg.connect(url)
    try:
        for _ in range(2):
            async with conn.transaction():
                for migration in MIGRATIONS:
                    await conn.execute(migration.read_text())
    finally:
        await conn.close()
    return url


def settings_for(url: str, dataset_root: Path, **overrides):
    from farmplan_catalog.config import Settings
    env = {"APP_ENV": "test", "CATALOG_DATABASE_URL": url, "INTERNAL_AUTH_SECRET": INTERNAL_SECRET,
           "CATALOG_PAGE_TOKEN_SECRET": PAGE_SECRET, "CATALOG_DATASET_ROOT": str(dataset_root),
           "CATALOG_IMPORT_BATCH_SIZE": "3", "CATALOG_METRICS_PORT": "0", "CATALOG_DB_POOL_MAX": "8"}
    env.update({k: str(v) for k, v in overrides.items()})
    return Settings.from_env(env)


def caller_token(subject: str, account_type: str = "user", role: str = "user", service: str = "api-gateway") -> str:
    from farmplan_catalog.auth import sign_caller
    return sign_caller(INTERNAL_SECRET.encode(), subject, account_type, role, service)


def metadata(subject=ALICE_ID, account_type="user", role="user", service="api-gateway"):
    from farmplan_catalog.auth import METADATA_KEY
    return ((METADATA_KEY, caller_token(subject, account_type, role, service)),)


# ----- synthetic Trefle export -----

def _species(sid, name, family, genus, common, **extra):
    document = {"id": sid, "scientific_name": name, "common_name": common, "family": family, "genus": genus,
                "rank": "species", "author": "L.", "year": 1753, "bibliography": "Sp. Pl.", "slug": name.lower().replace(" ", "-"),
                "genus_id": sid + 10000, "common_names": {"en": [common] if common else [], "de": [f"{genus} DE"]},
                "synonyms": [{"id": sid + 20000, "name": f"{genus} synonymus", "author": "Mill."}],
                "distributions": {"native": [{"name": "Germany", "tdwg_code": "GER"}],
                                  "introduced": [{"name": "Chile", "tdwg_code": "CLC"}]},
                "sources": [{"name": "POWO", "id": f"urn:lsid:ipni.org:names:{sid}", "url": "https://powo.science.kew.org/",
                             "citation": "POWO", "licence": "CC BY 4.0", "licence_url": "https://creativecommons.org/licenses/by/4.0/"}],
                "growth": {}, "specifications": {}}
    for key, value in extra.items():
        if key in ("growth", "specifications"):
            document[key].update(value)
        else:
            document[key] = value
    return document


def trefle_records(version: int = 1):
    """Summary and detail records. Version 2 changes, removes and adds plants."""
    plants = [
        (1, _species(501, "Malus domestica", "Rosaceae", "Malus", "Apple", edible=True, edible_part=["fruits"],
                     growth={"ph_minimum": 5.5, "ph_maximum": 7.0, "light": 7,
                             "minimum_temperature": {"deg_f": -22, "deg_c": None},
                             "row_spacing": {"cm": 0}, "minimum_precipitation": {"mm": 600}},
                     specifications={"average_height": {"cm": 400}, "maximum_height": {"cm": 1000},
                                     "growth_rate": "Moderate", "nitrogen_fixation": "None"})),
        (2, _species(502, "Pyrus communis", "Rosaceae", "Pyrus", "Pear", edible=True,
                     growth={"ph_minimum": 6.0, "ph_maximum": 7.5},
                     specifications={"average_height": {"cm": 1000 if version == 1 else 1200}})),
        (3, _species(503, "Robinia pseudoacacia", "Fabaceae", "Robinia", "Black locust",
                     specifications={"nitrogen_fixation": "High", "maximum_height": {"cm": 2500}})),
        (4, _species(504, "Quercus robur", "Fagaceae", "Quercus", "English oak", year=18881,
                     growth={"light": 6}, specifications={"maximum_height": {"cm": 4000}})),
        # Autonym that resolves to the same species as entry 1 (duplicate detection).
        (5, _species(501, "Malus domestica", "Rosaceae", "Malus", "Apple")),
        (6, _species(506, "Mentha × piperita", "Lamiaceae", "Mentha", "Peppermint", edible=True)),
    ]
    if version == 2:
        plants = [p for p in plants if p[0] != 3]
        plants.append((7, _species(507, "Sambucus nigra", "Adoxaceae", "Sambucus", "Elder", edible=True)))
    summaries, details = [], []
    for list_id, species in plants:
        summary_name = species["scientific_name"] if list_id != 5 else "Malus domestica subsp. domestica"
        summaries.append({"id": list_id, "scientific_name": summary_name, "common_name": species["common_name"],
                          "family": species["family"], "genus": species["genus"], "rank": "species", "year": 1753,
                          "slug": f"entry-{list_id}"})
        details.append({"id": 9000 + list_id, "_list_id": list_id, "scientific_name": summary_name,
                        "main_species_id": species["id"], "main_species": species,
                        "family": {"id": 77, "name": species["family"], "common_name": None}})
    # A summary entry without a detail record is imported on its own.
    summaries.append({"id": 8, "scientific_name": "Allium cepa", "common_name": "Onion", "family": "Amaryllidaceae",
                      "genus": "Allium", "rank": "species", "year": 1753, "slug": "allium-cepa"})
    return summaries, details


def write_dataset(root: Path, label: str, version: int = 1, corrupt: bool = False) -> list[dict]:
    target = root / label
    target.mkdir(parents=True, exist_ok=True)
    summaries, details = trefle_records(version)
    (target / "plants.json").write_text(json.dumps(summaries))
    text = json.dumps(details)
    (target / "plant_details.json").write_text(text[: len(text) // 2] if corrupt else text)
    return [{"role": "summary", "path": f"{label}/plants.json"}, {"role": "detail", "path": f"{label}/plant_details.json"}]


async def register_and_import(pool, settings, root: Path, label: str, version: int = 1, corrupt=False,
                              options=None, stop_event=None):
    from farmplan_catalog import datasets, jobs
    files = write_dataset(root, label, version, corrupt)
    async with pool.acquire() as conn:
        dataset = await datasets.register(conn, source="trefle", adapter="trefle", name=f"Fixture {label}",
                                          version_label=label, files=files)
        job = await jobs.enqueue(conn, "import", dataset["dataset_id"], options or {})
    return dataset, await run_claimed(pool, settings, job["job_id"], stop_event)


async def run_claimed(pool, settings, job_id, stop_event=None):
    from farmplan_catalog import jobs
    from farmplan_catalog.pipeline import run_job
    async with pool.acquire() as conn:
        claimed = await jobs.claim(conn, "test-worker", settings.job_lease_seconds, settings.job_max_attempts, job_id=job_id)
    assert claimed is not None
    status = await run_job(pool, settings, claimed, "test-worker", stop_event)
    async with pool.acquire() as conn:
        return status, await jobs.get(conn, job_id)
