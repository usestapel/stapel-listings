"""A deployment without a stapel-cdn: listings take refs as before."""
import pytest
from rest_framework.test import APIClient

from stapel_listings.models import Listing

pytestmark = pytest.mark.django_db


def test_without_a_cdn_nothing_is_asked(user, without_cdn):
    api = APIClient()
    api.force_authenticate(user=user)
    r = api.post("/listings/listings/", {"images_draft": ["image/a", "video/b"]}, format="json")
    assert r.status_code == 201, r.content
    assert (r.json()["images_draft"], r.json()["images_withheld"]) == (["image/a", "video/b"], [])
    pk = r.json()["id"]
    r = api.post(f"/listings/listings/{pk}/save-draft/", {"images_draft": ["image/c"]}, format="json")
    assert r.status_code == 200 and Listing.objects.get(pk=pk).images_draft == ["image/c"]


def test_the_check_is_silent(without_cdn):
    from stapel_listings.checks import check_image_ownership

    assert check_image_ownership(None) == []
