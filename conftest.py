def _has_cdn() -> bool:
    from importlib.util import find_spec

    return find_spec("stapel_cdn") is not None


def pytest_configure(config):
    import tempfile

    from django.conf import settings

    from stapel_core.testing import BASE_REST_FRAMEWORK

    config.addinivalue_line("markers", "needs_image_stack: loads libvips (tests/image_stack.py)")

    if not settings.configured:
        settings.configure(
            SECRET_KEY="test-secret-key-not-for-production",
            INSTALLED_APPS=[
                "django.contrib.contenttypes",
                "django.contrib.auth",
                "django.contrib.sessions",
                "django.contrib.staticfiles",
                "django.contrib.admin",
                "django.contrib.messages",
                # Every stapel host gets this from COMMON_INSTALLED_APPS; this
                # instance did not, and core's error catalogues live in THIS
                # app's package directory (stapel_core/django/translations).
                # Without it the instance cannot resolve the forty-two
                # core-owned codes a real deployment resolves fine, so
                # tests/test_error_i18n.py would have been measuring the
                # harness instead of the wheels.
                "stapel_core.django.apps.CommonDjangoConfig",
                "stapel_core.django.users",
                "rest_framework",
                # stapel_attributes is an L1 library (no Django app) — imported,
                # not installed. Listings depends on its value-validation engine
                # and feature-type registry.
                "stapel_listings",
                # The real CDN (test extra): the media-claim proofs run its
                # sweep (tests/test_cdn_claims.py, stapel_cdn.testing).
                *(["stapel_cdn"] if _has_cdn() else []),
            ],
            AUTH_USER_MODEL="users.User",
            STATIC_URL="/static/",
            DATABASES={
                "default": {
                    "ENGINE": "django.db.backends.sqlite3",
                    "NAME": ":memory:",
                }
            },
            DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
            USE_TZ=True,
            ROOT_URLCONF="stapel_listings.tests.urls",
            # Header-gated: it only marks a request service-originated when a
            # matching X-API-KEY is present, so it is inert for every other
            # test. Wired so the service-only `status` action is testable.
            MIDDLEWARE=[
                "stapel_core.django.jwt.middleware.ServiceAPIKeyMiddleware",
            ],
            SERVICE_API_KEY="test-service-key",
            CACHES={
                "default": {
                    "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                }
            },
            # Synchronous in-process comm with schema validation ON, so the
            # committed contracts in schemas/ are enforced by the tests.
            STAPEL_BUS_BACKEND="stapel_core.bus.backends.memory.MemoryBus",
            STAPEL_COMM={
                "OUTBOX_ENABLED": False,
                "ACTION_TRANSPORT": "inprocess",
                "VALIDATE_SCHEMAS": True,
            },
            MIGRATION_MODULES={
                "users": None,
                "listings": None,
                "cdn": None,
            },
            # REQUIRE_DECODER off: the proofs need the claim path, not libvips
            # on the runner. MEDIA_ROOT is a scratch dir per session.
            STAPEL_CDN={"ASSET_TYPES": ("product",), "REQUIRE_DECODER": False},
            MEDIA_ROOT=tempfile.mkdtemp(prefix="stapel_listings_media_"),
            # A harness that writes its own settings must still carry core's
            # exception handler, or DRF's default takes over and every refusal
            # no view code raises — 401/403 from authenticators and permission
            # classes, 404 from get_object_or_404, 405/406/415 from dispatch,
            # 429 from a throttle — answers a bare {"detail": ...} instead of
            # the fleet envelope (stapel_core.error_envelope.W001). Only this
            # one key: the rest of DRF's defaults stay as the suite had them.
            # Read off core's own test preset, never re-typed here.
            REST_FRAMEWORK={
                "EXCEPTION_HANDLER": BASE_REST_FRAMEWORK["EXCEPTION_HANDLER"],
            },
        )
        import django
        django.setup()

        from stapel_core.comm.schemas import autoload_schemas
        autoload_schemas()

        # autoload_schemas only registers emits/ + functions/. Register the
        # consumes/ contracts too so the round-trip tests (a test emitting an
        # event we subscribe to) are schema-validated against the documented
        # shape, not delivered unchecked.
        import json
        from pathlib import Path

        from stapel_core.comm.registry import action_registry

        consumes = Path(__file__).resolve().parent / "schemas" / "consumes"
        for schema_file in sorted(consumes.glob("*.json")):
            action_registry.register_schema(
                schema_file.stem,
                json.loads(schema_file.read_text(encoding="utf-8")),
            )


import copy  # noqa: E402

import pytest  # noqa: E402


@pytest.fixture
def api_client():
    from rest_framework.test import APIClient
    return APIClient()


@pytest.fixture
def without_cdn(monkeypatch):
    """A deployment without a stapel-cdn: refs are opaque strings, nothing is asked."""
    from stapel_core.comm import function_registry

    for name in list(function_registry.names()):
        if name.startswith("cdn."):
            monkeypatch.delitem(function_registry._providers, name)


@pytest.fixture
def capture_events():
    """Factory: ``events = capture_events("listing.published")`` returns a list
    that collects every in-process delivery of that action. Torn down cleanly.
    """
    from stapel_core.comm import action_registry, subscribe_action

    subscribed = []

    def _capture(name):
        events = []

        def handler(event):
            events.append(event)

        subscribe_action(name, handler)
        subscribed.append((name, handler))
        return events

    yield _capture
    for name, handler in subscribed:
        try:
            action_registry._subscribers.get(name, []).remove(handler)
        except (ValueError, AttributeError):
            pass


@pytest.fixture
def user(db):
    from django.contrib.auth import get_user_model
    return get_user_model().objects.create(username="alice", email="alice@example.com")


@pytest.fixture
def other_user(db):
    from django.contrib.auth import get_user_model
    return get_user_model().objects.create(username="bob", email="bob@example.com")


# --- comm stub: categories.features ---------------------------------------

# A small, valid two-feature schema: a mandatory int "mileage" (shown in title)
# and an optional single-select "condition" (shown as a badge).
DEFAULT_FEATURE_DEFS = [
    {
        "id": 1,
        "slug": "mileage",
        "name": "Mileage",
        "mandatory": True,
        "show_at_title": True,
        "config": {"type": "int", "min": 0, "max": 1000000, "postfix": "km"},
    },
    {
        "id": 2,
        "slug": "condition",
        "name": "Condition",
        "mandatory": False,
        "show_as_badge": True,
        "config": {
            "type": "select",
            "maxSelected": 1,
            "options": [
                {"value": "new", "label": "cond.new"},
                {"value": "used", "label": "cond.used"},
            ],
        },
    },
]


@pytest.fixture
def stub_categories():
    """Register a stub ``categories.features`` comm Function.

    Yields the mutable feature-def list so a test can reshape the schema; the
    registration is torn down afterwards so tests stay isolated.
    """
    from stapel_core.comm import register_function
    from stapel_core.comm.registry import function_registry

    # Deep: a test that reshapes a def's nested `config` must not reshape
    # the module default every later test starts from.
    feature_defs = copy.deepcopy(DEFAULT_FEATURE_DEFS)
    revision = {"n": 1}

    def provider(payload):
        return {
            "category_id": payload["category_id"],
            "revision": revision["n"],
            "features": feature_defs,
        }

    register_function("categories.features", provider)
    yield feature_defs
    function_registry._providers.pop("categories.features", None)
    function_registry._schemas.pop("categories.features", None)


# --- comm stub: geo.geohash_encode -----------------------------------------


@pytest.fixture
def stub_geo():
    """Register a stub ``geo.geohash_encode`` comm Function so tests can
    exercise the "geo answers" path — the same way ``stub_categories``
    exercises ``categories.features``. Without this fixture the default test
    settings have no provider registered at all (``stapel_geo`` is not in
    ``INSTALLED_APPS`` here, and this module never depends on it — comm-by-
    name only), which is exactly the "geo unanswered" path
    ``Listing.compute_geohash_draft()`` must degrade through gracefully.

    Deliberately NOT a real geohash algorithm (no pygeohash/stapel-geo
    dependency, even for tests): a deterministic hash of ``(lat, lon)``,
    truncated to ``precision`` characters, proves the model stores whatever
    the provider returns without this library needing to know or replicate
    the encoding itself.
    """
    import hashlib

    from stapel_core.comm import register_function
    from stapel_core.comm.registry import function_registry

    def provider(payload):
        precision = payload.get("precision") or 8
        key = f"{payload['lat']:.6f},{payload['lon']:.6f}".encode()
        return {"geohash": hashlib.sha1(key).hexdigest()[:precision]}

    register_function("geo.geohash_encode", provider)
    yield
    function_registry._providers.pop("geo.geohash_encode", None)
    function_registry._schemas.pop("geo.geohash_encode", None)


@pytest.fixture
def draft_listing(db, user, stub_categories):
    """A DRAFT listing with a valid draft ready to publish."""
    from stapel_listings.models import Listing

    return Listing.objects.create(
        owner=user,
        category_id="7",
        title_draft="Toyota Camry",
        description_draft="A well kept car in great condition.",
        price_draft="15000.00",
        currency="EUR",
        images_draft=["product/abc123"],
        # A place, because since 0.16.0 "ready to publish" INCLUDES one
        # (REQUIRE_LOCATION_ON_PUBLISH, Д71). A fixture named for a state it
        # no longer satisfies is a fixture that tests the wrong thing.
        lat_draft="55.755800",
        lon_draft="37.617300",
        location_label_draft="Тверская улица, 7, Москва, Россия",
        features_draft={
            "mileage": {"type": "int", "value": 42000},
            "condition": {"type": "select", "value": ["used"]},
        },
    )


def pytest_collection_modifyitems(config, items):
    from stapel_listings.tests.image_stack import deselect_without_libvips

    deselect_without_libvips(config, items)
