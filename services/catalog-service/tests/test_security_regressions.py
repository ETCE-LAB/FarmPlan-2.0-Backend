"""Security regressions over loopback gRPC and isolated real PostgreSQL databases."""
import asyncio
import json
from functools import partial
import uuid

import asyncpg
import grpc
import pytest
import pytest_asyncio
from catalog.v1 import catalog_pb2 as pb, catalog_pb2_grpc

from farmplan_catalog import datasets, db, jobs, versioning, writes
from farmplan_catalog.service import CatalogService

import support
from support import ADMIN_ID, ALICE_ID, BOB_ID, GUEST_ID, MODERATOR_ID, metadata

pytestmark = pytest.mark.asyncio(loop_scope="session")
ALICE = partial(metadata, ALICE_ID)
BOB = partial(metadata, BOB_ID)
ADMIN = partial(metadata, ADMIN_ID, role="admin")
MODERATOR = partial(metadata, MODERATOR_ID, role="moderator")
GUEST = partial(metadata, GUEST_ID, account_type="guest", role="guest")
ANONYMOUS = partial(metadata, "anonymous", account_type="anonymous", role="anonymous")
PLANNING = partial(metadata, "planning-service", account_type="service", role="service", service="planning-service")


@pytest_asyncio.fixture(loop_scope="session")
async def env(tmp_path, request):
    name = f"farmplan_catalog_security_{uuid.uuid4().hex}"
    url = await support.fresh_database(name)
    settings = support.settings_for(url, tmp_path)
    pool = await db.create_pool(settings, role="service", min_size=1, max_size=4)
    server = grpc.aio.server()
    channel = None
    try:
        if getattr(request, "param", True):
            files = support.write_dataset(tmp_path, "v1")
            async with pool.acquire() as conn:
                await conn.execute("INSERT INTO data_source (source_id, code, name, kind, priority, license, "
                    "redistribution_allowed) VALUES (gen_random_uuid(), 'synthetic', "
                    "'Authorized synthetic fixtures, not real Trefle data', 'external_dataset', 50, "
                    "'Synthetic test fixture permission only', true)")
                dataset = await datasets.register(conn, source="synthetic", adapter="trefle", name="Fixture v1",
                    version_label="v1", files=files, redistribution_allowed=True,
                    license="Synthetic test fixture permission only")
                job = await jobs.enqueue(conn, "import", dataset["dataset_id"], {})
            status, job = await support.run_claimed(pool, settings, job["job_id"])
            assert status == "succeeded", job["error_message"]
        catalog_pb2_grpc.add_CatalogServiceServicer_to_server(CatalogService(pool, settings), server)
        port = server.add_insecure_port("127.0.0.1:0")
        await server.start()
        channel = grpc.aio.insecure_channel(f"127.0.0.1:{port}")
        yield {"stub": catalog_pb2_grpc.CatalogServiceStub(channel), "pool": pool, "settings": settings}
    finally:
        if channel is not None:
            await channel.close()
        await server.stop(0)
        await pool.close()
        admin = await asyncpg.connect(support.test_database_url())
        try:
            await admin.execute(f'DROP DATABASE "{name}" WITH (FORCE)')
        finally:
            await admin.close()


async def expect(code, call):
    with pytest.raises(grpc.aio.AioRpcError) as error:
        await call
    assert error.value.code() == code, error.value.details()
    return json.loads(error.value.details())


def values(message):
    return {item.code: getattr(item, item.WhichOneof("value")) for item in message.properties}


async def plant_review(stub, plant_id, caller=ALICE):
    page = await stub.ListContributions(pb.ListContributionsRequest(plant_id=plant_id), metadata=caller())
    return next(c for c in page.contributions if c.status == "pending")


async def approve(stub, contribution):
    return await stub.ReviewContribution(pb.ReviewContributionRequest(
        id=contribution.id, expected_revision=contribution.revision, decision="approve"), metadata=MODERATOR())


async def publish(env):
    async with env["pool"].acquire() as conn:
        return await versioning.publish(conn)


@pytest.mark.parametrize("size", [None, 0, 123])
async def test_grpc_dataset_registration_preserves_expected_file_metadata(env, size):
    file = pb.DatasetFile(role="records", path="approved.csv", sha256="A" * 64)
    if size is not None:
        file.size_bytes = size
    result = await env["stub"].RegisterDataset(pb.RegisterDatasetRequest(
        source="official", adapter="treeline", name="Approved fixture", version_label="metadata", files=[file]),
        metadata=ADMIN())
    assert result.files[0].sha256 == "a" * 64
    async with env["pool"].acquire() as conn:
        stored = await conn.fetchval("SELECT files FROM dataset WHERE dataset_id = $1", uuid.UUID(result.id))
    assert stored[0]["sha256"] == "a" * 64
    assert ("size_bytes" in stored[0]) == (size is not None)
    if size is not None:
        assert stored[0]["size_bytes"] == size


