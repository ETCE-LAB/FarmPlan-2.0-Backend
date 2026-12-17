"""Unit tests without a database: normalization, mapping, resolution, tokens, auth, config."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import re
import time

import pytest

from farmplan_catalog import auth, normalize, properties, queries
from farmplan_catalog.adapters import get_adapter
from farmplan_catalog.adapters.base import RecordRejected
from farmplan_catalog.config import ConfigError, Settings
from farmplan_catalog.datasets import validate_files
from farmplan_catalog.errors import InvalidArgument
from farmplan_catalog.resolution import Observation, build_profile, resolve
from farmplan_catalog.tokens import InvalidPageToken, PageTokenCodec

import support


# ----- normalization -----

def test_absent_values_stay_unknown():
    definition = properties.get("avg_height_cm")
    for value in (None, "", "   ", []):
        assert normalize.normalize_value(definition, value) is normalize.UNKNOWN
    assert not normalize.UNKNOWN


def test_units_are_converted_to_canonical_units():
    assert normalize.normalize_value(properties.get("avg_height_cm"), 2, "m") == Decimal(200)
    assert normalize.normalize_value(properties.get("avg_height_cm"), 10, "in") == Decimal("25.40")
    assert normalize.normalize_value(properties.get("abs_min_temp_c"), -22, "degF") == Decimal(-30)
    assert normalize.normalize_value(properties.get("abs_min_rainfall_mm"), 60, "cm") == 600


def test_invalid_values_are_rejected_with_reason():
    with pytest.raises(normalize.InvalidValue) as error:
        normalize.normalize_value(properties.get("abs_min_ph"), 15)
    assert error.value.reason == "out_of_range"
    with pytest.raises(normalize.InvalidValue):
        normalize.normalize_value(properties.get("edible"), "yes")
    with pytest.raises(normalize.InvalidValue):
        normalize.normalize_value(properties.get("growth_months"), ["foo"])


def test_months_and_lists_are_canonical():
    assert normalize.normalize_value(properties.get("growth_months"), ["jun", "apr", "apr", 5]) == (4, 5, 6)
    assert normalize.normalize_value(properties.get("edible_parts"), ["Fruits", "fruits", "Leaves"]) == ("fruits", "leaves")


def test_canonical_key_unifies_hybrid_sign_case_and_whitespace():
    assert normalize.canonical_key("Mentha × piperita") == normalize.canonical_key("mentha  x   PIPERITA")


def test_storage_reference_rejects_paths():
    assert normalize.storage_reference("media:abc-123") == "media:abc-123"
    for bad in ("/etc/passwd", "file:/etc/passwd", "media:../../x", "C:\\x", "just text"):
        with pytest.raises(normalize.InvalidValue):
            normalize.storage_reference(bad)


# ----- property registry and migrations -----

def test_registry_matches_reference_migration():
    generated = properties.emit_reference_sql()
    stored = (support.SERVICE_ROOT / "migrations/002_reference_data.sql").read_text()
    assert generated.strip() == stored.strip(), "regenerate with python -m farmplan_catalog.properties --emit-sql"


def test_column_properties_exist_in_plant_and_gold_tables():
    schema = (support.SERVICE_ROOT / "migrations/001_create_catalog.sql").read_text()
    for table in ("plant", "plant_version"):
        body = re.search(rf"CREATE TABLE IF NOT EXISTS {table} \((.*?)\n\);", schema, re.S).group(1)
        for definition in properties.COLUMN_PROPERTIES:
            assert re.search(rf"^\s+{definition.code} {re.escape(definition.sql_type)},?$", body, re.M), \
                f"{table}.{definition.code} missing or mistyped"


def test_select_rejects_unknown_selectors():
    assert {p.category for p in properties.select(["environment"])} == {"environment"}
    with pytest.raises(ValueError):
        properties.select(["nope"])


# ----- Trefle adapter -----

def _normalize_fixture(list_id):
    adapter = get_adapter("trefle")
    summaries, details = support.trefle_records(1)
    detail = next(d for d in details if d["_list_id"] == list_id)
    summary = next(s for s in summaries if s["id"] == list_id)
    return adapter.normalize(detail, {"summary": summary})


def test_trefle_mapping_converts_units_and_drops_placeholders():
    plant = _normalize_fixture(1)
    values = {o.code: o.value for o in plant.observations}
    assert plant.scientific_name == "Malus domestica" and plant.family == "Rosaceae"
    assert values["abs_min_ph"] == Decimal("5.5") and values["abs_max_ph"] == Decimal("7.0")
    assert values["abs_min_temp_c"] == Decimal(-30)  # converted from -22 degF
    assert values["avg_height_cm"] == Decimal(400) and values["abs_min_rainfall_mm"] == 600
    assert "row_spacing_cm" not in values  # zero spacing is a placeholder, not a fact
    assert any(i.reason == "zero_placeholder" and i.property == "row_spacing_cm" for i in plant.issues)
    assert "opt_min_temp_c" not in values  # unknown stays unknown, never defaulted
    kinds = {(n.kind, n.name) for n in plant.names}
    assert ("common", "Apple") in kinds and ("synonym", "Malus synonymus") in kinds
    assert {(d.region_code, d.establishment) for d in plant.distributions} == {("GER", "native"), ("CLC", "introduced")}
    assert any(r.id_type == "powo" and r.license == "CC BY 4.0" for r in plant.references)


def test_trefle_out_of_range_year_is_reported_not_imported():
    plant = _normalize_fixture(4)
    assert plant.publication_year is None
    assert any(i.property == "publication_year" for i in plant.issues)


def test_trefle_autonym_collapses_to_parent_and_keeps_synonym():
    first, autonym = _normalize_fixture(1), _normalize_fixture(5)
    assert first.canonical_key == autonym.canonical_key
    assert ("synonym", "Malus domestica subsp. domestica") in {(n.kind, n.name) for n in autonym.names}


def test_trefle_rejects_records_without_name():
    with pytest.raises(RecordRejected):
        get_adapter("trefle").normalize({"id": 1, "_list_id": 1, "main_species": {}}, {})


def test_dataset_files_must_be_relative_and_complete():
    ok = validate_files("trefle", [{"role": "summary", "path": "a/plants.json"}, {"role": "detail", "path": "a/d.json"}])
    assert len(ok) == 2
    for bad in ("/abs/plants.json", "../plants.json", "a/../../x", ".hidden/x"):
        with pytest.raises(InvalidArgument):
            validate_files("trefle", [{"role": "summary", "path": bad}, {"role": "detail", "path": "a/d.json"}])
    with pytest.raises(InvalidArgument):
        validate_files("trefle", [{"role": "summary", "path": "a/plants.json"}])


# ----- conflict resolution -----

def _obs(oid, source, priority, value, quality=None, minutes=0, status="active", kind="external_dataset"):
    return Observation(oid, "avg_height_cm", value, "cm", source, priority, kind, quality,
                       datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=minutes), status)


def test_resolution_order_is_priority_quality_recency_id():
    winner = resolve([_obs(1, "trefle", 50, 100), _obs(2, "official", 100, 200, kind="official"), _obs(3, "user", 10, 300)])
    assert winner["avg_height_cm"].value == 200 and winner["avg_height_cm"].alternative_count == 2
    assert winner["avg_height_cm"].verified
    assert resolve([_obs(1, "a", 50, 1, quality=None), _obs(2, "b", 50, 2, quality=10)])["avg_height_cm"].value == 2
    assert resolve([_obs(1, "a", 50, 1, minutes=5), _obs(2, "b", 50, 2, minutes=1)])["avg_height_cm"].value == 1
    assert resolve([_obs(1, "a", 50, 1), _obs(2, "b", 50, 2)])["avg_height_cm"].value == 2


def test_resolution_is_deterministic_regardless_of_input_order():
    observations = [_obs(i, f"s{i % 3}", 50, i, quality=i % 2 * 10, minutes=i % 4) for i in range(1, 30)]
    expected = resolve(observations)["avg_height_cm"]
    assert resolve(list(reversed(observations)))["avg_height_cm"] == expected


def test_ineligible_statuses_are_ignored():
    assert resolve([_obs(1, "user", 10, 1, status="private")]) == {}
    assert resolve([_obs(1, "user", 10, 1, status="private")], {"active", "private"})["avg_height_cm"].value == 1


def test_profile_hash_ignores_input_order_and_lists_unknowns():
    resolved = resolve([_obs(1, "trefle", 50, 100)])
    names = [{"name": "B", "kind": "common", "language": "en", "source": "trefle"},
             {"name": "A", "kind": "common", "language": "en", "source": "trefle"}]
    profile, digest = build_profile({"scientific_name": "X"}, resolved, names)
    _, digest2 = build_profile({"scientific_name": "X"}, resolved, list(reversed(names)))
    assert digest == digest2
    assert "avg_height_cm" in profile["properties"] and "opt_min_ph" in profile["unknown"]


@pytest.mark.parametrize("field,entries", [
    ("names", [
        {"name": "Apple", "kind": "common", "language": "en", "source": "trefle"},
        {"name": "Apple", "kind": "common", "language": "en", "source": "community"},
    ]),
    ("references", [
        {"source": "trefle", "id_type": "powo", "external_id": "1", "citation": "A"},
        {"source": "trefle", "id_type": "powo", "external_id": "1", "citation": "B"},
    ]),
    ("distributions", [
        {"establishment": "native", "region_code": "GER", "region": "Germany", "source": "trefle"},
        {"establishment": "native", "region_code": "GER", "region": "Germany", "source": "community"},
    ]),
])
def test_profile_hash_has_total_order_for_tied_provenance(field, entries):
    profile, digest = build_profile({}, {}, **{field: entries})
    reversed_profile, reversed_digest = build_profile({}, {}, **{field: list(reversed(entries))})
    assert profile == reversed_profile
    assert digest == reversed_digest


# ----- pagination tokens -----

def test_page_tokens_round_trip_and_reject_tampering():
    codec = PageTokenCodec(b"x" * 32)
    binding = {"v": 1, "f": {"families": ["rosaceae"]}}
    token = codec.encode("plants", binding, ["malus", "id"])
    assert codec.decode(token, "plants", binding) == ["malus", "id"]
    body, signature = token.split(".")
    tampered = body[:-2] + ("AA" if body[-2:] != "AA" else "BB") + "." + signature
    for bad, kind, bind in ((tampered, "plants", binding), (token, "search", binding),
                            (token, "plants", {"v": 2, "f": binding["f"]}), ("garbage", "plants", binding),
                            (token + "x", "plants", binding)):
        with pytest.raises(InvalidPageToken):
            codec.decode(bad, kind, bind)


@pytest.mark.parametrize("token", ["ä.x", "x.ä", ".x", "x.", "x.=", "x.a+b", "x.a/b", "x.a\n"])
def test_page_tokens_reject_non_base64url_input(token):
    with pytest.raises(InvalidPageToken):
        PageTokenCodec(b"x" * 32).decode(token, "plants", {})


def test_page_tokens_expire():
    now = [1_000_000.0]
    codec = PageTokenCodec(b"x" * 32, ttl_seconds=60, clock=lambda: now[0])
    token = codec.encode("plants", {}, [1])
    now[0] += 61
    with pytest.raises(InvalidPageToken):
        codec.decode(token, "plants", {})


def test_page_token_secret_must_be_long():
    with pytest.raises(ValueError):
        PageTokenCodec(b"short")


# ----- caller context -----

SECRET = b"s" * 32


def test_caller_context_round_trip_and_roles():
    caller = auth.verify_caller(SECRET, auth.sign_caller(SECRET, support.ADMIN_ID, "user", "admin", "api-gateway"))
    assert caller.is_admin and caller.is_moderator and caller.is_registered_user
    guest = auth.verify_caller(SECRET, auth.sign_caller(SECRET, support.GUEST_ID, "guest", "guest", "api-gateway"))
    assert not guest.is_registered_user and guest.user_id is not None
    service = auth.verify_caller(SECRET, auth.sign_caller(SECRET, "planning-service", "service", "service", "planning-service"))
    assert service.is_service and service.user_id is None
    anonymous = auth.verify_caller(SECRET, auth.sign_caller(SECRET, "anonymous", "anonymous", "anonymous", "api-gateway"))
    assert anonymous.is_anonymous and anonymous.user_id is None
    assert not (anonymous.is_registered_user or anonymous.is_moderator or anonymous.is_admin)


@pytest.mark.parametrize("token", [
    None, "", "v1.a.b", "v2.x.y",
    auth.sign_caller(b"o" * 32, support.ALICE_ID, "user", "user", "api-gateway"),       # wrong secret
    auth.sign_caller(SECRET, support.ALICE_ID, "user", "user", "api-gateway", now=int(time.time()) - 3600),  # expired
    auth.sign_caller(SECRET, support.ALICE_ID, "user", "user", "api-gateway", lifetime=3600),  # too long-lived
    auth.sign_caller(SECRET, support.ALICE_ID, "guest", "admin", "api-gateway"),        # guest cannot be admin
    auth.sign_caller(SECRET, "not-a-uuid", "user", "user", "api-gateway"),
    auth.sign_caller(SECRET, support.ALICE_ID, "service", "service", "api-gateway"),    # service subject must be a name
    auth.sign_caller(SECRET, "anonymous", "anonymous", "admin", "api-gateway"),          # anonymous cannot hold roles
    auth.sign_caller(SECRET, support.ALICE_ID, "anonymous", "anonymous", "api-gateway"), # anonymous has no user id
    auth.sign_caller(SECRET, "anonymous", "user", "user", "api-gateway"),
])
def test_invalid_caller_contexts_are_rejected(token):
    with pytest.raises(auth.Unauthenticated):
        auth.verify_caller(SECRET, token)


@pytest.mark.parametrize("module_name", [
    "test_grpc", "test_security_regressions", "test_identity_corrections", "test_read_models", "test_uploads",
])
def test_rpc_caller_factories_refresh_tokens_after_collection_delay(monkeypatch, module_name):
    import importlib
    from types import SimpleNamespace

    module = importlib.import_module(module_name)
    clock = [1_700_000_000]
    monkeypatch.setattr(auth, "time", SimpleNamespace(time=lambda: clock[0]))
    callers = [getattr(module, name) for name in
               ("ALICE", "BOB", "ADMIN", "MODERATOR", "GUEST", "ANONYMOUS", "PLANNING")
               if hasattr(module, name)]
    assert callers
    secret = support.INTERNAL_SECRET.encode()
    for factory in callers:
        old_token = dict(factory())[auth.METADATA_KEY]
        original = auth.verify_caller(secret, old_token)
        clock[0] += 600
        with pytest.raises(auth.Unauthenticated, match="expired caller context"):
            auth.verify_caller(secret, old_token)
        fresh_token = dict(factory())[auth.METADATA_KEY]
        assert fresh_token != old_token
        assert auth.verify_caller(secret, fresh_token) == original
        # Fresh test tokens keep the normal short lifetime, not a CI-only bypass.
        with pytest.raises(auth.Unauthenticated, match="expired caller context"):
            auth.verify_caller(secret, fresh_token, now=clock[0] + 91)


def test_tampered_caller_claims_are_rejected():
    token = auth.sign_caller(SECRET, support.ALICE_ID, "user", "user", "api-gateway")
    version, body, signature = token.split(".")
    forged = auth.sign_caller(SECRET, support.ALICE_ID, "user", "admin", "api-gateway").split(".")[1]
    with pytest.raises(auth.Unauthenticated):
        auth.verify_caller(SECRET, f"{version}.{forged}.{signature}")


# ----- configuration -----

def _env(**extra):
    env = {"CATALOG_DATABASE_URL": "postgresql://u:p@h/db", "INTERNAL_AUTH_SECRET": "i" * 32,
           "CATALOG_PAGE_TOKEN_SECRET": "p" * 32}
    env.update(extra)
    return env


def test_settings_defaults_follow_the_specification():
    settings = Settings.from_env(_env())
    assert (settings.default_page_size, settings.max_page_size, settings.planning_batch_size) == (50, 200, 1000)


@pytest.mark.parametrize("env", [
    {"CATALOG_DATABASE_URL": ""},
    {"INTERNAL_AUTH_SECRET": "short"},
    {"CATALOG_MAX_PAGE_SIZE": "10", "CATALOG_DEFAULT_PAGE_SIZE": "50"},
    {"CATALOG_GRPC_PORT": "abc"},
    {"APP_ENV": "production", "INTERNAL_AUTH_SECRET": "local-development-only-internal-auth-secret-change-me"},
    {"APP_ENV": "production", "CATALOG_DATABASE_URL": "postgresql://u:catalog-dev-only@h/db"},
])
def test_invalid_settings_fail_fast(env):
    with pytest.raises(ConfigError):
        Settings.from_env(_env(**env))


# ----- filters and search planning -----

def _filter(**fields):
    from catalog.v1 import catalog_pb2
    return catalog_pb2.PlantFilter(**fields)


def test_filter_uses_bind_parameters_only():
    from catalog.v1 import catalog_pb2
    flt = queries.build_filter(_filter(families=["Rosaceae'; DROP TABLE plant; --"],
                                       ranges=[catalog_pb2.RangeFilter(property="max_height_cm", min=100)],
                                       values=[catalog_pb2.ValueFilter(property="edible", any_of=["true"])]))
    sql, args = flt.render(1)
    assert "DROP" not in sql and "$1" in sql and "$3" in sql
    assert args[0] == ["rosaceae'; drop table plant; --"]


@pytest.mark.parametrize("fields", [
    {"ranges": [{"property": "soil_texture", "min": 1}]},
    {"ranges": [{"property": "max_height_cm"}]},
    {"ranges": [{"property": "max_height_cm", "min": 5, "max": 1}]},
    {"values": [{"property": "max_height_cm", "any_of": ["1"]}]},
    {"values": [{"property": "edible", "any_of": ["maybe"]}]},
    {"has_properties": ["not_a_property"]},
    {"origins": ["alien"]},
    {"native_region_codes": ["GER; --"]},
    {"families": ["x"] * 51},
])
def test_invalid_filters_are_rejected(fields):
    from catalog.v1 import catalog_pb2
    message = catalog_pb2.PlantFilter()
    for key, value in fields.items():
        if key == "ranges":
            message.ranges.extend(catalog_pb2.RangeFilter(**v) for v in value)
        elif key == "values":
            message.values.extend(catalog_pb2.ValueFilter(**v) for v in value)
        else:
            getattr(message, key).extend(value)
    with pytest.raises(InvalidArgument):
        queries.build_filter(message)


def test_filter_canonical_form_is_order_independent():
    a = queries.build_filter(_filter(families=["B", "a"], sources=["trefle"]))
    b = queries.build_filter(_filter(families=["A", "b", "a"], sources=["TREFLE"]))
    assert a.canonical == b.canonical


def test_search_plan_validates_length_and_builds_prefix_query():
    plan = queries.plan_search("  Malus  Dom ", "auto")
    assert plan.query == "malus dom" and plan.tsquery == "malus:* & dom:*"
    for bad in ("", "a", "x" * 201):
        with pytest.raises(InvalidArgument):
            queries.plan_search(bad, "auto")
    assert queries.plan_search("(&|!)", "auto").tsquery is None
