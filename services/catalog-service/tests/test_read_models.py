"""Published Catalog read models through the production gRPC service and PostgreSQL."""
import json
from functools import partial
import uuid
from decimal import Decimal

import grpc
import pytest
import pytest_asyncio
from catalog.v1 import catalog_pb2 as pb, catalog_pb2_grpc

from farmplan_catalog import db, properties, versioning
from farmplan_catalog.errors import InvalidArgument
from farmplan_catalog.read_models import CatalogReadMixin, _facet_sql, _lookup_text
from farmplan_catalog.service import CatalogService

import support
from support import ALICE_ID, metadata


ReadService = CatalogService


def test_read_models_are_wired_into_the_production_service():
    assert issubclass(CatalogService, CatalogReadMixin)


ANONYMOUS = partial(metadata, "anonymous", account_type="anonymous", role="anonymous")
ALICE = partial(metadata, ALICE_ID)
GUEST = partial(metadata, support.GUEST_ID, account_type="guest", role="guest")


def test_facet_sql_accepts_only_registry_identifiers():
    assert _facet_sql("family") == ("v.family", "")
    assert _facet_sql("edible")[0] == "v.edible::text"
    assert "unnest(v.edible_parts)" in _facet_sql("edible_parts")[1]
    for value in ("family; DROP TABLE plant", "avg_height_cm", "soil_texture", "unknown"):
        with pytest.raises(InvalidArgument):
            _facet_sql(value)


def test_external_id_validation_preserves_literal_case_and_punctuation():
    assert _lookup_text("  Ab.*_%  ", "external_id", 500) == "Ab.*_%"
    for value in ("", "   ", "bad\x00id", "x" * 501):
        with pytest.raises(InvalidArgument):
            _lookup_text(value, "external_id", 500)