@pytest.mark.parametrize("version_selector", ["label", "latest"])
async def test_list_and_search_explicit_versions_exclude_private_overlays(env, version_selector):
    stub = env["stub"]
    plants = await stub.ListPlants(pb.ListPlantsRequest(), metadata=ANONYMOUS())
    plant = next(p for p in plants.plants if p.scientific_name == "Malus domestica")
    contribution = await stub.CreateContribution(pb.CreateContributionRequest(
        plant_id=plant.id, kind="add_property", visibility="private",
        plant=pb.PlantContributionPayload(properties=[pb.PropertyInput(code="avg_height_cm", number=999)])),
        metadata=BOB())
    assert contribution.status == "private"
    version = plants.catalog_version if version_selector == "label" else "latest"
    for pinned in (False, True):
        selector = version if pinned else ""
        listed = await stub.ListPlants(pb.ListPlantsRequest(catalog_version=selector), metadata=BOB())
        searched = await stub.SearchPlants(pb.SearchPlantsRequest(
            query="Malus domestica", catalog_version=selector), metadata=BOB())
        for item in [next(p for p in listed.plants if p.id == plant.id),
                     next(r.plant for r in searched.results if r.plant.id == plant.id)]:
            assert values(item)["avg_height_cm"] == (values(plant)["avg_height_cm"] if pinned else 999)
            assert item.has_private_overlay is not pinned


async def test_mine_rejects_an_immutable_version_selector(env):
    await expect(grpc.StatusCode.INVALID_ARGUMENT, env["stub"].ListPlants(
        pb.ListPlantsRequest(scope=pb.PLANT_SCOPE_MINE, catalog_version="latest"), metadata=ALICE()))


@pytest.mark.parametrize("revision", [0, -1])
async def test_moderation_cannot_bypass_snapshot_revision(env, revision):
    stub = env["stub"]
    plant = await stub.CreatePlant(pb.CreatePlantRequest(
        scientific_name="Revision required", visibility="public"), metadata=ALICE())
    contribution = await plant_review(stub, plant.id)
    error = await expect(grpc.StatusCode.INVALID_ARGUMENT, stub.ReviewContribution(
        pb.ReviewContributionRequest(id=contribution.id, decision="approve", expected_revision=revision),
        metadata=MODERATOR()))
    assert error["reason"] == "review_revision_required"
    current = await stub.GetContribution(pb.GetContributionRequest(id=contribution.id), metadata=ALICE())
    assert current == contribution


async def test_history_does_not_publish_rejected_or_retracted_private_values(env):
    stub = env["stub"]
    plant = (await stub.ListPlants(pb.ListPlantsRequest(), metadata=ANONYMOUS())).plants[0]
    rejected = await stub.CreateContribution(pb.CreateContributionRequest(
        plant_id=plant.id, plant=pb.PlantContributionPayload(
            properties=[pb.PropertyInput(code="calories_per_kg", number=1234)])), metadata=ALICE())
    rejected = await stub.UpdateContribution(pb.UpdateContributionRequest(
        id=rejected.id, visibility="public", expected_revision=rejected.revision), metadata=ALICE())
    await stub.ReviewContribution(pb.ReviewContributionRequest(
        id=rejected.id, decision="reject", expected_revision=rejected.revision), metadata=MODERATOR())
    withdrawn = await stub.CreateContribution(pb.CreateContributionRequest(
        plant_id=plant.id, plant=pb.PlantContributionPayload(
            properties=[pb.PropertyInput(code="calories_per_kg", number=4321)])), metadata=BOB())
    await stub.DeleteContribution(pb.DeleteContributionRequest(id=withdrawn.id), metadata=BOB())
    # Model retained, formerly-private revisions with both non-public terminal states.
    async with env["pool"].acquire() as conn:
        await conn.execute("UPDATE plant_property_observation SET status = 'retracted' WHERE contribution_id = $1",
                           uuid.UUID(withdrawn.id))
    request = pb.GetPlantPropertyHistoryRequest(plant_id=plant.id, property="calories_per_kg", page_size=100)
    for caller in (ANONYMOUS, GUEST, PLANNING):
        assert not (await stub.GetPlantPropertyHistory(request, metadata=caller())).observations
    assert [o.number for o in (await stub.GetPlantPropertyHistory(request, metadata=ALICE())).observations] == [1234]
    assert [o.number for o in (await stub.GetPlantPropertyHistory(request, metadata=BOB())).observations] == [4321]
    assert {o.number for o in (await stub.GetPlantPropertyHistory(request, metadata=ADMIN())).observations} == {1234, 4321}
    # Moderation access follows the public submitted contribution, not status alone.
    assert [o.number for o in (await stub.GetPlantPropertyHistory(request, metadata=MODERATOR())).observations] == [1234]
    approved = await stub.CreateContribution(pb.CreateContributionRequest(
        plant_id=plant.id, visibility="public", plant=pb.PlantContributionPayload(
            properties=[pb.PropertyInput(code="calories_per_kg", number=555)])), metadata=BOB())
    await approve(stub, approved)
    public = await stub.GetPlantPropertyHistory(request, metadata=ANONYMOUS())
    assert [(o.number, o.status, o.source) for o in public.observations] == [(555, "active", "community")]
    # The pending user-source original is not public even after its contribution is approved.
    assert all(o.contribution_id == approved.id for o in public.observations)


