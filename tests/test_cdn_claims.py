"""Listing photos are claimed, so the CDN's unclaimed-upload sweep never reaps
them — and released when the listing lets them go.

Every test drives the module's own public path (HTTP, the publish service,
the GDPR provider, the user delete) against the real CDN sweep a TTL plus an
hour ahead (``stapel_cdn.testing.sweep_survival``). Since 0.31.0 the claim
belongs to the field type (``images`` / ``images_draft`` are
``CdnRefListField``s). Two holes of the hand-rolled ``save()`` override are
pinned here and are red on 0.30.3:

* the claim was published INSIDE the caller's transaction, so a release in a
  write that then rolled back reached the CDN while the row kept the photo —
  the sweep reaped a live listing's picture;
* deleting the owner cascaded the listings without ``hard_delete()``, so
  their photos were never released (held forever).
"""
from __future__ import annotations

import json
from io import StringIO

import pytest
from django.core.management import call_command
from django.db import transaction
from rest_framework.test import APIClient

from stapel_listings.models import Listing
from stapel_listings.services import publish as publish_service

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _media_root(settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path)


@pytest.fixture
def client(user):
    api = APIClient()
    api.force_authenticate(user=user)
    return api


def _holders(ref):
    from stapel_cdn.models import Image

    return sorted(Image.objects.get(file_hash=ref.split("/")[1]).refs)


def _draft(client, *refs) -> int:
    r = client.post("/listings/listings/", {"category_id": "7"}, format="json")
    assert r.status_code == 201, r.content
    pk = r.data["id"]
    r = client.post(
        f"/listings/listings/{pk}/save-draft/",
        {
            "title_draft": "Toyota Camry",
            "description_draft": "A well kept car in great condition.",
            "price_draft": "15000.00",
            "lat_draft": "55.755800",
            "lon_draft": "37.617300",
            "location_label_draft": "Main street 7",
            "features_draft": {
                "mileage": {"type": "int", "value": 42000},
                "condition": {"type": "select", "value": ["used"]},
            },
            "images_draft": list(refs),
        },
        format="json",
    )
    assert r.status_code == 200, r.content
    return pk


def test_the_claim_key_is_frozen():
    """Fleets already hold claims under `listings/listing/<pk>` (written by the
    hand-rolled sync before 0.31.0); renaming it would orphan every one."""
    from django.utils import timezone
    from stapel_core.django.cdn.claims import claim_key, claim_refs

    pub, draft = f"product/{'a' * 64}", f"product/{'b' * 64}"
    listing = Listing(pk=41, images=[pub], images_draft=[draft, pub])
    assert claim_key(listing) == ("listings", "listing", "41")
    assert claim_refs(listing) == {pub, draft}
    listing.deleted_at = timezone.now()
    assert claim_refs(listing) == frozenset()


@pytest.mark.needs_image_stack
def test_listing_photos_survive_the_sweep(user, client, stub_categories):
    from stapel_cdn.testing import sweep_survival

    with sweep_survival() as media:
        kept, dropped = media.upload_image(user), media.upload_image(user)
        pk = _draft(client, kept, dropped)
        media.assert_survives(kept)
        media.assert_survives(dropped)
        assert _holders(kept) == [f"listings/listing/{pk}"]

        # Dropped from the draft while still published: the union holds it.
        listing = Listing.objects.get(pk=pk)
        publish_service.publish_listing(listing)
        r = client.post(f"/listings/listings/{pk}/save-draft/",
                        {"images_draft": [kept]}, format="json")
        assert r.status_code == 200, r.content
        media.assert_survives(dropped)

        # The next publish promotes the draft: the dropped photo is released.
        publish_service.publish_listing(Listing.objects.get(pk=pk))
        media.assert_reaped(dropped)
        media.assert_survives(kept)

        # Deleting the listing (archived first: a live one refuses) releases the rest.
        r = client.post(f"/listings/listings/{pk}/archive/")
        assert r.status_code == 200, r.content
        media.assert_survives(kept)
        r = client.delete(f"/listings/listings/{pk}/")
        assert r.status_code in (200, 204), r.content
        assert Listing.all_objects.get(pk=pk).deleted_at is not None
        media.assert_reaped(kept)


