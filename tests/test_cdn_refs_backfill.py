"""The pass that re-asserts listing claims: since 0.31.0 stapel-core's
``cdn_claims_sync`` (``listings_backfill_cdn_refs`` is its deprecated alias
until 0.32.0).

Every event carries ``old_hashes=[]``: the pass only ever ADDS claims
(``apply_ref_sync``'s ``to_remove = old - new`` is empty by construction), so
a rerun — or a run over rows the save-path already claimed — is a no-op on
the CDN side, never a release. The measured path against the real CDN
(``added: 0`` on the second run) is proven in ``tests/test_cdn_claims.py``.
"""
import json
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from stapel_listings.models import Listing

from .refs import R

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _over_the_bus():
    """Without the ``cdn.refs_sync`` Function the pass publishes on the bus
    (``sync_cdn_refs``), which ``capture_sync`` records."""
    from stapel_core.comm import function_registry

    saved = function_registry._providers.pop("cdn.refs_sync", None)
    yield
    if saved is not None:
        function_registry._providers["cdn.refs_sync"] = saved


def _legacy_listing(user, **fields) -> Listing:
    """A row whose claim never reached the CDN: written in the test's
    transaction, whose on-commit publish never runs."""
    defaults = {"owner": user, "category_id": "7"}
    defaults.update(fields)
    return Listing.objects.create(**defaults)


@pytest.fixture
def capture_sync(monkeypatch):
    import stapel_core.django.cdn.ref_sync as ref_sync

    calls = []

    def fake_sync(service, entity_type, entity_id, old_refs, new_refs):
        calls.append(
            (service, entity_type, str(entity_id), list(old_refs), set(new_refs))
        )
        return ref_sync.RefSyncResult(ok=True)

    monkeypatch.setattr(ref_sync, "sync_cdn_refs", fake_sync)
    return calls


def _sync(*args):
    out = StringIO()
    call_command("cdn_claims_sync", "--model", "listings.Listing", "--json", *args, stdout=out)
    return json.loads(out.getvalue())["totals"]


class TestBackfillPass:
    def test_claims_union_of_published_and_draft(self, user, capture_sync):
        listing = _legacy_listing(
            user,
            images=[R("product/pub1")],
            images_draft=[R("product/dr1"), R("product/pub1")],
        )
        result = _sync()
        assert capture_sync == [
            ("listings", "listing", str(listing.pk), [], {R("product/pub1"), R("product/dr1")})
        ]
        assert (result["claims"], result["published"], result["failed"]) == (1, 1, 0)

    def test_skips_rows_without_images(self, user, capture_sync):
        _legacy_listing(user)
        result = _sync()
        assert capture_sync == []
        assert (result["claims"], result["published"]) == (0, 0)

    def test_skips_soft_deleted_rows(self, user, capture_sync):
        _legacy_listing(
            user, images_draft=[R("product/gone")], deleted_at=timezone.now()
        )
        result = _sync()
        assert capture_sync == []
        assert result["claims"] == 0

    def test_dry_run_publishes_nothing(self, user, capture_sync):
        _legacy_listing(user, images_draft=[R("product/a1")])
        result = _sync("--dry-run")
        assert capture_sync == []
        assert (result["claims"], result["published"]) == (1, 0)

    def test_limit_bounds_the_pass(self, user, capture_sync):
        _legacy_listing(user, images_draft=[R("product/a1")])
        _legacy_listing(user, images_draft=[R("product/b2")])
        result = _sync("--limit", "1")
        assert len(capture_sync) == 1
        assert result["published"] == 1

    def test_is_additive_and_rerunnable(self, user, capture_sync):
        _legacy_listing(user, images_draft=[R("product/a1")])
        _sync()
        _sync()
        assert len(capture_sync) == 2
        assert all(old == [] for *_, old, _ in capture_sync)

    def test_bus_failure_fails_the_run(self, user, monkeypatch):
        """The real helper degrades a dead bus to ok=False; the pass counts
        every row and exits non-zero (rerun once the bus is up)."""
        import stapel_core.bus as bus

        def boom(topic, event):
            raise RuntimeError("bus down")

        monkeypatch.setattr(bus, "publish", boom)
        _legacy_listing(user, images_draft=[R("product/a1")])
        _legacy_listing(user, images_draft=[R("product/b2")])
        with pytest.raises(CommandError, match="2 claim publish"):
            _sync()


class TestDeprecatedAlias:
    def test_the_alias_runs_the_core_pass(self, user, capture_sync):
        _legacy_listing(user, images_draft=[R("product/a1")])
        err = StringIO()
        call_command("listings_backfill_cdn_refs", stdout=StringIO(), stderr=err)
        assert "deprecated" in err.getvalue()
        assert len(capture_sync) == 1

    def test_the_alias_dry_run(self, user, capture_sync):
        _legacy_listing(user, images_draft=[R("product/a1")])
        call_command("listings_backfill_cdn_refs", "--dry-run", stdout=StringIO(), stderr=StringIO())
        assert capture_sync == []