async def test_pending_plant_edits_refresh_the_complete_review_and_revision(env):
    stub = env["stub"]
    plant = await stub.CreatePlant(pb.CreatePlantRequest(
        scientific_name="Review originalis", common_name="Original", family="Originalaceae", genus="Review",
        rank="species", visibility="public", properties=[pb.PropertyInput(code="avg_height_cm", number=100),
                                                         pb.PropertyInput(code="edible", boolean=True)]), metadata=ALICE())
    old = await plant_review(stub, plant.id)
    await stub.UpdatePlant(pb.UpdatePlantRequest(
        id=plant.id, expected_revision=plant.revision, scientific_name="Review mutata", common_name="Changed",
        family="Changedaceae", genus="Changed", clear_properties=["avg_height_cm"],
        set_properties=[pb.PropertyInput(code="calories_per_kg", number=700)]), metadata=ALICE())
    current = await stub.GetContribution(pb.GetContributionRequest(id=old.id), metadata=MODERATOR())
    assert current.revision > old.revision
    assert (current.plant.scientific_name, current.plant.common_name, current.plant.family, current.plant.genus) == (
        "Review mutata", "Changed", "Changedaceae", "Changed")
    assert values(current.plant) == {"edible": True, "calories_per_kg": 700}
    error = await expect(grpc.StatusCode.ABORTED, stub.ReviewContribution(pb.ReviewContributionRequest(
        id=old.id, expected_revision=old.revision, decision="approve"), metadata=MODERATOR()))
    assert error["reason"] == "revision_mismatch"
    await approve(stub, current)
    await publish(env)
    published = await stub.GetPlant(pb.GetPlantRequest(id=plant.id), metadata=ANONYMOUS())
    assert published.scientific_name == current.plant.scientific_name and published.rank == "species"
    assert values(published) == values(current.plant)
    assert all(item.verified for item in published.properties)


@pytest.mark.parametrize("drift", ["identity", "property", "status"])
async def test_approval_rejects_an_authoritative_snapshot_mismatch(env, drift):
    stub = env["stub"]
    plant = await stub.CreatePlant(pb.CreatePlantRequest(scientific_name="Review mismatch", visibility="public",
        properties=[pb.PropertyInput(code="avg_height_cm", number=100)]), metadata=ALICE())
    review = await plant_review(stub, plant.id)
    # Simulate stale content left by an older writer, without advancing the review revision.
    async with env["pool"].acquire() as conn:
        if drift == "identity":
            await conn.execute("UPDATE plant SET common_name = 'Unreviewed' WHERE plant_id = $1", uuid.UUID(plant.id))
        elif drift == "property":
            await conn.execute("UPDATE plant_property_observation SET value = '200'::jsonb WHERE plant_id = $1",
                               uuid.UUID(plant.id))
        else:
            await conn.execute("UPDATE plant_property_observation SET status = 'private' WHERE plant_id = $1",
                               uuid.UUID(plant.id))
    error = await expect(grpc.StatusCode.FAILED_PRECONDITION, approve(stub, review))
    assert error["reason"] == "review_content_changed"
    assert (await stub.GetContribution(pb.GetContributionRequest(id=review.id), metadata=ALICE())).status == "pending"


