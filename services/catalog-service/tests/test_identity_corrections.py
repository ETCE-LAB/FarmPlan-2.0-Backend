"""Moderated shared-plant identity corrections over real gRPC and PostgreSQL."""
import json
import uuid

import grpc
import pytest
from catalog.v1 import catalog_pb2 as pb


from farmplan_catalog.normalize import canonical_key

import support
from test_security_regressions import (
    ADMIN, ALICE, ANONYMOUS, BOB, MODERATOR, approve, env, expect, plant_review, publish, values,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")
IDENTITY = ("scientific_name", "common_name", "family", "genus")


async def imported_plant(stub, name="Malus domestica"):
    page = await stub.ListPlants(pb.ListPlantsRequest(page_size=100), metadata=ANONYMOUS())
    selected = next(p for p in page.plants if p.scientific_name == name)
    return await stub.GetPlant(pb.GetPlantRequest(id=selected.id), metadata=ANONYMOUS())


async def reindex(env):
    stub = env["stub"]
    job = await stub.StartReindex(pb.StartReindexRequest(mode="full"), metadata=ADMIN())
    status, result = await support.run_claimed(env["pool"], env["settings"], uuid.UUID(job.id))
    assert status == "succeeded", result["error_message"]
    result = await stub.GetReindexStatus(pb.GetJobRequest(job_id=job.id), metadata=ADMIN())
    assert result.status == "succeeded"
    return result.catalog_version


@pytest.mark.parametrize("patch", [
    {"scientific_name": "Malus correctissima"},
    {"common_name": "Reviewed apple"},
    {"family": "Correctaceae"},
    {"genus": "Correctus"},
    {"scientific_name": "Malus correctissima", "common_name": "Reviewed apple",
     "family": "Correctaceae", "genus": "Correctus"},
])
async def test_identity_correction_applies_only_supplied_fields_after_approval_and_reindex(env, patch):
    stub = env["stub"]
    before = await imported_plant(stub)
    old_profile = await stub.GetPlantProfile(pb.GetPlantProfileRequest(plant_id=before.id), metadata=ANONYMOUS())
    contribution = await stub.CreateContribution(pb.CreateContributionRequest(
        plant_id=before.id, kind="correction", visibility="public", plant=pb.PlantContributionPayload(
            **patch, note="Synthetic identity correction", reference="Synthetic review evidence")), metadata=ALICE())
    async with env["pool"].acquire() as conn:
        payload = await conn.fetchval("SELECT payload FROM plant_contribution WHERE contribution_id = $1",
                                      uuid.UUID(contribution.id))
        assert set(payload) & set(IDENTITY) == set(patch)
        original = dict(await conn.fetchrow("SELECT * FROM plant WHERE plant_id = $1", uuid.UUID(before.id)))
    assert await stub.GetPlant(pb.GetPlantRequest(id=before.id), metadata=ANONYMOUS()) == before
    reviewed = await approve(stub, contribution)
    assert reviewed.status == "approved" and reviewed.reviewed_by == support.MODERATOR_ID
    async with env["pool"].acquire() as conn:
        current = await conn.fetchrow("SELECT * FROM plant WHERE plant_id = $1", uuid.UUID(before.id))
        for field in IDENTITY:
            assert current[field] == patch.get(field, original[field])
        assert current["plant_id"] == original["plant_id"]
        assert current["origin"] == original["origin"] and current["owner_id"] == original["owner_id"]
        assert current["canonical_key"] == canonical_key(patch.get("scientific_name", before.scientific_name))
        assert current["revision"] == original["revision"] + 1 and not current["needs_resolution"]
        assert current["profile_hash"] != original["profile_hash"]
        for field in ("rank", "author", "publication_year", "bibliography", "family_common_name"):
            assert current[field] == original[field]
        for field in ("family", "genus"):
            assert current[f"{field}_id"] == (None if field in patch else original[f"{field}_id"])
        evidence = await conn.fetch("SELECT n.name, n.kind, n.record_ref, s.code AS source FROM plant_name n "
            "JOIN data_source s USING (source_id) WHERE n.plant_id = $1 AND n.record_ref = $2 AND n.status = 'active'",
            uuid.UUID(before.id), f"contribution:{contribution.id}")
        assert all(n["source"] == "community" for n in evidence)
        if "scientific_name" in patch:
            assert {(n["name"], n["kind"]) for n in evidence} >= {
                (before.scientific_name, "synonym"), (patch["scientific_name"], "scientific")}
        if "common_name" in patch:
            assert (patch["common_name"], "common") in {(n["name"], n["kind"]) for n in evidence}
        assert await conn.fetchval("SELECT count(*) FROM catalog_outbox WHERE event_type = 'catalog.contribution.reviewed' "
                                   "AND aggregate_id = $1", contribution.id) == 1
    # Approval changes Silver, not an already published version, even for the contributor.
    for caller in (ANONYMOUS, ALICE, MODERATOR, ADMIN):
        assert await stub.GetPlant(pb.GetPlantRequest(id=before.id), metadata=caller()) == before
    latest = await reindex(env)
    assert latest != before.catalog_version
    after = await stub.GetPlant(pb.GetPlantRequest(id=before.id), metadata=ANONYMOUS())
    assert after.id == before.id and after.catalog_version == latest
    for field in IDENTITY:
        assert getattr(after, field) == patch.get(field, getattr(before, field))
    assert values(after) == values(before)
    assert "user" not in after.sources
    pinned = await stub.GetPlant(pb.GetPlantRequest(id=before.id, catalog_version=before.catalog_version), metadata=ALICE())
    pinned_profile = await stub.GetPlantProfile(pb.GetPlantProfileRequest(
        plant_id=before.id, catalog_version=before.catalog_version), metadata=ALICE())
    assert pinned == before and pinned_profile == old_profile
    query = patch.get("scientific_name") or patch.get("common_name")
    if query:
        search = await stub.SearchPlants(pb.SearchPlantsRequest(query=query, mode=pb.SEARCH_MODE_FULLTEXT), metadata=ANONYMOUS())
        assert before.id in {r.plant.id for r in search.results}
    if "scientific_name" in patch:
        assert any(n.name == before.scientific_name and n.kind == "synonym" and n.source == "community"
                   for n in after.names)


@pytest.mark.parametrize("duplicate_kind", ["imported", "verified-user"])
async def test_duplicate_identity_correction_rolls_back_approval_values_names_and_outbox(env, duplicate_kind):
    stub = env["stub"]
    before = await imported_plant(stub)
    if duplicate_kind == "verified-user":
        duplicate = await stub.CreatePlant(pb.CreatePlantRequest(
            scientific_name="Duplicata verificata", visibility="public"), metadata=BOB())
        await approve(stub, await plant_review(stub, duplicate.id, caller=BOB))
        await publish(env)
        name = duplicate.scientific_name
    else:
        name = "Pyrus communis"
    contribution = await stub.CreateContribution(pb.CreateContributionRequest(
        plant_id=before.id, kind="correction", visibility="public", plant=pb.PlantContributionPayload(
            scientific_name=f"  {name.upper()}  ", common_name="Must roll back",
            properties=[pb.PropertyInput(code="calories_per_kg", number=1234)])), metadata=ALICE())
    async with env["pool"].acquire() as conn:
        head = await conn.fetchrow("SELECT * FROM plant WHERE plant_id = $1", uuid.UUID(before.id))
        observations = await conn.fetch("SELECT * FROM plant_property_observation WHERE plant_id = $1 ORDER BY observation_id",
                                        uuid.UUID(before.id))
        names = await conn.fetch("SELECT * FROM plant_name WHERE plant_id = $1 ORDER BY plant_name_id", uuid.UUID(before.id))
    error = await expect(grpc.StatusCode.FAILED_PRECONDITION, approve(stub, contribution))
    assert error["reason"] == "duplicate_plant"  # Existing gateway mapping is HTTP 409.
    assert await stub.GetContribution(pb.GetContributionRequest(id=contribution.id), metadata=ALICE()) == contribution
    async with env["pool"].acquire() as conn:
        assert await conn.fetchrow("SELECT * FROM plant WHERE plant_id = $1", uuid.UUID(before.id)) == head
        assert await conn.fetch("SELECT * FROM plant_property_observation WHERE plant_id = $1 ORDER BY observation_id",
                                uuid.UUID(before.id)) == observations
        assert await conn.fetch("SELECT * FROM plant_name WHERE plant_id = $1 ORDER BY plant_name_id", uuid.UUID(before.id)) == names
        assert not await conn.fetchval("SELECT EXISTS (SELECT 1 FROM catalog_outbox "
            "WHERE event_type = 'catalog.contribution.reviewed' AND aggregate_id = $1)", contribution.id)


async def test_identity_correction_replacement_invalidates_stale_review_and_rejection_changes_nothing(env):
    stub = env["stub"]
    before = await imported_plant(stub)
    initial = await stub.CreateContribution(pb.CreateContributionRequest(
        plant_id=before.id, kind="correction", visibility="public", plant=pb.PlantContributionPayload(
            scientific_name="Malus unreviewed", common_name="Old patch")), metadata=ALICE())
    await expect(grpc.StatusCode.PERMISSION_DENIED, stub.ReviewContribution(pb.ReviewContributionRequest(
        id=initial.id, expected_revision=initial.revision, decision="approve"), metadata=ALICE()))
    replacement = await stub.UpdateContribution(pb.UpdateContributionRequest(
        id=initial.id, expected_revision=initial.revision, plant=pb.PlantContributionPayload(
            family="Replacementaceae")), metadata=ALICE())
    error = await expect(grpc.StatusCode.ABORTED, approve(stub, initial))
    assert error["reason"] == "revision_mismatch"
    await approve(stub, replacement)
    async with env["pool"].acquire() as conn:
        identity = await conn.fetchrow("SELECT scientific_name, common_name, family, genus FROM plant WHERE plant_id = $1",
                                       uuid.UUID(before.id))
        assert dict(identity) == {**{field: getattr(before, field) for field in IDENTITY}, "family": "Replacementaceae"}
    rejected = await stub.CreateContribution(pb.CreateContributionRequest(
        plant_id=before.id, kind="correction", visibility="public", plant=pb.PlantContributionPayload(
            scientific_name="Malus rejecta")), metadata=BOB())
    await stub.ReviewContribution(pb.ReviewContributionRequest(
        id=rejected.id, expected_revision=rejected.revision, decision="reject"), metadata=MODERATOR())
    async with env["pool"].acquire() as conn:
        assert await conn.fetchrow("SELECT scientific_name, common_name, family, genus FROM plant WHERE plant_id = $1",
                                  uuid.UUID(before.id)) == identity
    await reindex(env)
    after = await stub.GetPlant(pb.GetPlantRequest(id=before.id), metadata=ANONYMOUS())
    assert after.scientific_name == before.scientific_name and after.family == "Replacementaceae"


async def test_third_party_identity_correction_preserves_verified_user_ownership_and_publication_permission(env):
    stub = env["stub"]
    plant = await stub.CreatePlant(pb.CreatePlantRequest(
        scientific_name="Communis originalis", common_name="Original", family="Originalaceae", genus="Communis",
        visibility="public"), metadata=ALICE())
    await approve(stub, await plant_review(stub, plant.id))
    version = await publish(env)
    correction = await stub.CreateContribution(pb.CreateContributionRequest(
        plant_id=plant.id, kind="correction", visibility="public", plant=pb.PlantContributionPayload(
            scientific_name="Communis correcta", common_name="Corrected")), metadata=BOB())
    await approve(stub, correction)
    own = await stub.GetPlant(pb.GetPlantRequest(id=plant.id), metadata=ALICE())
    assert own.scientific_name == "Communis correcta" and own.owner_id == support.ALICE_ID
    assert own.review_status == "verified" and own.visibility == "public"
    assert (await stub.GetPlant(pb.GetPlantRequest(id=plant.id), metadata=ANONYMOUS())).scientific_name == plant.scientific_name
    await reindex(env)
    public = await stub.GetPlant(pb.GetPlantRequest(id=plant.id), metadata=ANONYMOUS())
    assert public.scientific_name == "Communis correcta" and public.common_name == "Corrected"
    assert public.origin == "user" and public.family == "Originalaceae" and public.genus == "Communis"
    assert "user" not in public.sources and public.id == plant.id
    pinned = await stub.GetPlant(pb.GetPlantRequest(id=plant.id, catalog_version=version["label"]), metadata=ALICE())
    assert pinned.scientific_name == plant.scientific_name


async def authoritative_state(env):
    """Bronze, staged data and job failure metadata may change; shared state may not."""
    tables = ("plant", "taxon", "plant_name", "plant_external_id", "plant_distribution",
              "plant_property_observation", "catalog_observation_dataset", "plant_contribution",
              "catalog_version", "plant_version", "catalog_outbox")
    async with env["pool"].acquire() as conn:
        return {table: await conn.fetch(f"SELECT to_jsonb(t) FROM {table} t ORDER BY to_jsonb(t)::text")
                for table in tables}


async def register_source_update(env, label, *, species_id=501, patch=None, source="synthetic", height=None, version=2):
    root = env["settings"].dataset_root
    files = support.write_dataset(root, label, version=version)
    path = root / label / "plant_details.json"
    records = json.loads(path.read_text())
    for record in records:
        species = record["main_species"]
        if species["id"] == species_id:
            species.update(patch or {})
            if height is not None:
                species["specifications"]["average_height"] = {"cm": height}
    path.write_text(json.dumps(records))
    return await env["stub"].RegisterDataset(pb.RegisterDatasetRequest(
        source=source, adapter="trefle", name="Synthetic source reconciliation fixture", version_label=label,
        files=[pb.DatasetFile(**entry) for entry in files], redistribution_allowed=True,
        license="Synthetic test fixture permission only"), metadata=ADMIN())


async def run_import(env, dataset_id, *, reprocess=False):
    job = await env["stub"].StartDatasetImport(pb.StartDatasetImportRequest(
        dataset_id=dataset_id, reprocess=reprocess), metadata=ADMIN())
    status, finished = await support.run_claimed(env["pool"], env["settings"], uuid.UUID(job.id))
    reported = await env["stub"].GetImportStatus(pb.GetJobRequest(job_id=job.id), metadata=ADMIN())
    assert reported.status == status and reported.error_code == (finished["error_code"] or "")
    return status, reported


@pytest.mark.parametrize("field,reviewed", [
    ("scientific_name", "Quercus correcta"), ("common_name", "Reviewed oak"),
    ("family", "Reviewedaceae"), ("genus", "Reviewedus"),
])
@pytest.mark.parametrize("mode", ["unchanged-reimport", "reprocess", "source-update"])
async def test_import_conflicts_with_reviewed_field_fail_closed_and_roll_back_all_shared_state(env, field, reviewed, mode):
    stub = env["stub"]
    # This record is in the second publication batch. A v2 source also changes
    # Pyrus in the first batch, proving that a late conflict rolls back earlier writes.
    original = await imported_plant(stub, "Quercus robur")
    contribution = await stub.CreateContribution(pb.CreateContributionRequest(
        plant_id=original.id, kind="correction", visibility="public",
        plant=pb.PlantContributionPayload(**{field: reviewed})), metadata=ALICE())
    approved = await approve(stub, contribution)
    await reindex(env)
    reviewed_plant = await stub.GetPlant(pb.GetPlantRequest(id=original.id), metadata=ANONYMOUS())
    before = await authoritative_state(env)
    if mode == "source-update":
        dataset = await register_source_update(env, "conflicting-v2", species_id=504,
            patch={field: "Quercus sourceupdated" if field == "scientific_name" else "Source disagreement"})
    else:
        datasets = await stub.ListDatasets(pb.ListDatasetsRequest(source="synthetic"), metadata=ADMIN())
        dataset = next(d for d in datasets.datasets if d.version_label == "v1")
    status, failed = await run_import(env, dataset.id, reprocess=mode == "reprocess")
    assert status == "failed" and failed.error_code == "reviewed_identity_conflict", failed.error_message
    assert field in failed.error_message and not failed.catalog_version
    assert await authoritative_state(env) == before
    assert await stub.GetContribution(pb.GetContributionRequest(id=approved.id), metadata=ALICE()) == approved
    assert await stub.GetPlant(pb.GetPlantRequest(id=original.id), metadata=ANONYMOUS()) == reviewed_plant
    assert await stub.GetPlant(pb.GetPlantRequest(
        id=original.id, catalog_version=original.catalog_version), metadata=ANONYMOUS()) == original


@pytest.mark.parametrize("protected", IDENTITY)
async def test_reconciled_source_can_update_unprotected_fields_without_changing_reviewed_identity_or_uuid(env, protected):
    stub = env["stub"]
    original = await imported_plant(stub)
    reviewed_values = {"scientific_name": "Malus reviewed", "common_name": "Reviewed apple",
                       "family": "Reviewedaceae", "genus": "Reviewedus"}
    contribution = await stub.CreateContribution(pb.CreateContributionRequest(
        plant_id=original.id, kind="correction", visibility="public",
        plant=pb.PlantContributionPayload(**{protected: reviewed_values[protected]})), metadata=ALICE())
    approved = await approve(stub, contribution)
    await reindex(env)
    reviewed_plant = await stub.GetPlant(pb.GetPlantRequest(id=original.id), metadata=ANONYMOUS())
    async with env["pool"].acquire() as conn:
        refs = await conn.fetch("SELECT source_id, id_type, external_id, plant_id FROM plant_external_id "
            "WHERE plant_id = $1 AND id_type IN ('trefle_plant', 'trefle_species', 'powo') "
            "ORDER BY source_id, id_type, external_id", uuid.UUID(original.id))
        ids = await conn.fetch("SELECT plant_id FROM plant ORDER BY plant_id")
    source_values = {"scientific_name": "Malus sourceupdated", "common_name": "Source apple",
                     "family": "Sourceaceae", "genus": "Sourceus", "author": "Synthetic source author"}
    source_values[protected] = reviewed_values[protected]
    dataset = await register_source_update(env, "reconciled-v2", patch=source_values, height=600, version=1)
    status, result = await run_import(env, dataset.id)
    assert status == "succeeded", result.error_message
    current = await stub.GetPlant(pb.GetPlantRequest(id=original.id), metadata=ANONYMOUS())
    assert current.id == original.id and current.origin == "imported"
    assert all(getattr(current, field) == source_values[field] for field in IDENTITY)
    assert current.author == source_values["author"] and values(current)["avg_height_cm"] == 600
    assert await stub.GetContribution(pb.GetContributionRequest(id=approved.id), metadata=ALICE()) == approved
    assert await stub.GetPlant(pb.GetPlantRequest(
        id=original.id, catalog_version=original.catalog_version), metadata=ANONYMOUS()) == original
    assert await stub.GetPlant(pb.GetPlantRequest(
        id=original.id, catalog_version=reviewed_plant.catalog_version), metadata=ANONYMOUS()) == reviewed_plant
    async with env["pool"].acquire() as conn:
        assert await conn.fetch("SELECT plant_id FROM plant ORDER BY plant_id") == ids
        assert await conn.fetch("SELECT source_id, id_type, external_id, plant_id FROM plant_external_id "
            "WHERE plant_id = $1 AND id_type IN ('trefle_plant', 'trefle_species', 'powo') "
            "ORDER BY source_id, id_type, external_id", uuid.UUID(original.id)) == refs


async def test_latest_approved_correction_wins_per_field_when_source_is_explicitly_reconciled(env):
    stub = env["stub"]
    plant = await imported_plant(stub)
    for patch in ({"scientific_name": "Malus reviewed", "common_name": "Earlier review"},
                  {"common_name": "Latest review"}):
        correction = await stub.CreateContribution(pb.CreateContributionRequest(
            plant_id=plant.id, kind="correction", visibility="public",
            plant=pb.PlantContributionPayload(**patch)), metadata=ALICE())
        await approve(stub, correction)
    dataset = await register_source_update(env, "latest-reconciled", patch={
        "scientific_name": "Malus reviewed", "common_name": "Latest review", "author": "Source update"})
    status, result = await run_import(env, dataset.id)
    assert status == "succeeded", result.error_message
    current = await stub.GetPlant(pb.GetPlantRequest(id=plant.id), metadata=ANONYMOUS())
    assert current.scientific_name == "Malus reviewed" and current.common_name == "Latest review"
    assert current.author == "Source update" and current.id == plant.id


async def test_reviewed_scientific_identity_cannot_be_recreated_through_another_source(env):
    stub = env["stub"]
    plant = await imported_plant(stub)
    correction = await stub.CreateContribution(pb.CreateContributionRequest(
        plant_id=plant.id, kind="correction", visibility="public",
        plant=pb.PlantContributionPayload(scientific_name="Malus reviewed")), metadata=ALICE())
    await approve(stub, correction)
    await reindex(env)
    async with env["pool"].acquire() as conn:
        await conn.execute("INSERT INTO data_source (source_id, code, name, kind, priority, redistribution_allowed) "
                           "VALUES (gen_random_uuid(), 'secondsynthetic', 'Synthetic source only', 'external_dataset', 50, true)")
    # Even a new canonical name from a different source must not mint another UUID
    # for the same stable identifiers while the approved identity is unresolved.
    dataset = await register_source_update(env, "other-source", source="secondsynthetic",
                                          patch={"scientific_name": "Malus otherprovider"})
    before = await authoritative_state(env)
    status, failed = await run_import(env, dataset.id)
    assert status == "failed" and failed.error_code == "reviewed_identity_conflict"
    assert await authoritative_state(env) == before


async def test_reviewed_original_scientific_name_is_not_a_new_plant_without_stable_references(env):
    from farmplan_catalog import silver
    from farmplan_catalog.adapters.base import NormalizedPlant
    from farmplan_catalog.errors import FailedPrecondition

    stub = env["stub"]
    plant = await imported_plant(stub)
    correction = await stub.CreateContribution(pb.CreateContributionRequest(
        plant_id=plant.id, kind="correction", visibility="public",
        plant=pb.PlantContributionPayload(scientific_name="Malus reviewed")), metadata=ALICE())
    await approve(stub, correction)
    before = await authoritative_state(env)
    async with env["pool"].acquire() as conn:
        source_id = await conn.fetchval("SELECT source_id FROM data_source WHERE code = 'synthetic'")
        with pytest.raises(FailedPrecondition) as error:
            async with conn.transaction():
                await silver.write_plants(conn, source_id, None, None, [NormalizedPlant(
                    record_ref="no-stable-reference", canonical_key=canonical_key(plant.scientific_name),
                    scientific_name=plant.scientific_name)])
        assert error.value.reason == "reviewed_identity_conflict"
    assert await authoritative_state(env) == before
