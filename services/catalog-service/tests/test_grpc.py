"""gRPC loopback tests: a real aio server over a PostgreSQL database with fixture data.

Module tests share state and run in file order.
"""
import json
from functools import partial

import grpc
import pytest
import pytest_asyncio
from catalog.v1 import catalog_pb2, catalog_pb2_grpc

from farmplan_catalog import datasets, db, jobs
from farmplan_catalog.service import CatalogService

import support
from support import ADMIN_ID, ALICE_ID, BOB_ID, GUEST_ID, MODERATOR_ID, metadata

pytestmark = pytest.mark.asyncio(loop_scope="session")
ALICE = partial(metadata, ALICE_ID)
BOB = partial(metadata, BOB_ID)
ADMIN = partial(metadata, ADMIN_ID, role="admin")
MODERATOR = partial(metadata, MODERATOR_ID, role="moderator")
GUEST = partial(metadata, GUEST_ID, account_type="guest", role="guest")
PLANNING = partial(metadata, "planning-service", account_type="service", role="service", service="planning-service")
ANONYMOUS = partial(metadata, "anonymous", account_type="anonymous", role="anonymous")


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def env(tmp_path_factory):
    url = await support.fresh_database("farmplan_catalog_test_grpc")
    root = tmp_path_factory.mktemp("datasets")
    settings = support.settings_for(url, root, CATALOG_DEFAULT_PAGE_SIZE=2, CATALOG_MAX_PAGE_SIZE=5)
    pool = await db.create_pool(settings, role="service", min_size=1, max_size=8)
    files = support.write_dataset(root, "v1")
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
    server = grpc.aio.server()
    catalog_pb2_grpc.add_CatalogServiceServicer_to_server(CatalogService(pool, settings), server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    channel = grpc.aio.insecure_channel(f"127.0.0.1:{port}")
    yield {"stub": catalog_pb2_grpc.CatalogServiceStub(channel), "pool": pool, "settings": settings, "root": root}
    await channel.close()
    await server.stop(0)
    await pool.close()


async def expect(code, call):
    with pytest.raises(grpc.aio.AioRpcError) as error:
        await call
    assert error.value.code() == code, error.value.details()
    return json.loads(error.value.details())


async def test_unauthenticated_and_forbidden_calls(env):
    stub = env["stub"]
    await expect(grpc.StatusCode.UNAUTHENTICATED, stub.ListPlants(catalog_pb2.ListPlantsRequest()))
    forged = (("x-farmplan-caller", "v1.e30.invalid"),)
    await expect(grpc.StatusCode.UNAUTHENTICATED, stub.ListPlants(catalog_pb2.ListPlantsRequest(), metadata=forged))
    for md in (ALICE, GUEST, MODERATOR, PLANNING):
        await expect(grpc.StatusCode.PERMISSION_DENIED, stub.ListDatasets(catalog_pb2.ListDatasetsRequest(), metadata=md()))
    await expect(grpc.StatusCode.PERMISSION_DENIED,
                 stub.CreatePlant(catalog_pb2.CreatePlantRequest(scientific_name="X y"), metadata=GUEST()))


async def test_delayed_rpcs_refresh_callers_but_still_reject_expired_tokens(env, monkeypatch):
    from types import SimpleNamespace
    from farmplan_catalog import auth

    clock = [1_700_000_000]
    monkeypatch.setattr(auth, "time", SimpleNamespace(time=lambda: clock[0]))
    stale = ADMIN()
    clock[0] += 600
    stub = env["stub"]
    await expect(grpc.StatusCode.UNAUTHENTICATED, stub.ListDataSources(
        catalog_pb2.ListDataSourcesRequest(), metadata=stale))
    response = await stub.ListDataSources(catalog_pb2.ListDataSourcesRequest(), metadata=ADMIN())
    assert response.sources
    await expect(grpc.StatusCode.PERMISSION_DENIED, stub.ListDataSources(
        catalog_pb2.ListDataSourcesRequest(), metadata=ALICE()))
    public = await stub.ListPlants(catalog_pb2.ListPlantsRequest(), metadata=ANONYMOUS())
    assert public.plants


async def test_anonymous_callers_read_the_published_catalog_only(env):
    stub = env["stub"]
    listed = await stub.ListPlants(catalog_pb2.ListPlantsRequest(page_size=5, include_total=True), metadata=ANONYMOUS())
    assert len(listed.plants) == 5 and listed.total_count == 6 and listed.catalog_version == "v1"
    assert not any(p.origin == "user" for p in listed.plants)
    plant = await stub.GetPlant(catalog_pb2.GetPlantRequest(id=listed.plants[0].id), metadata=ANONYMOUS())
    assert plant.id == listed.plants[0].id and not plant.has_private_overlay
    search = await stub.SearchPlants(catalog_pb2.SearchPlantsRequest(query="quercus"), metadata=ANONYMOUS())
    assert search.results[0].plant.scientific_name == "Quercus robur"
    await stub.GetPlantProfile(catalog_pb2.GetPlantProfileRequest(plant_id=plant.id), metadata=ANONYMOUS())
    await stub.GetLatestCatalogVersion(catalog_pb2.GetLatestCatalogVersionRequest(), metadata=ANONYMOUS())
    await stub.ListPlantProperties(catalog_pb2.ListPlantPropertiesRequest(), metadata=ANONYMOUS())
    # A continuation token issued to an anonymous caller is not valid for a signed-in user.
    page = await stub.ListPlants(catalog_pb2.ListPlantsRequest(page_size=2), metadata=ANONYMOUS())
    await expect(grpc.StatusCode.INVALID_ARGUMENT,
                 stub.ListPlants(catalog_pb2.ListPlantsRequest(page_size=2, page_token=page.next_page_token), metadata=ALICE()))
    for call in (stub.CreatePlant(catalog_pb2.CreatePlantRequest(scientific_name="X y"), metadata=ANONYMOUS()),
                 stub.ListPlants(catalog_pb2.ListPlantsRequest(scope=catalog_pb2.PLANT_SCOPE_MINE), metadata=ANONYMOUS()),
                 stub.ListDatasets(catalog_pb2.ListDatasetsRequest(), metadata=ANONYMOUS()),
                 stub.ListContributions(catalog_pb2.ListContributionsRequest(scope="mine"), metadata=ANONYMOUS()),
                 stub.ListContributions(catalog_pb2.ListContributionsRequest(scope="review_queue"), metadata=ANONYMOUS())):
        await expect(grpc.StatusCode.PERMISSION_DENIED, call)
    public = await stub.ListContributions(catalog_pb2.ListContributionsRequest(scope="public"), metadata=ANONYMOUS())
    assert all(c.status == "approved" and c.visibility == "public" for c in public.contributions)


async def test_keyset_pagination_walks_all_pages_without_duplicates(env):
    stub = env["stub"]
    seen, token, pages = [], "", 0
    while True:
        response = await stub.ListPlants(catalog_pb2.ListPlantsRequest(page_token=token, include_total=True), metadata=ALICE())
        assert response.catalog_version == "v1" and response.page_size == 2 and response.total_count == 6
        seen += [p.scientific_name for p in response.plants]
        pages += 1
        if not response.has_more:
            assert response.next_page_token == ""
            break
        token = response.next_page_token
    assert pages == 3 and len(seen) == len(set(seen)) == 6
    assert seen == sorted(seen, key=lambda s: s.lower().replace("×", "x"))
    descending = await stub.ListPlants(catalog_pb2.ListPlantsRequest(order_by="-scientific_name", page_size=5),
                                       metadata=ALICE())
    assert [p.scientific_name for p in descending.plants] == list(reversed(seen))[:5]


async def test_page_tokens_are_bound_to_filter_scope_and_signature(env):
    stub = env["stub"]
    first = await stub.ListPlants(catalog_pb2.ListPlantsRequest(), metadata=ALICE())
    token = first.next_page_token
    other_filter = catalog_pb2.ListPlantsRequest(page_token=token, filter=catalog_pb2.PlantFilter(families=["Rosaceae"]))
    error = await expect(grpc.StatusCode.INVALID_ARGUMENT, stub.ListPlants(other_filter, metadata=ALICE()))
    assert error["reason"] == "invalid_page_token"
    await expect(grpc.StatusCode.INVALID_ARGUMENT, stub.ListPlants(catalog_pb2.ListPlantsRequest(page_token=token),
                                                                   metadata=BOB()))
    await expect(grpc.StatusCode.INVALID_ARGUMENT,
                 stub.ListPlants(catalog_pb2.ListPlantsRequest(page_token=token[:-3] + "abc"), metadata=ALICE()))
    await expect(grpc.StatusCode.INVALID_ARGUMENT,
                 stub.SearchPlants(catalog_pb2.SearchPlantsRequest(query="malus", page_token=token), metadata=ALICE()))
    await expect(grpc.StatusCode.INVALID_ARGUMENT, stub.ListPlants(catalog_pb2.ListPlantsRequest(page_size=6),
                                                                   metadata=ALICE()))


async def test_filters(env):
    stub = env["stub"]

    async def names(flt):
        response = await stub.ListPlants(catalog_pb2.ListPlantsRequest(filter=flt, page_size=5), metadata=ALICE())
        return {p.scientific_name for p in response.plants}

    assert await names(catalog_pb2.PlantFilter(families=["rosaceae"])) == {"Malus domestica", "Pyrus communis"}
    assert await names(catalog_pb2.PlantFilter(
        ranges=[catalog_pb2.RangeFilter(property="max_height_cm", min=2000)])) == {"Robinia pseudoacacia", "Quercus robur"}
    assert await names(catalog_pb2.PlantFilter(
        values=[catalog_pb2.ValueFilter(property="nitrogen_fixation", any_of=["high"])])) == {"Robinia pseudoacacia"}
    assert "Allium cepa" not in await names(catalog_pb2.PlantFilter(has_properties=["max_height_cm"]))
    assert "Allium cepa" in await names(catalog_pb2.PlantFilter(missing_properties=["max_height_cm"]))
    assert await names(catalog_pb2.PlantFilter(native_region_codes=["ger"], families=["Fagaceae"])) == {"Quercus robur"}
    error = await expect(grpc.StatusCode.INVALID_ARGUMENT, stub.ListPlants(catalog_pb2.ListPlantsRequest(
        filter=catalog_pb2.PlantFilter(ranges=[catalog_pb2.RangeFilter(property="soil_texture", min=1)])), metadata=ALICE()))
    assert error["details"][0]["path"] == "filter.ranges[0].property"


async def test_search_exact_prefix_fulltext_and_fuzzy(env):
    stub = env["stub"]

    async def search(query, mode=catalog_pb2.SEARCH_MODE_AUTO):
        response = await stub.SearchPlants(catalog_pb2.SearchPlantsRequest(query=query, mode=mode, page_size=5),
                                           metadata=GUEST())
        return response

    exact = await search("Malus domestica")
    assert exact.results[0].plant.scientific_name == "Malus domestica" and exact.results[0].match_type == "exact"
    assert (await search("malu")).results[0].match_type == "prefix"
    common = await search("english oak")
    assert common.results[0].plant.scientific_name == "Quercus robur"
    typo = await search("quercus robr", catalog_pb2.SEARCH_MODE_FUZZY)
    assert typo.results and typo.results[0].plant.scientific_name == "Quercus robur"
    assert (await search("piperita")).results[0].plant.scientific_name == "Mentha × piperita"
    assert not (await search("zzqqxx")).results
    await expect(grpc.StatusCode.INVALID_ARGUMENT, search("a"))


async def test_search_pagination_is_stable(env):
    stub = env["stub"]
    seen, token = [], ""
    while True:
        response = await stub.SearchPlants(catalog_pb2.SearchPlantsRequest(query="ger", page_size=1, page_token=token,
                                                                           include_total=True), metadata=ALICE())
        seen += [r.plant.id for r in response.results]
        if not response.has_more:
            break
        token = response.next_page_token
    assert len(seen) == len(set(seen)) == response.total_count


async def test_get_batch_properties_history_sources(env):
    stub = env["stub"]
    page = await stub.ListPlants(catalog_pb2.ListPlantsRequest(filter=catalog_pb2.PlantFilter(genera=["malus"])),
                                 metadata=ALICE())
    apple_id = page.plants[0].id
    full = await stub.GetPlant(catalog_pb2.GetPlantRequest(id=apple_id), metadata=ALICE())
    assert full.names and full.references and full.distributions and full.owner_id == ""
    values = {v.code: v for v in full.properties}
    assert values["abs_min_temp_c"].number == -30 and values["abs_min_temp_c"].unit == "degC"
    assert values["abs_min_temp_c"].source == "synthetic" and not values["abs_min_temp_c"].verified
    assert "opt_min_temp_c" in full.unknown_properties and "opt_min_temp_c" not in values
    assert values["edible_parts"].texts.values == ["fruits"]
    batch = await stub.BatchGetPlants(catalog_pb2.BatchGetPlantsRequest(
        ids=[apple_id, "00000000-0000-4000-8000-000000000999"]), metadata=PLANNING())
    assert [p.id for p in batch.plants] == [apple_id] and batch.missing_ids == ["00000000-0000-4000-8000-000000000999"]
    props = await stub.GetPlantProperties(catalog_pb2.GetPlantPropertiesRequest(
        plant_id=apple_id, categories=["environment"]), metadata=ALICE())
    assert all(p.category == "environment" for p in props.properties)
    assert any(o.selected and o.code == "abs_min_ph" for o in props.observations)
    assert json.loads(next(o for o in props.observations if o.code == "abs_min_temp_c").original_json)["unit"] == "degF"
    history = await stub.GetPlantPropertyHistory(catalog_pb2.GetPlantPropertyHistoryRequest(
        plant_id=apple_id, page_size=2), metadata=ALICE())
    assert len(history.observations) == 2 and history.has_more
    sources = await stub.GetPlantSources(catalog_pb2.GetPlantSourcesRequest(plant_id=apple_id), metadata=ALICE())
    synthetic = next(s for s in sources.sources if s.source.code == "synthetic")
    assert synthetic.observation_count > 0 and synthetic.source.redistribution_allowed
    assert any(r.id_type == "powo" for r in synthetic.references)
    registry = await stub.ListPlantProperties(catalog_pb2.ListPlantPropertiesRequest(), metadata=ALICE())
    assert len(registry.properties) == 85
    await expect(grpc.StatusCode.NOT_FOUND, stub.GetPlant(catalog_pb2.GetPlantRequest(
        id="00000000-0000-4000-8000-000000000999"), metadata=ALICE()))
    await expect(grpc.StatusCode.INVALID_ARGUMENT, stub.GetPlant(catalog_pb2.GetPlantRequest(id="nope"), metadata=ALICE()))


async def test_versions(env):
    stub = env["stub"]
    latest = await stub.GetLatestCatalogVersion(catalog_pb2.GetLatestCatalogVersionRequest(), metadata=GUEST())
    assert latest.label == "v1" and latest.is_latest and latest.plant_count == 6
    assert (await stub.GetCatalogVersion(catalog_pb2.GetCatalogVersionRequest(version="1"), metadata=GUEST())).label == "v1"
    listing = await stub.ListCatalogVersions(catalog_pb2.ListCatalogVersionsRequest(), metadata=GUEST())
    assert [v.label for v in listing.versions] == ["v1"]
    await expect(grpc.StatusCode.PERMISSION_DENIED, stub.ListCatalogVersions(
        catalog_pb2.ListCatalogVersionsRequest(statuses=["failed"]), metadata=GUEST()))
    await expect(grpc.StatusCode.NOT_FOUND, stub.GetCatalogVersion(catalog_pb2.GetCatalogVersionRequest(version="v9"),
                                                                    metadata=GUEST()))


async def test_user_plant_privacy_and_optimistic_concurrency(env):
    stub = env["stub"]
    created = await stub.CreatePlant(catalog_pb2.CreatePlantRequest(
        scientific_name="Hortus privatus", common_name="Secret herb",
        properties=[catalog_pb2.PropertyInput(code="avg_height_cm", number=1.5, unit="m")]), metadata=ALICE())
    assert created.origin == "user" and created.visibility == "private" and created.owner_id == ALICE_ID
    assert {v.code: v.number for v in created.properties}["avg_height_cm"] == 150
    await expect(grpc.StatusCode.NOT_FOUND, stub.GetPlant(catalog_pb2.GetPlantRequest(id=created.id), metadata=BOB()))
    mine = await stub.ListPlants(catalog_pb2.ListPlantsRequest(scope=catalog_pb2.PLANT_SCOPE_MINE), metadata=ALICE())
    assert [p.id for p in mine.plants] == [created.id]
    assert not (await stub.ListPlants(catalog_pb2.ListPlantsRequest(scope=catalog_pb2.PLANT_SCOPE_MINE),
                                      metadata=BOB())).plants
    await expect(grpc.StatusCode.PERMISSION_DENIED, stub.UpdatePlant(catalog_pb2.UpdatePlantRequest(
        id=created.id, common_name="Mine now"), metadata=BOB()))
    updated = await stub.UpdatePlant(catalog_pb2.UpdatePlantRequest(
        id=created.id, expected_revision=created.revision, clear_properties=["avg_height_cm"],
        set_properties=[catalog_pb2.PropertyInput(code="edible", boolean=True)]), metadata=ALICE())
    assert updated.revision == created.revision + 1
    assert "avg_height_cm" in updated.unknown_properties and {v.code for v in updated.properties} == {"edible"}
    error = await expect(grpc.StatusCode.ABORTED, stub.UpdatePlant(catalog_pb2.UpdatePlantRequest(
        id=created.id, expected_revision=created.revision, common_name="stale"), metadata=ALICE()))
    assert error["reason"] == "revision_mismatch"
    await expect(grpc.StatusCode.INVALID_ARGUMENT, stub.CreatePlant(catalog_pb2.CreatePlantRequest(
        scientific_name="Bad value", properties=[catalog_pb2.PropertyInput(code="abs_min_ph", number=20)]), metadata=ALICE()))
    deleted = await stub.DeletePlant(catalog_pb2.DeletePlantRequest(id=created.id), metadata=ALICE())
    assert deleted.deleted
    await expect(grpc.StatusCode.NOT_FOUND, stub.GetPlant(catalog_pb2.GetPlantRequest(id=created.id), metadata=ALICE()))


async def _run_pending_jobs(env):
    async with env["pool"].acquire() as conn:
        queued = await conn.fetch("SELECT job_id FROM catalog_job WHERE status = 'queued' ORDER BY created_at")
    for row in queued:
        await support.run_claimed(env["pool"], env["settings"], row["job_id"])


async def test_contribution_moderation_flow_publishes_verified_data(env):
    stub = env["stub"]
    page = await stub.ListPlants(catalog_pb2.ListPlantsRequest(filter=catalog_pb2.PlantFilter(genera=["pyrus"])),
                                 metadata=ALICE())
    pear = page.plants[0]
    # Private property contribution: only overlaid for its owner.
    private = await stub.CreateContribution(catalog_pb2.CreateContributionRequest(
        plant_id=pear.id, visibility="private", plant=catalog_pb2.PlantContributionPayload(
            properties=[catalog_pb2.PropertyInput(code="calories_per_kg", number=570)])), metadata=ALICE())
    assert private.status == "private" and private.kind == "add_property"
    alice_view = await stub.GetPlant(catalog_pb2.GetPlantRequest(id=pear.id), metadata=ALICE())
    bob_view = await stub.GetPlant(catalog_pb2.GetPlantRequest(id=pear.id), metadata=BOB())
    assert alice_view.has_private_overlay and "calories_per_kg" in {v.code for v in alice_view.properties}
    assert not bob_view.has_private_overlay and "calories_per_kg" in bob_view.unknown_properties
    await expect(grpc.StatusCode.NOT_FOUND, stub.GetContribution(catalog_pb2.GetContributionRequest(id=private.id),
                                                                  metadata=BOB()))
    # Public contribution goes through moderation.
    public = await stub.CreateContribution(catalog_pb2.CreateContributionRequest(
        plant_id=pear.id, visibility="public", kind="correction", plant=catalog_pb2.PlantContributionPayload(
            properties=[catalog_pb2.PropertyInput(code="avg_height_cm", number=800)], note="Measured")), metadata=BOB())
    assert public.status == "pending"
    queue = await stub.ListContributions(catalog_pb2.ListContributionsRequest(scope="review_queue"), metadata=MODERATOR())
    assert public.id in {c.id for c in queue.contributions} and private.id not in {c.id for c in queue.contributions}
    await expect(grpc.StatusCode.PERMISSION_DENIED, stub.ListContributions(
        catalog_pb2.ListContributionsRequest(scope="review_queue"), metadata=ALICE()))
    await expect(grpc.StatusCode.PERMISSION_DENIED, stub.ReviewContribution(catalog_pb2.ReviewContributionRequest(
        id=public.id, decision="approve"), metadata=ALICE()))
    reviewed = await stub.ReviewContribution(catalog_pb2.ReviewContributionRequest(
        id=public.id, decision="approve", note="ok", expected_revision=public.revision), metadata=MODERATOR())
    assert reviewed.status == "approved" and reviewed.verified and reviewed.reviewed_by == MODERATOR_ID
    await expect(grpc.StatusCode.FAILED_PRECONDITION, stub.ReviewContribution(catalog_pb2.ReviewContributionRequest(
        id=public.id, decision="reject"), metadata=MODERATOR()))
    # Published data changes only with a new version (full reindex republishes).
    v1_view = await stub.GetPlant(catalog_pb2.GetPlantRequest(id=pear.id), metadata=BOB())
    assert {v.code: v.number for v in v1_view.properties}["avg_height_cm"] == 1000
    job = await stub.StartReindex(catalog_pb2.StartReindexRequest(mode="full"), metadata=ADMIN())
    assert job.kind == "reindex" and job.status == "queued"
    await _run_pending_jobs(env)
    status = await stub.GetReindexStatus(catalog_pb2.GetJobRequest(job_id=job.id), metadata=ADMIN())
    assert status.status == "succeeded" and status.catalog_version == "v2"
    v2_view = await stub.GetPlant(catalog_pb2.GetPlantRequest(id=pear.id), metadata=BOB())
    height = {v.code: v for v in v2_view.properties}["avg_height_cm"]
    assert v2_view.catalog_version == "v2" and height.number == 800 and height.verified and height.source == "community"
    assert height.alternative_count == 1
    pinned = await stub.GetPlant(catalog_pb2.GetPlantRequest(id=pear.id, catalog_version="v1"), metadata=BOB())
    assert {v.code: v.number for v in pinned.properties}["avg_height_cm"] == 1000


async def test_new_plant_contribution_becomes_catalog_plant(env):
    stub = env["stub"]
    contribution = await stub.CreateContribution(catalog_pb2.CreateContributionRequest(
        visibility="public", plant=catalog_pb2.PlantContributionPayload(
            scientific_name="Inga edulis", common_name="Ice-cream bean", family="Fabaceae",
            properties=[catalog_pb2.PropertyInput(code="nitrogen_fixation", text="High")])), metadata=ALICE())
    assert contribution.kind == "new_plant" and contribution.plant_id
    await expect(grpc.StatusCode.NOT_FOUND, stub.GetPlant(catalog_pb2.GetPlantRequest(id=contribution.plant_id),
                                                          metadata=BOB()))
    duplicate = await stub.CreateContribution(catalog_pb2.CreateContributionRequest(
        visibility="public", plant=catalog_pb2.PlantContributionPayload(scientific_name="Quercus robur")), metadata=BOB())
    error = await expect(grpc.StatusCode.FAILED_PRECONDITION, stub.ReviewContribution(
        catalog_pb2.ReviewContributionRequest(id=duplicate.id, decision="approve", expected_revision=duplicate.revision), metadata=MODERATOR()))
    assert error["reason"] == "duplicate_plant"
    await stub.ReviewContribution(catalog_pb2.ReviewContributionRequest(
            id=contribution.id, decision="approve", expected_revision=contribution.revision),
                                  metadata=MODERATOR())
    await stub.StartReindex(catalog_pb2.StartReindexRequest(mode="full"), metadata=ADMIN())
    await _run_pending_jobs(env)
    plant = await stub.GetPlant(catalog_pb2.GetPlantRequest(id=contribution.plant_id), metadata=BOB())
    assert plant.catalog_version == "v3" and plant.origin == "user" and plant.owner_id == ""
    assert {v.code: v.text for v in plant.properties}["nitrogen_fixation"] == "high"


async def test_site_contributions(env):
    stub = env["stub"]
    site = await stub.CreateContribution(catalog_pb2.CreateContributionRequest(
        visibility="private", site=catalog_pb2.SiteContributionPayload(
            field_name="North field", latitude=52.52, longitude=13.405, soil_type="loam", file_path="media:abc123")),
        metadata=ALICE())
    assert site.type == "site" and site.status == "private" and site.site.soil_type == "loam"
    await expect(grpc.StatusCode.INVALID_ARGUMENT, stub.CreateContribution(catalog_pb2.CreateContributionRequest(
        site=catalog_pb2.SiteContributionPayload(field_name="x", file_path="/etc/passwd")), metadata=ALICE()))
    await expect(grpc.StatusCode.INVALID_ARGUMENT, stub.CreateContribution(catalog_pb2.CreateContributionRequest(
        site=catalog_pb2.SiteContributionPayload(field_name="x", latitude=91, longitude=0)), metadata=ALICE()))
    updated = await stub.UpdateContribution(catalog_pb2.UpdateContributionRequest(
        id=site.id, visibility="public", expected_revision=site.revision), metadata=ALICE())
    assert updated.status == "pending" and updated.revision == site.revision + 1
    mine = await stub.ListContributions(catalog_pb2.ListContributionsRequest(type="site"), metadata=ALICE())
    assert [c.id for c in mine.contributions] == [site.id]
    assert (await stub.DeleteContribution(catalog_pb2.DeleteContributionRequest(id=site.id), metadata=ALICE())).deleted
    withdrawn = await stub.GetContribution(catalog_pb2.GetContributionRequest(id=site.id), metadata=ALICE())
    assert withdrawn.status == "withdrawn"


async def test_dataset_administration(env):
    stub = env["stub"]
    support.write_dataset(env["root"], "admin-v2", 2)
    dataset = await stub.RegisterDataset(catalog_pb2.RegisterDatasetRequest(
        source="synthetic", adapter="trefle", name="Admin", version_label="admin-v2", redistribution_allowed=True,
        files=[catalog_pb2.DatasetFile(role="summary", path="admin-v2/plants.json"),
               catalog_pb2.DatasetFile(role="detail", path="admin-v2/plant_details.json")]), metadata=ADMIN())
    assert dataset.status == "registered"
    await expect(grpc.StatusCode.ALREADY_EXISTS, stub.RegisterDataset(catalog_pb2.RegisterDatasetRequest(
        source="synthetic", adapter="trefle", name="Admin", version_label="admin-v2", redistribution_allowed=True,
        files=[catalog_pb2.DatasetFile(role="summary", path="a"), catalog_pb2.DatasetFile(role="detail", path="b")]),
        metadata=ADMIN()))
    error = await expect(grpc.StatusCode.INVALID_ARGUMENT, stub.RegisterDataset(catalog_pb2.RegisterDatasetRequest(
        source="trefle", adapter="trefle", name="Bad", version_label="bad",
        files=[catalog_pb2.DatasetFile(role="summary", path="/etc/passwd"),
               catalog_pb2.DatasetFile(role="detail", path="x")]), metadata=ADMIN()))
    assert error["details"][0]["path"] == "files[0].path"
    job = await stub.StartDatasetImport(catalog_pb2.StartDatasetImportRequest(dataset_id=dataset.id), metadata=ADMIN())
    await expect(grpc.StatusCode.ALREADY_EXISTS, stub.StartDatasetImport(
        catalog_pb2.StartDatasetImportRequest(dataset_id=dataset.id), metadata=ADMIN()))
    await _run_pending_jobs(env)
    done = await stub.GetImportStatus(catalog_pb2.GetJobRequest(job_id=job.id), metadata=ADMIN())
    assert done.status == "succeeded" and done.progress.records_written > 0 and done.catalog_version == "v4"
    listing = await stub.ListDatasetImports(catalog_pb2.ListJobsRequest(dataset_id=dataset.id), metadata=ADMIN())
    assert [j.id for j in listing.jobs] == [job.id]
    datasets_page = await stub.ListDatasets(catalog_pb2.ListDatasetsRequest(page_size=1), metadata=ADMIN())
    assert len(datasets_page.datasets) == 1 and datasets_page.has_more
    await expect(grpc.StatusCode.FAILED_PRECONDITION, stub.CancelDatasetImport(
        catalog_pb2.CancelJobRequest(job_id=job.id), metadata=ADMIN()))


async def test_planning_profiles_and_stream(env):
    stub = env["stub"]
    latest = await stub.GetLatestCatalogVersion(catalog_pb2.GetLatestCatalogVersionRequest(), metadata=PLANNING())
    profiles = [p async for p in stub.StreamPlantProfiles(catalog_pb2.StreamPlantProfilesRequest(
        batch_size=2, categories=["environment"]), metadata=PLANNING())]
    assert len(profiles) == latest.plant_count
    assert len({p.plant_id for p in profiles}) == len(profiles)
    assert [p.plant_id for p in profiles] == sorted(p.plant_id for p in profiles)
    assert all(p.catalog_version == latest.label and p.profile_hash for p in profiles)
    assert all(v.category == "environment" for p in profiles for v in p.properties)
    resumed = [p async for p in stub.StreamPlantProfiles(catalog_pb2.StreamPlantProfilesRequest(
        start_after_id=profiles[2].plant_id, catalog_version=latest.label), metadata=PLANNING())]
    assert [p.plant_id for p in resumed] == [p.plant_id for p in profiles[3:]]
    one = await stub.GetPlantProfile(catalog_pb2.GetPlantProfileRequest(plant_id=profiles[0].plant_id), metadata=PLANNING())
    assert one.profile_hash and one.plant_id == profiles[0].plant_id
    batch = await stub.BatchGetPlantProfiles(catalog_pb2.BatchGetPlantProfilesRequest(
        plant_ids=[p.plant_id for p in profiles], properties=["abs_min_ph"]), metadata=PLANNING())
    assert len(batch.profiles) == len(profiles)
    assert all(set(p.unknown_properties) | {v.code for v in p.properties} == {"abs_min_ph"} for p in batch.profiles)
    with pytest.raises(grpc.aio.AioRpcError) as error:
        async for _ in stub.StreamPlantProfiles(catalog_pb2.StreamPlantProfilesRequest(batch_size=999999),
                                                metadata=PLANNING()):
            pass
    assert error.value.code() == grpc.StatusCode.INVALID_ARGUMENT


@pytest.mark.parametrize("records", [0, 7])
async def test_license_exclusion_report_conversion(records):
    from farmplan_catalog import convert

    row = {"status": "succeeded", "options": {}, "catalog_version_id": None,
           "progress": {"license_exclusion": {"records": records, "datasets": 1},
                        "totals": {"normalize": {"records_staged": records,
                                                  "records_written": records}}}}
    report = convert.import_report(row, {"license_exclusion": records})
    assert report.has_warnings and not report.dry_run
    assert report.records_excluded == records and report.datasets_excluded == 1
    assert report.records_prepared == records and report.records_committed == 0
    assert report.record_errors == 0 and not report.reference_review_completed and not report.published
    assert "no shared catalog writes or publication" in report.summary
    assert "Catalog transaction committed" not in report.summary
    assert convert.failure_category("license_exclusion", "redistribution_not_allowed") == "license_exclusion"
    assert convert.failure_category("license_exclusion", "value_invalid") == "license_exclusion"

    row["progress"].pop("license_exclusion")
    row["options"] = {"skip_publish": True}
    dry = convert.import_report(row, {})
    assert dry.dry_run and not dry.has_warnings
    assert dry.records_excluded == dry.datasets_excluded == dry.records_committed == 0
    assert not dry.reference_review_completed and "Preparation only" in dry.summary


async def test_import_report_and_paginated_sanitized_failures(env):
    stub = env["stub"]
    async with env["pool"].acquire() as conn:
        job_id = str(await conn.fetchval("SELECT j.job_id FROM catalog_job j JOIN dataset d USING (dataset_id) "
                                         "WHERE d.version_label = 'v1' AND j.status = 'succeeded' LIMIT 1"))
    # Reuse the authoritative issue table, including historical unsafe message text.
    async with env["pool"].acquire() as conn:
        import uuid
        for stage, reason in (("bronze:detail", "duplicate_external_id"),
                              ("normalize", "value_out_of_range"),
                              ("reference_review", "ambiguous_upstream_reference")):
            await jobs.record_failure(conn, uuid.UUID(job_id), stage, "original-source-id", reason,
                                      "SECRET source payload must not appear in API")
    report_job = await stub.GetImportStatus(catalog_pb2.GetJobRequest(job_id=job_id), metadata=ADMIN())
    report = report_job.report
    assert report_job.status == "succeeded"
    assert report.has_warnings and report.record_errors == 1
    assert report.values_rejected >= 1 and report.reference_reviews == 1
    assert report.records_prepared == 7
    assert report.records_committed == 7 and report.published and not report.dry_run
    assert report.phases["bronze:summary"].records_read == 7
    assert report.phases["normalize"].records_staged == 7
    assert "with warnings" in report.summary
    seen, token = [], ""
    while True:
        page = await stub.ListJobFailures(catalog_pb2.ListJobFailuresRequest(
            job_id=job_id, page_size=1, page_token=token), metadata=ADMIN())
        seen.extend(page.failures)
        if not page.has_more:
            break
        assert page.next_page_token
        token = page.next_page_token
    assert len({f.id for f in seen}) == len(seen)
    assert {f.category for f in seen} == {"record_error", "value_rejection", "reference_review"}
    assert all("SECRET" not in f.message for f in seen)
    assert any(f.external_id == "original-source-id" for f in seen)
    for md in (ALICE, GUEST, MODERATOR, ANONYMOUS):
        await expect(grpc.StatusCode.PERMISSION_DENIED, stub.ListJobFailures(
            catalog_pb2.ListJobFailuresRequest(job_id=job_id), metadata=md()))
    await expect(grpc.StatusCode.UNAUTHENTICATED, stub.ListJobFailures(
        catalog_pb2.ListJobFailuresRequest(job_id=job_id)))
    await expect(grpc.StatusCode.INVALID_ARGUMENT, stub.ListJobFailures(
        catalog_pb2.ListJobFailuresRequest(job_id=job_id, page_token="tampered"), metadata=ADMIN()))
    await expect(grpc.StatusCode.NOT_FOUND, stub.ListJobFailures(
        catalog_pb2.ListJobFailuresRequest(job_id="00000000-0000-0000-0000-000000000099"), metadata=ADMIN()))