async def test_return_private_withdraw_and_resubmit_preserve_complete_owner_content(env):
    stub = env["stub"]
    plant = await stub.CreatePlant(pb.CreatePlantRequest(
        scientific_name="Review reversibilis", visibility="public",
        properties=[pb.PropertyInput(code="avg_height_cm", number=100), pb.PropertyInput(code="edible", boolean=True)]),
        metadata=ALICE())
    await approve(stub, await plant_review(stub, plant.id))
    await publish(env)
    plant = await stub.GetPlant(pb.GetPlantRequest(id=plant.id), metadata=ALICE())
    plant = await stub.UpdatePlant(pb.UpdatePlantRequest(
        id=plant.id, expected_revision=plant.revision, set_properties=[pb.PropertyInput(code="avg_height_cm", number=200)]),
        metadata=ALICE())
    correction = await plant_review(stub, plant.id)
    assert values(correction.plant) == {"avg_height_cm": 200, "edible": True}
    # The old published snapshot is unchanged while the new review is pending.
    pinned = await stub.GetPlant(pb.GetPlantRequest(id=plant.id, catalog_version="latest"), metadata=ALICE())
    assert values(pinned)["avg_height_cm"] == 100
    pinned_props = await stub.GetPlantProperties(pb.GetPlantPropertiesRequest(
        plant_id=plant.id, catalog_version=pinned.catalog_version), metadata=ALICE())
    pinned_profile = await stub.GetPlantProfile(pb.GetPlantProfileRequest(
        plant_id=plant.id, catalog_version=pinned.catalog_version), metadata=ALICE())
    pinned_batch = await stub.BatchGetPlants(pb.BatchGetPlantsRequest(
        ids=[plant.id], catalog_version=pinned.catalog_version), metadata=ALICE())
    pinned_profiles = await stub.BatchGetPlantProfiles(pb.BatchGetPlantProfilesRequest(
        plant_ids=[plant.id], catalog_version=pinned.catalog_version), metadata=ALICE())
    assert all(values(message) == {"avg_height_cm": 100, "edible": True}
               for message in (pinned_props, pinned_profile, pinned_batch.plants[0], pinned_profiles.profiles[0]))
    live_profile = await stub.GetPlantProfile(pb.GetPlantProfileRequest(plant_id=plant.id), metadata=ALICE())
    assert values(live_profile)["avg_height_cm"] == 200 and not live_profile.catalog_version
    private = await stub.UpdateContribution(pb.UpdateContributionRequest(
        id=correction.id, expected_revision=correction.revision, visibility="private"), metadata=ALICE())
    assert private.status == "private" and values(private.plant) == values(correction.plant)
    for caller in (BOB, MODERATOR, ANONYMOUS):
        await expect(grpc.StatusCode.NOT_FOUND, stub.GetContribution(pb.GetContributionRequest(id=private.id), metadata=caller()))
    resubmitted = await stub.UpdateContribution(pb.UpdateContributionRequest(
        id=private.id, expected_revision=private.revision, visibility="public"), metadata=ALICE())
    assert values(resubmitted.plant) == values(private.plant)
    await stub.DeleteContribution(pb.DeleteContributionRequest(id=resubmitted.id), metadata=ALICE())
    live = await stub.GetPlant(pb.GetPlantRequest(id=plant.id), metadata=ALICE())
    assert live.visibility == "private" and values(live) == {"avg_height_cm": 200, "edible": True}
    await stub.UpdatePlant(pb.UpdatePlantRequest(id=plant.id, visibility="public", expected_revision=live.revision),
                           metadata=ALICE())
    current = await plant_review(stub, plant.id)
    assert current.id != correction.id and values(current.plant) == values(live)
    await approve(stub, current)
    await publish(env)
    assert values(await stub.GetPlant(pb.GetPlantRequest(id=plant.id), metadata=ANONYMOUS())) == values(live)


async def test_update_plant_withdraws_pending_review_and_invalidates_old_revision(env):
    stub = env["stub"]
    plant = await stub.CreatePlant(pb.CreatePlantRequest(scientific_name="Review withdrawa", visibility="public"),
                                   metadata=ALICE())
    review = await plant_review(stub, plant.id)
    await stub.UpdatePlant(pb.UpdatePlantRequest(id=plant.id, visibility="private", expected_revision=plant.revision),
                           metadata=ALICE())
    closed = await stub.GetContribution(pb.GetContributionRequest(id=review.id), metadata=ALICE())
    assert closed.status == "withdrawn" and closed.revision > review.revision
    await expect(grpc.StatusCode.NOT_FOUND, stub.GetContribution(pb.GetContributionRequest(id=review.id), metadata=MODERATOR()))
    await expect(grpc.StatusCode.FAILED_PRECONDITION, approve(stub, review))


async def test_user_plant_review_never_promotes_third_party_private_observations(env):
    stub = env["stub"]
    plant = await stub.CreatePlant(pb.CreatePlantRequest(
        scientific_name="Review exclusiva", visibility="public",
        properties=[pb.PropertyInput(code="avg_height_cm", number=100)]), metadata=ALICE())
    await approve(stub, await plant_review(stub, plant.id))
    await publish(env)
    foreign = await stub.CreateContribution(pb.CreateContributionRequest(
        plant_id=plant.id, plant=pb.PlantContributionPayload(
            properties=[pb.PropertyInput(code="calories_per_kg", number=4321)])), metadata=BOB())
    # Even an unrelated public submission must not be approved with the owner's review.
    foreign_pending = await stub.CreateContribution(pb.CreateContributionRequest(
        plant_id=plant.id, visibility="public", plant=pb.PlantContributionPayload(
            properties=[pb.PropertyInput(code="edible", boolean=True)])), metadata=BOB())
    plant = await stub.GetPlant(pb.GetPlantRequest(id=plant.id), metadata=ALICE())
    assert values(plant) == {"avg_height_cm": 100}
    await stub.UpdatePlant(pb.UpdatePlantRequest(id=plant.id, expected_revision=plant.revision, common_name="Own edit"),
                           metadata=ALICE())
    own_review = await plant_review(stub, plant.id)
    assert values(own_review.plant) == {"avg_height_cm": 100}
    await approve(stub, own_review)
    await publish(env)
    published = await stub.GetPlant(pb.GetPlantRequest(id=plant.id), metadata=ANONYMOUS())
    assert values(published) == {"avg_height_cm": 100}
    assert (await stub.GetContribution(pb.GetContributionRequest(id=foreign.id), metadata=BOB())).status == "private"
    assert (await stub.GetContribution(pb.GetContributionRequest(id=foreign_pending.id), metadata=BOB())).status == "pending"