@pytest.mark.needs_image_stack
def test_a_write_rolled_back_inside_an_outer_transaction_releases_nothing(
    user, client, stub_categories, monkeypatch
):
    """Red on 0.30.3: `save()` published the release inline, inside the
    caller's transaction. In a fleet the CDN is another service: the event
    is gone the moment it is published, the rollback does not recall it, and
    the sweep reaps a photo the listing still shows. (Here the CDN shares the
    test database, so its side rolls back too — the proof is therefore the
    publish itself: nothing may leave before the commit.)"""
    import stapel_core.django.cdn.ref_sync as ref_sync
    from stapel_cdn.testing import sweep_survival

    real = ref_sync.sync_cdn_refs
    published = []

    def spy(service, entity_type, entity_id, old, new):
        published.append((str(entity_id), set(old), set(new)))
        return real(service, entity_type, entity_id, old, new)

    with sweep_survival() as media:
        ref = media.upload_image(user)
        pk = _draft(client, ref)
        media.assert_survives(ref)
        monkeypatch.setattr(ref_sync, "sync_cdn_refs", spy)

        class Abort(Exception):
            pass

        with pytest.raises(Abort):
            with transaction.atomic():
                listing = Listing.objects.get(pk=pk)
                listing.images_draft = []
                listing.save()
                raise Abort()
        media.flush_commit_hooks()
        assert published == [], "a release left for the CDN from a rolled-back write"
        assert Listing.objects.get(pk=pk).images_draft == [ref]
        media.assert_survives(ref)


@pytest.mark.needs_image_stack
def test_deleting_the_owner_releases_the_photos(user, client, stub_categories):
    """Red on 0.30.3: the user cascade bypassed `hard_delete()`, so the photos
    of every listing it took stayed claimed by rows that no longer exist."""
    from stapel_cdn.testing import sweep_survival

    with sweep_survival() as media:
        ref = media.upload_image(user)
        pk = _draft(client, ref)
        media.assert_survives(ref)
        # The CDN row's uploader goes with the user too (SET_NULL), not the media.
        user.delete()
        assert not Listing.all_objects.filter(pk=pk).exists()
        media.assert_reaped(ref)


@pytest.mark.needs_image_stack
def test_gdpr_erasure_releases_the_photos(user, client, stub_categories):
    from stapel_cdn.testing import sweep_survival

    from stapel_listings.gdpr import ListingsGDPRProvider

    with sweep_survival() as media:
        ref = media.upload_image(user)
        _draft(client, ref)
        media.assert_survives(ref)
        ListingsGDPRProvider().delete(user.id)
        media.assert_reaped(ref)


@pytest.mark.needs_image_stack
def test_cdn_claims_sync_restores_a_lost_claim_and_is_idempotent(user, client, stub_categories, monkeypatch):
    """The upgrade procedure: a listing whose claim never reached the CDN is
    re-asserted by `cdn_claims_sync`; a second run reports `added: 0`."""
    import stapel_core.django.cdn.ref_sync as ref_sync
    from stapel_cdn.testing import sweep_survival

    with sweep_survival() as media:
        ref = media.upload_image(user)
        with monkeypatch.context() as lost:
            lost.setattr(ref_sync, "sync_cdn_refs",
                         lambda *a, **k: ref_sync.RefSyncResult(ok=False, errors=["lost"]))
            pk = _draft(client, ref)
            media.flush_commit_hooks()
        assert _holders(ref) == []

        def sync():
            out = StringIO()
            call_command("cdn_claims_sync", "--model", "listings.Listing", "--json", stdout=out)
            return json.loads(out.getvalue())["totals"]

        first = sync()
        assert first["added"] == 1, first
        assert sync()["added"] == 0
        media.assert_survives(ref)
        assert _holders(ref) == [f"listings/listing/{pk}"]


def test_the_migration_changes_no_column():
    """0012 only re-types the two columns as ref fields; the DB type is the
    same (`sqlmigrate listings 0012` prints `-- (no-op)` on PostgreSQL)."""
    from importlib import import_module

    ops = import_module("stapel_listings.migrations.0012_cdn_ref_fields").Migration.operations
    assert [(type(o).__name__, o.name) for o in ops] == [
        ("AlterField", "images"), ("AlterField", "images_draft"),
    ]