async def _insert_plant(conn, index, *, private=False):
    height = Decimal(index - 1) + (Decimal("0.1") if index == 20 else Decimal(0))
    calories = Decimal(min(index - 1, 10) * 10) if index <= 12 else None
    props = {"avg_height_cm": {"value": float(height), "source": "fixture"},
             "edible": {"value": False, "source": "fixture"},
             "purpose": {"value": [], "source": "fixture"}}
    if calories is not None:
        props["calories_per_kg"] = {"value": int(calories), "source": "fixture"}
    if index <= 10:
        props["stratum"] = {"value": "canopy", "source": "fixture"}
    if index == 1:
        props.update({"abs_min_ph": {"value": 0}, "abs_max_ph": {"value": 0}})
    refs = [{"source": "fixture", "id_type": "species", "external_id": "shared.*_%",
             "license": "CC0", "license_url": "https://example.test/license", "citation": "Synthetic source"}]
    # The same reference repeated must not duplicate plants or their facet counts.
    if index == 1:
        refs += [dict(refs[0]), {"source": "other", "id_type": "species", "external_id": "cross-triple"},
                 {"source": "fixture", "id_type": "record", "external_id": "cross-triple"}]
    profile = {"identity": {"scientific_name": f"Fixture {index:02}", "common_name": f"Plant {index:02}",
                            "family": "FamilyA" if index <= 10 else "FamilyB", "origin": "imported"},
               "properties": props, "sources": ["fixture"], "references": refs, "names": [], "distributions": []}
    await conn.execute("""
        INSERT INTO plant (plant_id, scientific_name, canonical_key, family, origin, visibility, profile,
                           profile_hash, needs_resolution, avg_height_cm, calories_per_kg, stratum, edible)
        VALUES ($1, $2, $3, $4, 'imported', $5, $6, $7, false, $8, $9, $10, false)""",
        uuid.UUID(int=index), f"Fixture {index:02}", f"fixture {index:02}", profile["identity"]["family"],
        "private" if private else "public", profile, f"hash-{index}", height, calories,
        "canopy" if index <= 10 else None)


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def env(tmp_path_factory):
    url = await support.fresh_database("farmplan_catalog_test_read_models")
    settings = support.settings_for(url, tmp_path_factory.mktemp("read-datasets"), CATALOG_MAX_PAGE_SIZE=200)
    pool = await db.create_pool(settings, min_size=1, max_size=4)
    async with pool.acquire() as conn:
        # Empty is a real published snapshot, distinct from no publication (404).
        empty = await versioning.publish(conn, allow_empty=True)
        for index in range(1, 21):
            await _insert_plant(conn, index)
        first = await versioning.publish(conn)
        await conn.execute("UPDATE plant SET visibility = 'private' WHERE plant_id = $1", uuid.UUID(int=20))
        second = await versioning.publish(conn)
        # Live, failed-import and private data must not enter any new read model.
        await _insert_plant(conn, 21)
        await _insert_plant(conn, 22, private=True)
        await conn.execute("""UPDATE plant SET profile = jsonb_set(profile, '{references}',
            '[{"source":"secret","id_type":"species","external_id":"unpublished"}]'::jsonb),
            avg_height_cm = 9999 WHERE plant_id = $1""", uuid.UUID(int=1))
        await versioning.record_failed(conn, None, None, "Failed fixture build")
        failed = await conn.fetchval("SELECT label FROM catalog_version WHERE status = 'failed'")
        for seq, status in ((5, "building"), (6, "retired")):
            await conn.execute("INSERT INTO catalog_version (catalog_version_id, seq, label, status, snapshot_at) "
                               "VALUES ($1, $2, $3, $4, now())", uuid.uuid4(), seq, f"v{seq}", status)
    server = grpc.aio.server()
    catalog_pb2_grpc.add_CatalogServiceServicer_to_server(ReadService(pool, settings), server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    channel = grpc.aio.insecure_channel(f"127.0.0.1:{port}")
    try:
        yield {"stub": catalog_pb2_grpc.CatalogServiceStub(channel), "pool": pool,
               "empty": f"v{empty['seq']}", "first": f"v{first['seq']}", "second": f"v{second['seq']}",
               "failed": failed, "first_id": str(first["catalog_version_id"])}
    finally:
        await channel.close()
        await server.stop(0)
        await pool.close()


async def _expect(code, call):
    with pytest.raises(grpc.aio.AioRpcError) as error:
        await call
    assert error.value.code() == code, error.value.details()
    return json.loads(error.value.details())


def _requests(version=""):
    return [("GetCatalogOverview", pb.GetCatalogOverviewRequest(catalog_version=version)),
            ("GetCatalogFilterOptions", pb.GetCatalogFilterOptionsRequest(catalog_version=version)),
            ("GetCatalogCompleteness", pb.GetCatalogCompletenessRequest(catalog_version=version)),
            ("LookupPlantsByExternalId", pb.LookupPlantsByExternalIdRequest(
                source="fixture", id_type="species", external_id="shared.*_%", catalog_version=version))]


@pytest.mark.asyncio(loop_scope="session")
async def test_all_new_rpcs_require_signed_context_and_accept_public_readers(env):
    for name, request in _requests(env["first"]):
        method = getattr(env["stub"], name)
        await _expect(grpc.StatusCode.UNAUTHENTICATED, method(request))
        await _expect(grpc.StatusCode.UNAUTHENTICATED,
                      method(request, metadata=(("x-farmplan-caller", "v1.e30.invalid"),)))
        for caller in (ANONYMOUS, ALICE, GUEST):
            result = await method(request, metadata=caller())
            assert result.catalog_version == env["first"]


@pytest.mark.asyncio(loop_scope="session")
async def test_overview_has_deterministic_bounded_summaries_and_known_only_means(env):
    result = await env["stub"].GetCatalogOverview(pb.GetCatalogOverviewRequest(catalog_version=env["first"]),
                                                metadata=ANONYMOUS())
    assert result.plant_count == 20 and result.stratum_count == 1 and result.hardiness_zone_count == 0
    assert result.mean_height_cm == 9.51 and result.height_known_count == 20  # 9.505 rounds half away from zero
    assert result.mean_calories_per_kg == 54.17 and result.calories_known_count == 12
    assert [p.id for p in result.first_plants] == [str(uuid.UUID(int=i)) for i in range(1, 15)]
    assert [p.calories_per_kg for p in result.top_calorie_plants] == [100, 100, 90, 80, 70, 60, 50, 40, 30, 20]
    assert [p.id for p in result.top_calorie_plants[:2]] == [str(uuid.UUID(int=i)) for i in (11, 12)]
    assert result.first_plants[0].HasField("avg_height_cm") and result.first_plants[0].avg_height_cm == 0
    assert not result.first_plants[12].HasField("calories_per_kg")
    assert [(s.value, s.plant_count) for s in result.strata] == [("canopy", 10)]
    source = next(s for s in result.sources if s.source == "fixture" and s.license == "CC0")
    assert source.plant_count == 20 and source.license == "CC0" and source.citation == "Synthetic source"
    assert not result.sources_truncated and not result.strata_truncated
    assert not {"files", "path", "csv_path", "dataset_root"} & set(result.DESCRIPTOR.fields_by_name)
    assert "secret" not in str(result) and "unpublished" not in str(result)


@pytest.mark.asyncio(loop_scope="session")
async def test_empty_published_overview_and_completeness_do_not_invent_zero_measurements(env):
    overview = await env["stub"].GetCatalogOverview(pb.GetCatalogOverviewRequest(catalog_version=env["empty"]),
                                                  metadata=ANONYMOUS())
    assert overview.plant_count == 0 and not overview.first_plants and not overview.top_calorie_plants
    assert not overview.HasField("mean_height_cm") and not overview.HasField("mean_calories_per_kg")
    complete = await env["stub"].GetCatalogCompleteness(pb.GetCatalogCompletenessRequest(catalog_version=env["empty"]),
                                                      metadata=ANONYMOUS())
    assert len(complete.properties) == len(properties.PROPERTIES)
    assert all(p.known_count == p.unknown_count == 0 for p in complete.properties)
    assert all(g.usable_count == g.incomplete_count == 0 for g in complete.planning_groups)


@pytest.mark.asyncio(loop_scope="session")
async def test_completeness_includes_every_property_and_explicit_data_only_groups(env):
    result = await env["stub"].GetCatalogCompleteness(pb.GetCatalogCompletenessRequest(catalog_version=env["first"]),
                                                    metadata=ALICE())
    counts = {p.code: (p.known_count, p.unknown_count) for p in result.properties}
    assert list(counts) == list(properties.PROPERTIES)
    assert result.plant_count == 20
    assert counts["edible"] == counts["purpose"] == counts["avg_height_cm"] == (20, 0)  # false, [], zero
    assert counts["calories_per_kg"] == (12, 8) and counts["opt_min_temp_c"] == (0, 20)
    assert all(known + unknown == 20 for known, unknown in counts.values())
    groups = {g.code: g for g in result.planning_groups}
    assert groups["ph_bounds"].usable_count == 1 and groups["ph_bounds"].incomplete_count == 19
    assert list(groups["ph_bounds"].required_properties) == ["abs_min_ph", "abs_max_ph"]
    assert groups["placement_dimensions"].usable_count == 0
    assert "not verification, scientific suitability" in result.definition


@pytest.mark.asyncio(loop_scope="session")
async def test_options_are_dataset_wide_sorted_paged_and_count_distinct_plants(env):
    stub = env["stub"]
    request = pb.GetCatalogFilterOptionsRequest(catalog_version=env["first"], facet="family", page_size=1)
    first = await stub.GetCatalogFilterOptions(request, metadata=ANONYMOUS())
    assert [(o.value, o.plant_count) for o in first.options] == [("FamilyA", 10)] and first.has_more
    request.page_token = first.next_page_token
    second = await stub.GetCatalogFilterOptions(request, metadata=ANONYMOUS())
    assert [(o.value, o.plant_count) for o in second.options] == [("FamilyB", 10)] and not second.has_more
    for facet, expected in (("edible", [("false", 20)]), ("stratum", [("canopy", 10)]),
                            ("source", [("fixture", 20)]), ("hardiness_zone", [])):
        result = await stub.GetCatalogFilterOptions(pb.GetCatalogFilterOptionsRequest(
            catalog_version=env["first"], facet=facet), metadata=ANONYMOUS())
        assert [(o.value, o.plant_count) for o in result.options] == expected
    await _expect(grpc.StatusCode.INVALID_ARGUMENT, stub.GetCatalogFilterOptions(request, metadata=ALICE()))
    request.facet = "genus"
    await _expect(grpc.StatusCode.INVALID_ARGUMENT, stub.GetCatalogFilterOptions(request, metadata=ANONYMOUS()))
    request.facet, request.catalog_version = "family", env["second"]
    await _expect(grpc.StatusCode.INVALID_ARGUMENT, stub.GetCatalogFilterOptions(request, metadata=ANONYMOUS()))
    request.page_token = "tampered"
    await _expect(grpc.StatusCode.INVALID_ARGUMENT, stub.GetCatalogFilterOptions(request, metadata=ANONYMOUS()))
    for facet, size in (("family;DROP TABLE plant", 1), ("avg_height_cm", 1), ("family", 201), ("family", -1)):
        await _expect(grpc.StatusCode.INVALID_ARGUMENT, stub.GetCatalogFilterOptions(
            pb.GetCatalogFilterOptionsRequest(facet=facet, page_size=size), metadata=ANONYMOUS()))


@pytest.mark.asyncio(loop_scope="session")
async def test_external_id_ambiguity_is_a_list_with_pinned_keyset_pages(env):
    stub = env["stub"]
    request = pb.LookupPlantsByExternalIdRequest(source=" fixture ", id_type="species", external_id=" shared.*_% ",
                                                catalog_version=env["first"], page_size=7, view=pb.PLANT_VIEW_FULL)
    seen = []
    while True:
        result = await stub.LookupPlantsByExternalId(request, metadata=ANONYMOUS())
        assert result.total_count == 20 and result.catalog_version == env["first"]
        assert all(not p.has_private_overlay and p.references for p in result.plants)
        seen += [p.id for p in result.plants]
        if not result.has_more:
            break
        request.page_token = result.next_page_token
    assert seen == [str(uuid.UUID(int=i)) for i in range(1, 21)]
    request.page_token = ""
    request.page_size = 1
    first = await stub.LookupPlantsByExternalId(request, metadata=ANONYMOUS())
    request.page_token = first.next_page_token
    await _expect(grpc.StatusCode.INVALID_ARGUMENT, stub.LookupPlantsByExternalId(request, metadata=ALICE()))
    request.external_id = "other"
    await _expect(grpc.StatusCode.INVALID_ARGUMENT, stub.LookupPlantsByExternalId(request, metadata=ANONYMOUS()))
    request.external_id, request.page_token, request.catalog_version = "shared.*_%", first.next_page_token, env["second"]
    await _expect(grpc.StatusCode.INVALID_ARGUMENT, stub.LookupPlantsByExternalId(request, metadata=ANONYMOUS()))


@pytest.mark.asyncio(loop_scope="session")
async def test_lookup_matches_one_exact_reference_not_regex_or_cross_reference_triples(env):
    stub = env["stub"]
    for source, kind, value in (("fixture", "species", "shared"), ("fixture", "species", "SHARED.*_%"),
                                ("fixture", "species", "cross-triple"), ("secret", "species", "unpublished")):
        result = await stub.LookupPlantsByExternalId(pb.LookupPlantsByExternalIdRequest(
            source=source, id_type=kind, external_id=value, catalog_version=env["first"]), metadata=ANONYMOUS())
        assert result.total_count == 0 and not result.plants
    for source, kind, value in (("", "species", "x"), ("fixture", "", "x"), ("fixture", "species", " ")):
        await _expect(grpc.StatusCode.INVALID_ARGUMENT, stub.LookupPlantsByExternalId(
            pb.LookupPlantsByExternalIdRequest(source=source, id_type=kind, external_id=value), metadata=ANONYMOUS()))


@pytest.mark.asyncio(loop_scope="session")
async def test_version_resolution_is_published_only_for_every_read_model(env):
    for bad_version, status in (("not-a-version", grpc.StatusCode.INVALID_ARGUMENT),
                                ("v999999", grpc.StatusCode.NOT_FOUND), (env["failed"], grpc.StatusCode.NOT_FOUND),
                                ("v5", grpc.StatusCode.NOT_FOUND), ("v6", grpc.StatusCode.NOT_FOUND)):
        for name, request in _requests(bad_version):
            await _expect(status, getattr(env["stub"], name)(request, metadata=ANONYMOUS()))
    for version in (env["first"], env["first"][1:], env["first_id"]):
        overview = await env["stub"].GetCatalogOverview(pb.GetCatalogOverviewRequest(catalog_version=version),
                                                      metadata=ANONYMOUS())
        assert overview.catalog_version == env["first"] and overview.plant_count == 20
    latest = await env["stub"].GetCatalogOverview(pb.GetCatalogOverviewRequest(), metadata=ANONYMOUS())
    assert latest.catalog_version == env["second"] and latest.plant_count == 19 and latest.mean_height_cm == 9
    # The live head has height 9999 and an unpublished reference, but Gold still has 0.
    assert latest.first_plants[0].avg_height_cm == 0


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def diff_env(tmp_path_factory):
    url = await support.fresh_database("farmplan_catalog_test_version_diff")
    settings = support.settings_for(url, tmp_path_factory.mktemp("diff-datasets"))
    pool = await db.create_pool(settings, min_size=1, max_size=4)
    async with pool.acquire() as conn:
        for index in range(1, 9):
            await _insert_plant(conn, index)
        before = await versioning.publish(conn)
        await conn.execute("""UPDATE plant SET scientific_name = 'Renamed fixture', canonical_key = 'renamed fixture',
            profile = jsonb_set(profile, '{identity,scientific_name}', '"Renamed fixture"'::jsonb),
            profile_hash = 'renamed' WHERE plant_id = $1""", uuid.UUID(int=1))
        await conn.execute("""UPDATE plant SET avg_height_cm = 101.25,
            profile = jsonb_set(profile, '{properties,avg_height_cm,value}', '101.25'::jsonb),
            profile_hash = 'new-height' WHERE plant_id = $1""", uuid.UUID(int=2))
        await conn.execute("""UPDATE plant SET
            profile = jsonb_set(profile, '{properties,avg_height_cm,source}', '"secondary"'::jsonb),
            profile_hash = 'new-property-provenance' WHERE plant_id = $1""", uuid.UUID(int=3))
        await conn.execute("""UPDATE plant SET
            profile = jsonb_set(profile, '{references,0,citation}', '"Corrected citation"'::jsonb),
            profile_hash = 'new-reference' WHERE plant_id = $1""", uuid.UUID(int=4))
        await conn.execute("""UPDATE plant SET profile = jsonb_set(profile, '{names}',
            '[{"name":"New common name","kind":"common","language":"en","source":"fixture"}]'::jsonb),
            profile_hash = 'new-name' WHERE plant_id = $1""", uuid.UUID(int=5))
        await conn.execute("UPDATE plant SET visibility = 'private' WHERE plant_id = $1", uuid.UUID(int=6))
        # Even a differing hash with no canonical/profile payload differences must
        # not disappear from the diff. It is an explicit hash/provenance-only row.
        await conn.execute("UPDATE plant SET profile_hash = 'new-hash-only' WHERE plant_id = $1", uuid.UUID(int=8))
        await _insert_plant(conn, 9)
        after = await versioning.publish(conn)
        # None of these unpublished modifications may alter the frozen diff.
        await _insert_plant(conn, 10)
        await _insert_plant(conn, 11, private=True)
        await conn.execute("""UPDATE plant SET scientific_name = 'Unpublished private head',
            profile = jsonb_set(profile, '{properties,avg_height_cm,value}', '9999'::jsonb)
            WHERE plant_id = $1""", uuid.UUID(int=2))
        await versioning.record_failed(conn, None, None, "Failed fixture build")
        for seq, status in ((4, "building"), (5, "retired")):
            await conn.execute("INSERT INTO catalog_version (catalog_version_id, seq, label, status, snapshot_at) "
                               "VALUES ($1, $2, $3, $4, now())", uuid.uuid4(), seq, f"v{seq}", status)
    server = grpc.aio.server()
    catalog_pb2_grpc.add_CatalogServiceServicer_to_server(ReadService(pool, settings), server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    channel = grpc.aio.insecure_channel(f"127.0.0.1:{port}")
    try:
        yield {"stub": catalog_pb2_grpc.CatalogServiceStub(channel), "before": before, "after": after}
    finally:
        await channel.close()
        await server.stop(0)
        await pool.close()


@pytest.mark.asyncio(loop_scope="session")
async def test_diff_is_bounded_deterministic_and_counts_provenance_only_changes(diff_env):
    stub = diff_env["stub"]
    request = pb.GetCatalogVersionDiffRequest(from_version="v1", to_version="v2", page_size=2)
    entries = []
    while True:
        result = await stub.GetCatalogVersionDiff(request, metadata=ANONYMOUS())
        assert result.from_version.id == str(diff_env["before"]["catalog_version_id"])
        assert result.to_version.id == str(diff_env["after"]["catalog_version_id"])
        assert result.from_version.label == "v1" and result.to_version.label == "v2"
        assert result.from_version.snapshot_at and result.to_version.snapshot_at
        assert (result.added_count, result.removed_count, result.changed_count, result.provenance_only_count) == (1, 1, 6, 3)
        assert result.page_size == 2 and len(result.entries) <= 2
        entries.extend(result.entries)
        if not result.has_more:
            assert not result.next_page_token
            break
        request.page_token = result.next_page_token
    assert [entry.plant_id for entry in entries] == [str(uuid.UUID(int=i)) for i in (1, 2, 3, 4, 5, 6, 8, 9)]
    by_id = {uuid.UUID(entry.plant_id).int: entry for entry in entries}
    assert list(by_id[1].changed_identity_keys) == ["scientific_name"]
    assert list(by_id[2].changed_property_keys) == list(by_id[3].changed_property_keys) == ["avg_height_cm"]
    assert not by_id[2].provenance_only and by_id[3].provenance_only
    assert by_id[4].provenance_only and not by_id[4].changed_identity_keys and not by_id[4].changed_property_keys
    assert by_id[5].other_fields_changed and not by_id[5].provenance_only  # names are data, not provenance
    assert by_id[6].change_type == "removed" and by_id[9].change_type == "added"
    assert by_id[8].provenance_only and not by_id[8].changed_property_keys
    for entry in entries:
        assert list(entry.changed_identity_keys) == sorted(entry.changed_identity_keys)
        assert list(entry.changed_property_keys) == sorted(entry.changed_property_keys)
        assert set(entry.changed_property_keys) <= set(properties.PROPERTIES)
        assert set(entry.DESCRIPTOR.fields_by_name) == {"plant_id", "change_type", "changed_identity_keys",
            "changed_property_keys", "provenance_only", "other_fields_changed"}
    assert "Unpublished private head" not in str(entries) and "Corrected citation" not in str(entries)


@pytest.mark.asyncio(loop_scope="session")
async def test_diff_tokens_bind_both_version_uuids_and_caller_scope(diff_env):
    stub = diff_env["stub"]
    first = await stub.GetCatalogVersionDiff(pb.GetCatalogVersionDiffRequest(
        from_version="v1", to_version="v2", page_size=1), metadata=ANONYMOUS())
    for from_version, to_version in (("v2", "v2"), ("v1", "v1"), ("v2", "v1")):
        error = await _expect(grpc.StatusCode.INVALID_ARGUMENT, stub.GetCatalogVersionDiff(
            pb.GetCatalogVersionDiffRequest(from_version=from_version, to_version=to_version,
                                           page_token=first.next_page_token), metadata=ANONYMOUS()))
        assert error["reason"] == "invalid_page_token"
    by_ids = pb.GetCatalogVersionDiffRequest(from_version=first.from_version.id, to_version=first.to_version.id,
                                           page_token=first.next_page_token, page_size=1)
    second = await stub.GetCatalogVersionDiff(by_ids, metadata=ANONYMOUS())
    assert second.entries[0].plant_id == str(uuid.UUID(int=2))
    error = await _expect(grpc.StatusCode.INVALID_ARGUMENT, stub.GetCatalogVersionDiff(by_ids, metadata=ALICE()))
    assert error["reason"] == "invalid_page_token"
    by_ids.page_token = "tampered"
    error = await _expect(grpc.StatusCode.INVALID_ARGUMENT, stub.GetCatalogVersionDiff(by_ids, metadata=ANONYMOUS()))
    assert error["reason"] == "invalid_page_token"


@pytest.mark.asyncio(loop_scope="session")
async def test_diff_requires_signed_reader_and_valid_published_versions(diff_env):
    stub = diff_env["stub"]
    request = pb.GetCatalogVersionDiffRequest(from_version="v1", to_version="v2")
    await _expect(grpc.StatusCode.UNAUTHENTICATED, stub.GetCatalogVersionDiff(request))
    for caller in (ANONYMOUS, ALICE, GUEST):
        result = await stub.GetCatalogVersionDiff(request, metadata=caller())
        assert result.changed_count == 6
    for path in ("from_version", "to_version"):
        for value, code in (("", grpc.StatusCode.INVALID_ARGUMENT), ("invalid", grpc.StatusCode.INVALID_ARGUMENT),
                            ("v999", grpc.StatusCode.NOT_FOUND), ("v3", grpc.StatusCode.NOT_FOUND),
                            ("v4", grpc.StatusCode.NOT_FOUND), ("v5", grpc.StatusCode.NOT_FOUND)):
            invalid = pb.GetCatalogVersionDiffRequest(from_version="v1", to_version="v2")
            setattr(invalid, path, value)
            await _expect(code, stub.GetCatalogVersionDiff(invalid, metadata=ANONYMOUS()))
    for size in (-1, 201):
        request.page_size = size
        await _expect(grpc.StatusCode.INVALID_ARGUMENT, stub.GetCatalogVersionDiff(request, metadata=ANONYMOUS()))


@pytest.mark.asyncio(loop_scope="session")
async def test_diff_handles_reverse_and_identical_versions(diff_env):
    stub = diff_env["stub"]
    same = await stub.GetCatalogVersionDiff(pb.GetCatalogVersionDiffRequest(from_version="v1", to_version="1"),
                                            metadata=ANONYMOUS())
    assert not same.entries and not same.has_more
    assert same.added_count == same.removed_count == same.changed_count == same.provenance_only_count == 0
    reverse = await stub.GetCatalogVersionDiff(pb.GetCatalogVersionDiffRequest(from_version="latest", to_version="v1"),
                                               metadata=ANONYMOUS())
    by_id = {uuid.UUID(entry.plant_id).int: entry for entry in reverse.entries}
    assert reverse.from_version.label == "v2" and reverse.changed_count == 6 and reverse.provenance_only_count == 3
    assert by_id[6].change_type == "added" and by_id[9].change_type == "removed"