async def test_site_contributions_with_plant_filter_are_validation_errors(env):
    stub = env["stub"]
    for scope, caller in (("mine", ALICE), ("public", ANONYMOUS), ("review_queue", MODERATOR)):
        error = await expect(grpc.StatusCode.INVALID_ARGUMENT, stub.ListContributions(pb.ListContributionsRequest(
            type="site", plant_id=str(uuid.uuid4()), scope=scope), metadata=caller()))
        assert error["details"][0]["path"] == "plant_id"


@pytest.mark.parametrize("env", [False, True], indirect=True, ids=["no-published-version", "published-version"])
async def test_private_plant_read_rpcs_are_authorized_live_and_never_version_fallbacks(env):
    stub = env["stub"]
    plant = await stub.CreatePlant(pb.CreatePlantRequest(
        scientific_name="Privata propria", properties=[pb.PropertyInput(code="avg_height_cm", number=150)]), metadata=ALICE())
    other = await stub.CreatePlant(pb.CreatePlantRequest(
        scientific_name="Privata aliena", properties=[pb.PropertyInput(code="avg_height_cm", number=999)]), metadata=BOB())
    for caller in (ALICE, ADMIN):
        props = await stub.GetPlantProperties(pb.GetPlantPropertiesRequest(plant_id=plant.id), metadata=caller())
        profile = await stub.GetPlantProfile(pb.GetPlantProfileRequest(plant_id=plant.id), metadata=caller())
        batch = await stub.BatchGetPlants(pb.BatchGetPlantsRequest(ids=[plant.id]), metadata=caller())
        profiles = await stub.BatchGetPlantProfiles(pb.BatchGetPlantProfilesRequest(plant_ids=[plant.id]), metadata=caller())
        assert values(props) == values(profile) == values(batch.plants[0]) == values(profiles.profiles[0]) == {"avg_height_cm": 150}
        assert any(o.selected and o.number == 150 for o in props.observations)
        assert not any((props.catalog_version, profile.catalog_version, batch.catalog_version,
                        batch.plants[0].catalog_version, profiles.catalog_version, profiles.profiles[0].catalog_version))
    for caller in (BOB, MODERATOR, ANONYMOUS, GUEST, PLANNING):
        await expect(grpc.StatusCode.NOT_FOUND, stub.GetPlantProperties(pb.GetPlantPropertiesRequest(plant_id=plant.id), metadata=caller()))
        await expect(grpc.StatusCode.NOT_FOUND, stub.GetPlantProfile(pb.GetPlantProfileRequest(plant_id=plant.id), metadata=caller()))
        hidden = await stub.BatchGetPlants(pb.BatchGetPlantsRequest(ids=[plant.id]), metadata=caller())
        hidden_profiles = await stub.BatchGetPlantProfiles(pb.BatchGetPlantProfilesRequest(plant_ids=[plant.id]), metadata=caller())
        assert not hidden.plants and list(hidden.missing_ids) == [plant.id]
        assert not hidden_profiles.profiles and list(hidden_profiles.missing_ids) == [plant.id]
    # Alice's own plant remains available even without a published catalog; Bob's stays missing.
    batch = await stub.BatchGetPlants(pb.BatchGetPlantsRequest(ids=[plant.id, other.id]), metadata=ALICE())
    profiles = await stub.BatchGetPlantProfiles(pb.BatchGetPlantProfilesRequest(plant_ids=[plant.id, other.id]), metadata=ALICE())
    assert [p.id for p in batch.plants] == [plant.id] and list(batch.missing_ids) == [other.id]
    assert [p.plant_id for p in profiles.profiles] == [plant.id] and list(profiles.missing_ids) == [other.id]
    for version in ("v1", "latest", "v999"):
        for caller in (ALICE, ADMIN):
            await expect(grpc.StatusCode.NOT_FOUND, stub.GetPlant(pb.GetPlantRequest(id=plant.id, catalog_version=version), metadata=caller()))
            await expect(grpc.StatusCode.NOT_FOUND, stub.GetPlantProperties(pb.GetPlantPropertiesRequest(
                plant_id=plant.id, catalog_version=version), metadata=caller()))
            await expect(grpc.StatusCode.NOT_FOUND, stub.GetPlantProfile(pb.GetPlantProfileRequest(
                plant_id=plant.id, catalog_version=version), metadata=caller()))
    # Invalid versions must not silently become live reads either.
    await expect(grpc.StatusCode.INVALID_ARGUMENT, stub.GetPlantProfile(pb.GetPlantProfileRequest(
        plant_id=plant.id, catalog_version="not-a-version"), metadata=ALICE()))


async def test_mixed_batches_label_live_items_and_keep_explicit_pins_immutable(env):
    stub = env["stub"]
    imported = (await stub.ListPlants(pb.ListPlantsRequest(), metadata=ANONYMOUS())).plants[0]
    private = await stub.CreatePlant(pb.CreatePlantRequest(scientific_name="Privata mixta"), metadata=ALICE())
    mixed = await stub.BatchGetPlants(pb.BatchGetPlantsRequest(ids=[private.id, imported.id]), metadata=ALICE())
    profiles = await stub.BatchGetPlantProfiles(pb.BatchGetPlantProfilesRequest(
        plant_ids=[private.id, imported.id]), metadata=ALICE())
    assert not mixed.catalog_version and not profiles.catalog_version
    assert [p.catalog_version for p in mixed.plants] == ["", "v1"]
    assert [p.catalog_version for p in profiles.profiles] == ["", "v1"]
    for version in ("v1", "latest"):
        pinned = await stub.BatchGetPlants(pb.BatchGetPlantsRequest(
            ids=[private.id, imported.id], catalog_version=version), metadata=ALICE())
        profiles = await stub.BatchGetPlantProfiles(pb.BatchGetPlantProfilesRequest(
            plant_ids=[private.id, imported.id], catalog_version=version), metadata=ALICE())
        assert pinned.catalog_version == profiles.catalog_version == "v1"
        assert list(pinned.missing_ids) == list(profiles.missing_ids) == [private.id]
        assert [p.id for p in pinned.plants] == [imported.id]
    await stub.CreateContribution(pb.CreateContributionRequest(
        plant_id=imported.id, plant=pb.PlantContributionPayload(
            properties=[pb.PropertyInput(code="calories_per_kg", number=1234)])), metadata=ALICE())
    live_overlay = await stub.GetPlant(pb.GetPlantRequest(id=imported.id), metadata=ALICE())
    assert live_overlay.has_private_overlay
    pinned = await stub.BatchGetPlants(pb.BatchGetPlantsRequest(ids=[imported.id], catalog_version="v1"), metadata=ALICE())
    assert not pinned.plants[0].has_private_overlay and "calories_per_kg" not in values(pinned.plants[0])


async def test_private_submission_and_contribution_replacement_use_full_snapshots(env):
    stub = env["stub"]
    initial = await stub.CreateContribution(pb.CreateContributionRequest(
        plant=pb.PlantContributionPayload(scientific_name="Review integra", common_name="Initial",
            reference="Synthetic fixture citation", properties=[pb.PropertyInput(code="avg_height_cm", number=100),
                                                               pb.PropertyInput(code="edible", boolean=True)])), metadata=ALICE())
    # Editing through the plant API updates the same private review, not a second review.
    await stub.UpdatePlant(pb.UpdatePlantRequest(id=initial.plant_id, visibility="public"), metadata=ALICE())
    submitted = await plant_review(stub, initial.plant_id)
    assert submitted.id == initial.id and submitted.revision > initial.revision
    assert values(submitted.plant) == {"avg_height_cm": 100, "edible": True}
    assert submitted.plant.reference == "Synthetic fixture citation"
    replaced = await stub.UpdateContribution(pb.UpdateContributionRequest(
        id=submitted.id, expected_revision=submitted.revision,
        plant=pb.PlantContributionPayload(scientific_name="Review integra", common_name="Replacement",
            properties=[pb.PropertyInput(code="avg_height_cm", number=300)])), metadata=ALICE())
    assert replaced.revision == submitted.revision + 1 and values(replaced.plant) == {"avg_height_cm": 300}
    await expect(grpc.StatusCode.ABORTED, approve(stub, submitted))
    await approve(stub, replaced)
    await publish(env)
    published = await stub.GetPlant(pb.GetPlantRequest(id=initial.plant_id), metadata=ANONYMOUS())
    assert published.common_name == "Replacement" and values(published) == {"avg_height_cm": 300}


async def test_pending_user_plants_allow_reviewers_but_not_unrelated_callers(env):
    stub = env["stub"]
    plant = await stub.CreatePlant(pb.CreatePlantRequest(
        scientific_name="Review moderanda", visibility="public",
        properties=[pb.PropertyInput(code="avg_height_cm", number=100)]), metadata=ALICE())
    for caller in (ALICE, MODERATOR, ADMIN):
        props = await stub.GetPlantProperties(pb.GetPlantPropertiesRequest(plant_id=plant.id), metadata=caller())
        profile = await stub.GetPlantProfile(pb.GetPlantProfileRequest(plant_id=plant.id), metadata=caller())
        assert values(props) == values(profile) == {"avg_height_cm": 100}
        assert not props.catalog_version and not profile.catalog_version
    for caller in (BOB, GUEST, ANONYMOUS, PLANNING):
        await expect(grpc.StatusCode.NOT_FOUND, stub.GetPlantProfile(pb.GetPlantProfileRequest(plant_id=plant.id), metadata=caller()))
    own = await stub.CreatePlant(pb.CreatePlantRequest(scientific_name="Review propria", visibility="public"), metadata=MODERATOR())
    review = await plant_review(stub, own.id, caller=MODERATOR)
    await expect(grpc.StatusCode.PERMISSION_DENIED, approve(stub, review))
    assert (await stub.ReviewContribution(pb.ReviewContributionRequest(
        id=review.id, expected_revision=review.revision, decision="approve"), metadata=ADMIN())).status == "approved"


async def test_concurrent_owner_edit_and_review_never_approve_unreviewed_content(env):
    stub = env["stub"]
    plant = await stub.CreatePlant(pb.CreatePlantRequest(
        scientific_name="Review concurrenta", visibility="public",
        properties=[pb.PropertyInput(code="avg_height_cm", number=100)]), metadata=ALICE())
    old = await plant_review(stub, plant.id)
    results = await asyncio.wait_for(asyncio.gather(
        stub.UpdatePlant(pb.UpdatePlantRequest(id=plant.id, set_properties=[pb.PropertyInput(code="avg_height_cm", number=200)]), metadata=ALICE()),
        stub.ReviewContribution(pb.ReviewContributionRequest(id=old.id, expected_revision=old.revision, decision="approve"), metadata=MODERATOR()),
        return_exceptions=True), timeout=10)
    assert not isinstance(results[0], BaseException), results[0]
    if isinstance(results[1], grpc.aio.AioRpcError):
        assert results[1].code() == grpc.StatusCode.ABORTED
        assert (await stub.GetContribution(pb.GetContributionRequest(id=old.id), metadata=ALICE())).status == "pending"
    else:
        assert not isinstance(results[1], BaseException), results[1]
        assert results[1].status == "approved" and values(results[1].plant) == {"avg_height_cm": 100}
        current = await plant_review(stub, plant.id)
        assert current.id != old.id and values(current.plant) == {"avg_height_cm": 200}


async def test_verified_user_plant_contribution_overlays_are_caller_specific_and_read_only(env):
    import hashlib
    from farmplan_catalog.resolution import canonical_json

    stub = env["stub"]
    plant = await stub.CreatePlant(pb.CreatePlantRequest(
        scientific_name="Personalis publica", visibility="public",
        properties=[pb.PropertyInput(code="avg_height_cm", number=100)]), metadata=ALICE())
    await approve(stub, await plant_review(stub, plant.id))
    version = await publish(env)
    async with env["pool"].acquire() as conn:
        shared = await conn.fetchrow("SELECT profile, profile_hash FROM plant WHERE plant_id = $1", uuid.UUID(plant.id))
        frozen = await conn.fetchrow("SELECT profile, profile_hash FROM plant_version WHERE plant_id = $1 "
                                    "AND valid_to_seq IS NULL", uuid.UUID(plant.id))
    for kind in ("add_property", "correction"):
        error = await expect(grpc.StatusCode.INVALID_ARGUMENT, stub.CreateContribution(pb.CreateContributionRequest(
            plant_id=plant.id, kind=kind, plant=pb.PlantContributionPayload(
                properties=[pb.PropertyInput(code="calories_per_kg", number=999)])), metadata=ALICE()))
        assert error["reason"] == "own_plant"
    private = await stub.CreateContribution(pb.CreateContributionRequest(
        plant_id=plant.id, plant=pb.PlantContributionPayload(
            properties=[pb.PropertyInput(code="avg_height_cm", number=900),
                        pb.PropertyInput(code="calories_per_kg", number=4321)])), metadata=BOB())
    for height, calories in ((900, 4321), (901, 5432)):
        if height == 901:
            private = await stub.UpdateContribution(pb.UpdateContributionRequest(
                id=private.id, expected_revision=private.revision, plant=pb.PlantContributionPayload(
                    properties=[pb.PropertyInput(code="avg_height_cm", number=height),
                                pb.PropertyInput(code="calories_per_kg", number=calories)])), metadata=BOB())
        expected = {"avg_height_cm": height, "calories_per_kg": calories}
        own = await stub.GetPlant(pb.GetPlantRequest(id=plant.id), metadata=BOB())
        props = await stub.GetPlantProperties(pb.GetPlantPropertiesRequest(plant_id=plant.id), metadata=BOB())
        profile = await stub.GetPlantProfile(pb.GetPlantProfileRequest(plant_id=plant.id), metadata=BOB())
        batch = await stub.BatchGetPlants(pb.BatchGetPlantsRequest(ids=[plant.id]), metadata=BOB())
        profiles = await stub.BatchGetPlantProfiles(pb.BatchGetPlantProfilesRequest(plant_ids=[plant.id]), metadata=BOB())
        assert all(values(message) == expected for message in (own, props, profile, batch.plants[0], profiles.profiles[0]))
        assert own.has_private_overlay and batch.plants[0].has_private_overlay
        assert not any((own.catalog_version, props.catalog_version, profile.catalog_version,
                        batch.catalog_version, profiles.catalog_version))
        assert {o.number for o in props.observations if o.selected} == {height, calories}
        assert all(o.status == "active" or o.contribution_id == private.id for o in props.observations)
        document = {**frozen["profile"], "properties": dict(frozen["profile"]["properties"])}
        for item in profile.properties:
            document["properties"][item.code] = {
                "value": expected[item.code], "unit": item.unit or None, "source": item.source,
                "observation_id": int(item.observation_id), "alternatives": item.alternative_count,
                "verified": item.verified}
        document["unknown"] = list(profile.unknown_properties)
        document["sources"] = list(profile.sources)
        assert profile.profile_hash == profiles.profiles[0].profile_hash == hashlib.sha256(
            canonical_json(document).encode("utf-8")).hexdigest()
        for caller in (ALICE, ADMIN, MODERATOR, ANONYMOUS, GUEST, PLANNING):
            public = await stub.GetPlant(pb.GetPlantRequest(id=plant.id), metadata=caller())
            public_props = await stub.GetPlantProperties(pb.GetPlantPropertiesRequest(plant_id=plant.id), metadata=caller())
            public_profile = await stub.GetPlantProfile(pb.GetPlantProfileRequest(plant_id=plant.id), metadata=caller())
            assert values(public) == values(public_props) == values(public_profile) == {"avg_height_cm": 100}
            assert not public.has_private_overlay
            assert all(o.status == "active" for o in public_props.observations)
            assert public_profile.profile_hash == shared["profile_hash"]
        for pin in (version["label"], "latest"):
            pinned = await stub.GetPlant(pb.GetPlantRequest(id=plant.id, catalog_version=pin), metadata=BOB())
            pinned_props = await stub.GetPlantProperties(pb.GetPlantPropertiesRequest(
                plant_id=plant.id, catalog_version=pin), metadata=BOB())
            pinned_profile = await stub.GetPlantProfile(pb.GetPlantProfileRequest(
                plant_id=plant.id, catalog_version=pin), metadata=BOB())
            pinned_batch = await stub.BatchGetPlants(pb.BatchGetPlantsRequest(
                ids=[plant.id], catalog_version=pin), metadata=BOB())
            pinned_profiles = await stub.BatchGetPlantProfiles(pb.BatchGetPlantProfilesRequest(
                plant_ids=[plant.id], catalog_version=pin), metadata=BOB())
            assert all(values(m) == {"avg_height_cm": 100} for m in (
                pinned, pinned_props, pinned_profile, pinned_batch.plants[0], pinned_profiles.profiles[0]))
            assert not pinned.has_private_overlay and not pinned_batch.plants[0].has_private_overlay
            assert pinned_profile.profile_hash == frozen["profile_hash"]
            assert all(o.status == "active" for o in pinned_props.observations)
        async with env["pool"].acquire() as conn:
            assert await conn.fetchrow("SELECT profile, profile_hash FROM plant WHERE plant_id = $1",
                                       uuid.UUID(plant.id)) == shared
            assert await conn.fetchrow("SELECT profile, profile_hash FROM plant_version WHERE plant_id = $1 "
                                       "AND valid_to_seq IS NULL", uuid.UUID(plant.id)) == frozen


async def test_verified_owner_live_profile_includes_only_own_retained_private_values(env):
    stub = env["stub"]
    plant = await stub.CreatePlant(pb.CreatePlantRequest(
        scientific_name="Personalis propria", visibility="public",
        properties=[pb.PropertyInput(code="avg_height_cm", number=100)]), metadata=ALICE())
    await approve(stub, await plant_review(stub, plant.id))
    await publish(env)
    # Model retained private owner observations from an older writer. The public API
    # still forbids owners from submitting contributions on their own user plant.
    async with env["pool"].acquire() as conn:
        async with conn.transaction():
            await writes.write_observation(conn, uuid.UUID(plant.id), uuid.UUID(ALICE_ID),
                {"code": "avg_height_cm", "value": 200, "unit": "cm"}, "private")
            await writes.flag_and_resolve(conn, uuid.UUID(plant.id))
        shared_hash = await conn.fetchval("SELECT profile_hash FROM plant WHERE plant_id = $1", uuid.UUID(plant.id))
    await stub.CreateContribution(pb.CreateContributionRequest(
        plant_id=plant.id, plant=pb.PlantContributionPayload(
            properties=[pb.PropertyInput(code="calories_per_kg", number=4321)])), metadata=BOB())
    own = await stub.GetPlantProfile(pb.GetPlantProfileRequest(plant_id=plant.id), metadata=ALICE())
    own_props = await stub.GetPlantProperties(pb.GetPlantPropertiesRequest(plant_id=plant.id), metadata=ALICE())
    assert values(own) == values(own_props) == {"avg_height_cm": 200}
    assert own.profile_hash != shared_hash and not own.catalog_version
    assert {o.number for o in own_props.observations if o.selected} == {200}
    assert all(o.code == "avg_height_cm" for o in own_props.observations)
    for caller in (ADMIN, MODERATOR, ANONYMOUS):
        profile = await stub.GetPlantProfile(pb.GetPlantProfileRequest(plant_id=plant.id), metadata=caller())
        props = await stub.GetPlantProperties(pb.GetPlantPropertiesRequest(plant_id=plant.id), metadata=caller())
        assert values(profile) == values(props) == {"avg_height_cm": 100}
        assert all(o.status == "active" for o in props.observations)
        assert profile.profile_hash == shared_hash
    for caller in (ALICE, BOB):
        pinned = await stub.GetPlantProfile(pb.GetPlantProfileRequest(plant_id=plant.id, catalog_version="latest"), metadata=caller())
        assert values(pinned) == {"avg_height_cm": 100} and pinned.profile_hash == shared_hash
