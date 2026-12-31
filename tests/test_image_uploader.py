"""Whose files a listing stores, against the installed stapel-cdn (its real
``cdn.ownership``, ``cdn.describe_many`` and claims)."""
import hashlib
import shutil
import subprocess
from importlib.metadata import version

import pytest

pytest.importorskip("stapel_cdn")

from django.core.files.base import ContentFile  # noqa: E402
from django.core.files.uploadedfile import SimpleUploadedFile  # noqa: E402
from django.db import connection, transaction  # noqa: E402
from django.test.utils import CaptureQueriesContext  # noqa: E402
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate  # noqa: E402
from stapel_core.comm import function_registry  # noqa: E402

from stapel_listings.models import Listing, ListingStatus  # noqa: E402
from stapel_listings.serializers import ListingDraftSerializer  # noqa: E402
from stapel_listings.services import media  # noqa: E402
from stapel_listings.services import publish as publish_service  # noqa: E402

pytestmark = pytest.mark.django_db

URL = "/listings/listings/"
CDN = tuple(int(p) for p in version("stapel-cdn").split(".")[:2])
NOT_OWNED = (403, "error.403.listing_image_not_owned")
UNAVAILABLE = (503, "error.503.listing_image_unavailable")


@pytest.fixture(autouse=True)
def _media_root(settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path)


def client_for(user):
    api = APIClient()
    api.force_authenticate(user=user)
    return api


def said(response):
    body = response.json()
    return response.status_code, body.get("localizable_error")


def _store(model, owner, text, ext, **fields):
    data = text.encode()
    row = model(file_hash=hashlib.sha256(data).hexdigest(), original_filename=f"a{ext}",
                file_extension=ext, original_size=len(data), uploaded_by=owner, **fields)
    row.original.save(f"a{ext}", ContentFile(data), save=False)
    row.save()
    return row.file_hash


def picture(owner, text="a"):
    from stapel_cdn.models import Image

    return "product/" + _store(Image, owner, text, ".jpg", type="product")


def document(owner, text="a"):
    from stapel_cdn.models import File

    return "file/" + _store(File, owner, text, ".pdf", mime_type="application/pdf")


def voice(owner, text="a"):
    from stapel_cdn.models import Audio

    return "audio/" + _store(Audio, owner, text, ".ogg", mime_type="audio/ogg")


@pytest.fixture(scope="session")
def clip(tmp_path_factory):
    """A video file; without ffmpeg only the head of one, which stapel-cdn then stores as it is."""
    if shutil.which("ffmpeg") is None:
        return b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 64
    path = tmp_path_factory.mktemp("clip") / "clip.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=d=1:s=64x48:r=5",
                    "-pix_fmt", "yuv420p", str(path)], check=True)
    return path.read_bytes()


@pytest.fixture
def video(clip):
    """``video(owner)``: the ref of a video ``owner`` uploaded over HTTP."""
    from stapel_cdn.models import Video
    from stapel_cdn.views import VideoUploadView

    def upload(owner):
        request = APIRequestFactory().post(
            "/", {"file": SimpleUploadedFile("clip.mp4", clip, "video/mp4")}, format="multipart")
        force_authenticate(request, user=owner)
        response = VideoUploadView.as_view()(request)
        assert response.status_code in (200, 201), response.data
        return f"video/{Video.objects.get(pk=response.data['video']['id']).file_hash}"
    return upload


@pytest.fixture
def ownership(monkeypatch):
    """``ownership(fn)`` puts ``fn`` in the place of ``cdn.ownership``; the calls are kept.
    ``before`` runs ahead of each answer."""
    real = function_registry._providers["cdn.ownership"]
    calls = []

    def install(fn=None, before=None):
        def answer(payload):
            calls.append(payload)
            if before is not None:
                before(payload)
            return (fn or real)(payload)
        monkeypatch.setitem(function_registry._providers, "cdn.ownership", answer)
        return calls
    return install


@pytest.fixture
def described(monkeypatch):
    """The payloads of ``cdn.describe_many``."""
    real, calls = function_registry._providers["cdn.describe_many"], []
    monkeypatch.setitem(function_registry._providers, "cdn.describe_many",
                        lambda p: calls.append(p) or real(p))
    return calls


def _down(payload):
    raise RuntimeError("cdn is down")


def _all_owned(payload):
    return {"items": [{"ref": r, "exists": True, "owned": True} for r in payload["refs"]]}


def _add(user, listing, *refs, door="save-draft", **more):
    api, body = client_for(user), {"images_draft": list(refs), **more}
    if door == "save-draft":
        return api.post(f"{URL}{listing.pk}/save-draft/", body, format="json")
    return getattr(api, door)(f"{URL}{listing.pk}/", body, format="json")


# ── the doors ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("kind", [picture, document, voice])
def test_a_new_listing_takes_own_uploads_only(user, other_user, kind):
    own, foreign = kind(user, "own"), kind(other_user, "foreign")
    r = client_for(user).post(URL, {"images_draft": [own]}, format="json")
    assert r.status_code == 201 and r.json()["images_draft"] == [own]
    missing = own.split("/")[0] + "/" + "0" * 64
    for refs in ([foreign], [own, foreign], [missing], ["https://example.com/a.jpg"], ["a/b/c"]):
        r = client_for(user).post(URL, {"images_draft": refs}, format="json")
        assert said(r) == NOT_OWNED, refs
    assert Listing.all_objects.count() == 1


@pytest.mark.parametrize("door", ["save-draft", "patch", "put"])
def test_an_edit_takes_own_uploads_only(user, other_user, door):
    listing = Listing.objects.create(owner=user, title_draft="old")
    r = _add(user, listing, picture(other_user), door=door, title_draft="new")
    assert said(r) == NOT_OWNED
    listing.refresh_from_db()
    assert (listing.images_draft, listing.title_draft) == ([], "old")
    own = picture(user, "own")
    r = _add(user, listing, own, door=door, title_draft="new")
    assert r.status_code == 200, r.content
    listing.refresh_from_db()
    assert (listing.images_draft, listing.title_draft) == ([own], "new")


def test_a_video_is_a_file_like_the_others(user, other_user, video):
    listing = Listing.objects.create(owner=user)
    ref = video(other_user)
    assert said(_add(user, listing, ref)) == NOT_OWNED
    assert video(user) == ref  # the same bytes, now the account's own upload too
    assert _add(user, listing, ref).status_code == 200


@pytest.mark.parametrize("answer", [
    _down, lambda p: {}, lambda p: None, lambda p: {"items": []}, lambda p: {"items": [None]},
    lambda p: {"items": [{"ref": r, "exists": True, "owner_id": "1"} for r in p["refs"]]},
    lambda p: {"items": [{"ref": r, "owned": True} for r in p["refs"]]},
])
def test_no_complete_answer_is_503_and_the_repeat_stores(user, ownership, answer):
    own = picture(user)
    listing = Listing.objects.create(owner=user, title_draft="old")
    ownership(answer)
    assert said(client_for(user).post(URL, {"images_draft": [own]}, format="json")) == UNAVAILABLE
    assert said(_add(user, listing, own, title_draft="new")) == UNAVAILABLE
    listing.refresh_from_db()
    assert (listing.images_draft, listing.title_draft, Listing.objects.count()) == ([], "old", 1)
    ownership()
    assert [_add(user, listing, own, title_draft="new").status_code for _ in range(2)] == [200, 200]
    assert client_for(user).post(URL, {"images_draft": [own]}, format="json").status_code == 201


def test_a_refused_payload_is_not_asked_about(user, ownership):
    calls = ownership()
    r = client_for(user).post(URL, {"images_draft": [picture(user)], "price_draft": -1}, format="json")
    assert r.status_code == 400 and calls == []


def test_what_the_listing_holds_is_not_asked_about(user, other_user, ownership):
    """Old rows with other people's files: kept, reordered and dropped with the CDN silent."""
    published, draft = picture(other_user, "1"), picture(other_user, "2")
    listing = Listing.objects.create(owner=user, images=[published], images_draft=[draft, published])
    calls = ownership(_down)
    for refs in ([published, draft], [draft], [draft, published], []):
        assert _add(user, listing, *refs, title_draft="t").status_code == 200, refs
    assert calls == []
    # the published side still holds one; the other is a new one when it comes back
    assert _add(user, listing, published).status_code == 200 and calls == []
    assert said(_add(user, listing, published, draft)) == UNAVAILABLE
    assert [c["refs"] for c in calls] == [[draft]]


def test_only_new_refs_are_asked_about_and_for_the_account_of_the_request(user, other_user, ownership):
    old, own = picture(other_user, "old"), picture(user, "own")
    listing = Listing.objects.create(owner=user, images_draft=[old])
    calls = ownership()
    assert _add(user, listing, own, old, own).status_code == 200
    assert calls == [{"refs": [own], "owner_id": str(user.pk)}]


def test_publishing_asks_nothing(draft_listing, user, ownership):
    calls = ownership(_down)
    r = client_for(user).post(f"{URL}{draft_listing.pk}/publish/")
    assert r.status_code == 200, r.content
    draft_listing.refresh_from_db()
    assert draft_listing.images == ["product/abc123"] and calls == []


def test_a_picture_of_a_service_pool(user):
    """stapel-cdn before 0.37 does not say ``shared``."""
    listing = Listing.objects.create(owner=user)
    r = _add(user, listing, picture(None))
    assert r.status_code == (200 if CDN >= (0, 37) else 403)


def test_more_refs_than_one_question_takes(user, ownership):
    listing = Listing.objects.create(owner=user)
    calls = ownership(_all_owned)
    refs = [f"product/{n:064x}" for n in range(201)]
    assert _add(user, listing, *refs).status_code == 200
    assert [len(c["refs"]) for c in calls] == [100, 100, 1]
    # the first batch with a refusal ends it
    calls.clear()
    ownership(lambda p: {"items": [{"ref": r, "exists": False} for r in p["refs"]]})
    more = [f"product/{n:064x}" for n in range(300, 501)]
    assert said(_add(user, listing, *more)) == NOT_OWNED and len(calls) == 1


# ── what changes while the CDN is asked ───────────────────────────────────


def test_a_write_made_meanwhile_is_not_written_over(user, ownership):
    own = picture(user)
    listing = Listing.objects.create(owner=user, title_draft="old")

    def meanwhile(payload):
        row = Listing.objects.get(pk=listing.pk)
        row.title_draft, row.status = "meanwhile", ListingStatus.ARCHIVED
        row.save()

    ownership(before=meanwhile)
    assert _add(user, listing, own).status_code == 200
    listing.refresh_from_db()
    assert (listing.title_draft, listing.status, listing.images_draft) == ("meanwhile", "archived", [own])


def test_media_stored_meanwhile_is_not_written_over(user, ownership):
    old, own = picture(user, "old"), picture(user)
    listing = Listing.objects.create(owner=user, images=[old])

    def meanwhile(payload):
        row = Listing.objects.get(pk=listing.pk)
        row.images = []
        row.save()

    ownership(before=meanwhile)
    assert _add(user, listing, own).status_code == 200
    listing.refresh_from_db()
    assert (listing.images, listing.images_draft) == ([], [own])


@pytest.mark.parametrize("adds_a_file", [False, True])
def test_what_a_host_sets_on_the_row_before_save_is_stored(user, adds_a_file):
    from stapel_listings.views import ListingViewSet

    class Moderated(ListingViewSet):
        def perform_update(self, serializer):
            serializer.instance.moderation_status = "pending"
            serializer.instance.description_draft = "set by host"
            serializer.save()

    listing = Listing.objects.create(owner=user, moderation_status="approved")
    body = {"images_draft": [picture(user)]} if adds_a_file else {"title_draft": "t"}
    request = APIRequestFactory().patch("/", body, format="json")
    force_authenticate(request, user=user)
    response = Moderated.as_view({"patch": "partial_update"})(request, pk=str(listing.pk))
    assert response.status_code == 200, response.data
    listing.refresh_from_db()
    assert (listing.moderation_status, listing.description_draft) == ("pending", "set by host")


def test_host_values_and_a_write_made_meanwhile_are_both_kept(user, ownership):
    refs = [picture(user, str(n)) for n in range(4)]
    listing = Listing.objects.create(owner=user, images_draft=refs[:1], draft_meta={"a": 1})

    def stored(payload):
        row = Listing.objects.get(pk=listing.pk)
        if len(calls) == 1:  # dropping a held ref makes it ask a second time
            row.images_draft, row.title_draft, row.draft_meta = [], "first", {"a": 2}
        else:
            row.title_draft = f"{row.title_draft}+"
        row.status = ListingStatus.ARCHIVED
        row.save()

    def save(serializer, **data):
        serializer.initial_data = data
        serializer.is_valid(raise_exception=True)
        # one is set, one is changed in place
        serializer.instance.moderation_status = "pending"
        serializer.instance.draft_meta["host"] = len(calls)
        serializer.save()
        listing.refresh_from_db()
        return listing.title_draft, listing.status, listing.moderation_status

    calls = ownership(before=stored)
    serializer = ListingDraftSerializer(Listing.objects.get(pk=listing.pk), data={}, partial=True,
                                        context=_as(user))
    assert save(serializer, images_draft=refs[:2], draft_meta={"sent": 1}, language="de") == (
        "first+", "archived", "pending")
    assert len(calls) == 2 and listing.images_draft == refs[:2]
    assert listing.draft_meta == {"a": 1, "host": 0, "sent": 1}  # the host's value is the base
    # what the first save stored is not taken for the host's in the second
    del serializer._validated_data
    Listing.objects.filter(pk=listing.pk).update(language="fr")
    assert save(serializer, images_draft=refs[:3]) == ("first++", "archived", "pending")
    assert listing.language == "fr"


def test_remembering_the_row_costs_no_query(user, django_assert_num_queries):
    Listing.objects.create(owner=user)
    row = Listing.objects.only("id", "images_draft").get()
    with django_assert_num_queries(0):
        ListingDraftSerializer(row)
        ListingDraftSerializer(Listing.objects.all(), many=True)


@pytest.mark.parametrize("given", ["deferred", "another row"])
def test_only_a_known_value_can_be_the_hosts(user, ownership, given):
    """A field loaded later, or a row the serializer was not made for."""
    listing = Listing.objects.create(owner=user, title_draft="old")
    row = Listing.objects.get(pk=listing.pk)
    first = Listing.objects.defer("title_draft").get(pk=listing.pk)
    if given == "another row":
        first = Listing.objects.create(owner=user)
    serializer = ListingDraftSerializer(first, data={"images_draft": [picture(user)]},
                                        partial=True, context=_as(user))
    serializer.is_valid(raise_exception=True)

    def meanwhile(payload):
        row = Listing.objects.get(pk=listing.pk)
        row.title_draft = "meanwhile"
        row.save()

    ownership(before=meanwhile)
    if given == "deferred":
        assert first.title_draft == "old"
        serializer.save()
    else:
        serializer.update(row, serializer.validated_data)
    listing.refresh_from_db()
    assert listing.title_draft == "meanwhile" and len(listing.images_draft) == 1


def test_a_listing_deleted_meanwhile_stays_deleted(user, ownership):
    own = picture(user)
    listing = Listing.objects.create(owner=user)
    ownership(before=lambda p: Listing.objects.get(pk=listing.pk).delete())
    _add(user, listing, own)
    assert Listing.all_objects.get(pk=listing.pk).deleted_at is not None
    gone = Listing.objects.create(owner=user)
    ownership(before=lambda p: Listing.objects.get(pk=gone.pk).hard_delete())
    assert said(_add(user, gone, own)) == (404, "error.404.listing_not_found")


def test_a_held_ref_dropped_meanwhile_is_asked_about(user, other_user, ownership):
    old, foreign, own = picture(user, "old"), picture(other_user, "f"), picture(user, "own")
    listing = Listing.objects.create(owner=user, images_draft=[old, foreign])

    def hold(refs):
        row = Listing.objects.get(pk=listing.pk)
        row.images_draft = refs
        row.save()

    calls = ownership(before=lambda p: hold([old]))
    assert said(_add(user, listing, old, foreign, own)) == NOT_OWNED
    # the second question covers the whole request: whatever changes then, there is no third
    assert [c["refs"] for c in calls] == [[own], [foreign, old]]
    listing.refresh_from_db()
    assert listing.images_draft == [old]
    hold([old, foreign])
    calls.clear()
    ownership(before=lambda p: hold([foreign] if len(calls) == 1 else []))
    assert said(_add(user, listing, old, foreign, own)) == NOT_OWNED and len(calls) == 2


def _meanwhile(ownership, user, listing, **body):
    """``body`` is saved by another request while the first one's file is asked about."""
    def save(payload):
        if len(calls) == 1:
            r = client_for(user).post(f"{URL}{listing.pk}/save-draft/", body, format="json")
            assert r.status_code == 200, r.content
    calls = ownership(before=save)
    calls.clear()
    return calls


def test_draft_meta_saved_meanwhile_is_merged(user, ownership, settings):
    listing = Listing.objects.create(owner=user, draft_meta={"a": 1, "b": 1})
    _meanwhile(ownership, user, listing, draft_meta={"title": "ai", "b": 2})
    r = _add(user, listing, picture(user), draft_meta={"photo": "seller"})
    assert r.status_code == 200, r.content
    listing.refresh_from_db()
    assert listing.draft_meta == {"a": 1, "b": 2, "title": "ai", "photo": "seller"}
    # the size is that of the merged value; null clears whatever was stored
    settings.STAPEL_LISTINGS = {**getattr(settings, "STAPEL_LISTINGS", {}), "DRAFT_META_MAX_BYTES": 100}
    _meanwhile(ownership, user, listing, draft_meta={"x": "x" * 30})
    r = _add(user, listing, picture(user, "2"), draft_meta={"y": "y" * 30})
    assert said(r) == (400, "error.400.listing_draft_meta_too_large")
    listing.refresh_from_db()
    assert len(listing.images_draft) == 1 and "x" in listing.draft_meta
    _meanwhile(ownership, user, listing, draft_meta={"z": 1})
    assert _add(user, listing, picture(user, "3"), draft_meta=None).status_code == 200
    listing.refresh_from_db()
    assert listing.draft_meta is None


@pytest.mark.parametrize("before, meanwhile, sent, stored", [
    ((True, 0), {"countable": False}, {"stock_quantity": 3}, None),
    ((False, None), {"countable": True, "stock_quantity": 5}, {"stock_quantity": None}, None),
    ((False, None), {"countable": True, "stock_quantity": 5}, {}, (True, 5)),
    ((True, 2), {"countable": False}, {}, (False, None)),
    ((True, 2), {"stock_quantity": 7}, {"countable": False}, (False, None)),
])
def test_the_stock_is_decided_by_the_row_as_it_is_now(user, ownership, before, meanwhile, sent, stored):
    listing = Listing.objects.create(owner=user, countable=before[0], stock_quantity=before[1])
    _meanwhile(ownership, user, listing, **meanwhile)
    r = _add(user, listing, picture(user), **sent)
    listing.refresh_from_db()
    if stored is None:
        assert r.status_code == 400 and "stock_quantity" in r.content.decode(), r.content
        assert listing.images_draft == []
    else:
        assert r.status_code == 200, r.content
        assert (listing.countable, listing.stock_quantity) == stored


def test_a_value_a_subclass_decided_stays(user, ownership):
    class Service(ListingDraftSerializer):
        def validate(self, attrs):
            return {**super().validate(attrs), "countable": False, "stock_quantity": None}

    listing = Listing.objects.create(owner=user)
    _meanwhile(ownership, user, listing, stock_quantity=4)
    data = {"images_draft": [picture(user)], "stock_quantity": 2}
    serializer = Service(listing, data=data, partial=True, context=_as(user))
    serializer.is_valid(raise_exception=True)
    serializer.save()
    listing.refresh_from_db()
    assert (listing.countable, listing.stock_quantity) == (False, None)


# ── every way the serializer writes ───────────────────────────────────────


def _as(user):
    from types import SimpleNamespace

    return {"request": SimpleNamespace(user=user)}


def _many(user, *rows, context, cls=ListingDraftSerializer):
    serializer = cls(data=[{"images_draft": refs} for refs in rows], many=True, context=context)
    serializer.is_valid(raise_exception=True)
    return serializer, lambda: serializer.save(owner=user)


def test_a_list_is_asked_about_once_and_before_anything_is_stored(user, other_user, ownership):
    from stapel_core.django.api.errors import StapelServiceError

    a, b, foreign = picture(user, "a"), picture(user, "b"), picture(other_user, "f")
    calls = ownership()
    with pytest.raises(StapelServiceError) as refused:
        _many(user, [a], [foreign], context=_as(user))[1]()
    assert refused.value.http_status == 403 and Listing.objects.count() == 0
    calls.clear()
    serializer, save = _many(user, [a], [b, a], [], context=_as(user))
    assert [row.images_draft for row in save()] == [[a], [b, a], []]
    assert calls == [{"refs": [a, b], "owner_id": str(user.pk)}]
    assert [row["images_withheld"] for row in serializer.data] == [[], [], []]
    calls.clear()
    with pytest.raises(TypeError, match="images_vouched"):
        _many(user, [a], context={})[1]()
    assert Listing.objects.count() == 3
    assert len(_many(user, [foreign], context={"images_vouched": True})[1]()) == 1 and calls == []


def test_a_list_with_a_new_document_says_not_known_yet(user):
    serializer, save = _many(user, [document(user)], [picture(user)], context=_as(user))
    save()  # in the transaction of the test the claims are not made yet
    assert [row["images_withheld"] for row in serializer.data] == [None, []]


def test_create_and_update_check_without_save(user, other_user, ownership):
    """A list serializer of the host calls them on its child."""
    from rest_framework import serializers
    from stapel_core.django.api.errors import StapelServiceError

    class Rows(serializers.ListSerializer):
        def update(self, instance, validated_data):
            return [self.child.update(row, data) for row, data in zip(instance, validated_data)]

    class Draft(ListingDraftSerializer):
        class Meta(ListingDraftSerializer.Meta):
            list_serializer_class = Rows

    own, foreign = picture(user), picture(other_user, "f")
    listing = Listing.objects.create(owner=user, draft_meta={"a": 1})
    with pytest.raises(StapelServiceError):
        _many(user, [foreign], context=_as(user), cls=Draft)[1]()
    with pytest.raises(TypeError, match="images_vouched"):
        _many(user, [own], context={}, cls=Draft)[1]()

    def update(context, ref):
        serializer = Draft([listing], data=[{"images_draft": [ref], "draft_meta": {"b": 1}}],
                           many=True, partial=True, context=context)
        serializer.child.instance = None  # the row is not known when the list is validated
        serializer.is_valid(raise_exception=True)
        return serializer.save()

    with pytest.raises(StapelServiceError):
        update(_as(user), foreign)
    with pytest.raises(TypeError, match="images_vouched"):
        update({}, own)
    calls = _meanwhile(ownership, user, listing, draft_meta={"title": "ai"})
    update(_as(user), own)
    listing.refresh_from_db()
    assert listing.images_draft == [own] and len(calls) == 1
    assert listing.draft_meta == {"a": 1, "title": "ai", "b": 1}


def test_a_subclass_that_replaces_create_is_checked(user, other_user):
    from stapel_core.django.api.errors import StapelServiceError

    class Own(ListingDraftSerializer):
        def create(self, validated_data):
            return Listing.objects.create(**validated_data)

    serializer = Own(data={"images_draft": [picture(other_user)]}, context=_as(user))
    serializer.is_valid(raise_exception=True)
    with pytest.raises(StapelServiceError):
        serializer.save(owner=user)


def test_one_write_asks_once(user, ownership):
    listing, own = Listing.objects.create(owner=user), picture(user)
    calls = ownership()
    assert client_for(user).post(URL, {"images_draft": [own]}, format="json").status_code == 201
    assert _add(user, listing, own).status_code == 200
    assert len(calls) == 2
    # the next save of the same serializer is another write
    serializer = ListingDraftSerializer(data={"images_draft": [own]}, context=_as(user))
    serializer.is_valid(raise_exception=True)
    serializer.save(owner=user)
    serializer.instance = None
    serializer.save(owner=user)
    assert len(calls) == 4
    serializer.create({"owner": user, "images_draft": [own]})
    assert len(calls) == 5


def test_a_ref_a_subclass_adds_in_update_is_asked_about_alone(user, ownership):
    held, own, more = picture(user, "held"), picture(user, "own"), picture(user, "more")

    class Watermarked(ListingDraftSerializer):
        def update(self, instance, validated_data):
            refs = [*validated_data["images_draft"], more]
            return super().update(instance, {**validated_data, "images_draft": refs})

    listing, calls = Listing.objects.create(owner=user, images_draft=[held]), ownership()
    serializer = Watermarked(listing, data={"images_draft": [held, own]}, partial=True, context=_as(user))
    serializer.is_valid(raise_exception=True)
    assert serializer.save().images_draft == [held, own, more]
    assert [c["refs"] for c in calls] == [[own], [more]]


# ── who vouches ───────────────────────────────────────────────────────────


def test_a_server_side_caller_vouches(user, other_user, ownership):
    foreign, calls = picture(other_user), ownership()
    data = {"images_draft": [foreign]}
    serializer = ListingDraftSerializer(data=data)
    serializer.is_valid(raise_exception=True)
    with pytest.raises(TypeError, match="images_vouched"):
        serializer.save(owner=user)
    assert Listing.objects.count() == 0
    serializer = ListingDraftSerializer(data=data, context={"images_vouched": True})
    serializer.is_valid(raise_exception=True)
    assert serializer.save(owner=user).images_draft == [foreign] and calls == []


def test_a_request_cannot_vouch(user, other_user):
    listing = Listing.objects.create(owner=user)
    assert said(_add(user, listing, picture(other_user), images_vouched=True)) == NOT_OWNED


def test_a_subclass_that_takes_the_published_side_is_checked_too(user, other_user):
    from types import SimpleNamespace

    from rest_framework import serializers
    from stapel_core.django.api.errors import StapelServiceError

    class Import(ListingDraftSerializer):
        images = serializers.ListField(child=serializers.CharField())

        class Meta(ListingDraftSerializer.Meta):
            fields = [*ListingDraftSerializer.Meta.fields, "images"]

    serializer = Import(data={"images": [picture(other_user)]},
                        context={"request": SimpleNamespace(user=user)})
    serializer.is_valid(raise_exception=True)
    with pytest.raises(StapelServiceError) as refused:
        serializer.save(owner=user)
    assert refused.value.http_status == 403


def test_check_refs_for_an_endpoint_of_the_host(user, other_user):
    from stapel_core.django.api.errors import StapelServiceError

    foreign = picture(other_user)
    media.check_refs([picture(user, "own")], actor=str(user.pk))
    media.check_refs([foreign], actor=str(user.pk), stored=[foreign])
    with pytest.raises(StapelServiceError):
        media.check_refs([foreign], actor=str(user.pk))


def _admin_form(staff, listing, **changes):
    """The change form of the admin, sent back with ``changes``."""
    import json

    from django.contrib.admin.sites import site
    from django.test import RequestFactory

    from stapel_listings.admin import ListingAdmin

    request = RequestFactory().post("/")
    request.user = staff
    form_class = ListingAdmin(Listing, site).get_form(request, listing, change=True)
    unbound = form_class(instance=listing)
    data = {n: unbound.get_initial_for_field(f, n) for n, f in unbound.fields.items()}
    data = {n: getattr(v, "pk", v) for n, v in {**data, **changes}.items()}
    data = {n: json.dumps(v) if isinstance(v, (list, dict)) else v for n, v in data.items() if v is not None}
    return form_class(data=data, instance=listing)


def test_a_staff_member_in_the_admin(user, other_user, ownership):
    """What the listing holds stays; a new file has to be the staff member's own upload."""
    staff = other_user
    staff.is_staff = staff.is_superuser = True
    staff.save()
    old = picture(user, "old")
    listing = Listing.objects.create(owner=user, title="t", title_draft="t", images=[old], images_draft=[old])
    form = _admin_form(staff, listing, images_draft=[old, picture(staff, "own")])
    assert form.is_valid(), form.errors
    for name in ("images", "images_draft"):
        form = _admin_form(staff, listing, **{name: [old, picture(user, name)]})
        assert list(form.errors) == [name]
    calls = ownership(_down)
    assert _admin_form(staff, listing, images_draft=[], title="new").is_valid() and calls == []
    assert list(_admin_form(staff, listing, images_draft=[picture(staff, "2")]).errors) == ["images_draft"]


@pytest.mark.parametrize("value", [[{"ref": "a"}], [["a"]], [1], [None], {"product/a": 1}, '"product/a"'])
def test_the_admin_takes_a_list_of_strings(user, other_user, value):
    staff = other_user
    staff.is_staff = staff.is_superuser = True
    staff.save()
    listing = Listing.objects.create(owner=user, title="t", title_draft="t")
    for name in ("images", "images_draft"):
        form = _admin_form(staff, listing, **{name: value})
        assert list(form.errors) == [name] and "file refs" in str(form.errors)
    # what an old row holds does not stop an edit of something else
    listing = Listing.objects.create(owner=user, title="t", title_draft="t", images_draft=[1])
    for change in ({"title": "new"}, {"images_draft": ""}):
        form = _admin_form(staff, listing, **change)
        assert form.is_valid(), form.errors


# ── without a CDN ─────────────────────────────────────────────────────────


def test_a_cdn_is_seen_in_the_routes_and_assumed_over_a_bus(settings, without_cdn):
    comm = dict(settings.STAPEL_COMM)
    assert media.cdn_configured() is False
    settings.STAPEL_COMM = {**comm, "FUNCTION_TRANSPORT": "http", "FUNCTION_ROUTES": {"cdn.": "http://cdn"}}
    assert media.cdn_configured() is True
    settings.STAPEL_COMM = {**comm, "FUNCTION_TRANSPORT": "nats"}
    assert media.cdn_configured() is True
    settings.STAPEL_LISTINGS = {"MEDIA_FUNCTION": ""}
    assert media.cdn_configured() is False


def test_the_checks_name_a_cdn_that_cannot_be_asked(monkeypatch, settings):
    from stapel_listings.checks import check_image_ownership

    def ids():
        return [w.id for w in check_image_ownership(None)]

    assert ids() == []
    monkeypatch.delitem(function_registry._providers, "cdn.ownership")
    assert ids() == ["stapel_listings.W002"]
    for name in ("cdn.describe", "cdn.describe_many"):
        monkeypatch.delitem(function_registry._providers, name)
    assert ids() == []
    comm = dict(settings.STAPEL_COMM)
    settings.STAPEL_COMM = {**comm, "FUNCTION_TRANSPORT": "http", "FUNCTION_ROUTES": {"geo.": "http://geo"}}
    assert ids() == ["stapel_listings.W003"]
    assert "No route leads to a stapel-cdn" in check_image_ownership(None)[0].msg
    # a CDN that is routed for something else is named; its host is not refused
    settings.STAPEL_COMM = {**comm, "FUNCTION_TRANSPORT": "http",
                            "FUNCTION_ROUTES": {"cdn.refs_sync": "http://cdn"}}
    assert ids() == ["stapel_listings.W003"] and media.cdn_configured() is False
    assert "cdn.refs_sync" in check_image_ownership(None)[0].msg
    settings.STAPEL_LISTINGS = {"MEDIA_FUNCTION": ""}
    assert ids() == []


# ── a video readers do not get ────────────────────────────────────────────


def _claim(ref, holder, **more):
    from stapel_core.comm import call

    service, entity, pk = holder.split("/")
    return call("cdn.refs_sync", {"service": service, "entity_type": entity, "entity_id": pk,
                                  "old_hashes": [], "new_hashes": [ref], **more})


@pytest.mark.django_db(transaction=True)
def test_a_video_the_listing_shows_is_not_withheld(user, video, described):
    listing = Listing.objects.create(owner=user)
    r = _add(user, listing, video(user))
    assert (r.status_code, r.json()["images_withheld"]) == (200, [])
    assert client_for(user).get(f"{URL}{listing.pk}/draft/").json()["images_withheld"] == []
    assert len(described) == 2 and not {"allow_private_urls", "viewer_id"} & set(described[0])


@pytest.mark.skipif(CDN < (0, 38), reason="videos are private from stapel-cdn 0.38")
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("policy", ["withhold", "copy"])
def test_a_withheld_video_is_named_to_the_author(user, video, settings, policy):
    settings.STAPEL_CDN = {**settings.STAPEL_CDN, "VIDEO_PUBLISH_UNPROVEN": policy}
    listing, ref = Listing.objects.create(owner=user), video(user)
    _claim(ref, "chat/message/1", owner_id=str(user.pk))
    named = [ref] if policy == "withhold" else []
    r = _add(user, listing, picture(user), ref)
    assert (r.status_code, r.json()["images_withheld"]) == (200, named)
    assert r.json()["images_draft"][1] == ref  # stored all the same
    assert client_for(user).get(f"{URL}{listing.pk}/draft/").json()["images_withheld"] == named


@pytest.mark.skipif(CDN < (0, 38), reason="videos are private from stapel-cdn 0.38")
@pytest.mark.django_db(transaction=True)
def test_not_known_yet_is_null(user, video, monkeypatch, settings):
    """In an open transaction the claim of a new video is not made yet."""
    listing, ref = Listing.objects.create(owner=user), video(user)
    with transaction.atomic():
        r = _add(user, listing, ref)
        assert (r.status_code, r.json()["images_withheld"]) == (200, None)
    draft = f"{URL}{listing.pk}/draft/"
    assert client_for(user).get(draft).json()["images_withheld"] == []
    with transaction.atomic():  # nothing new was added: the answer is known
        assert _add(user, listing, ref).json()["images_withheld"] == []
    monkeypatch.setitem(function_registry._providers, "cdn.describe_many", _down)
    r = client_for(user).get(draft)
    assert (r.status_code, r.json()["images_withheld"]) == (200, None)


def test_a_claim_over_a_bus_is_not_settled(monkeypatch):
    import stapel_core.bus as bus

    monkeypatch.setattr(transaction, "get_connection",
                        lambda using=None: type("C", (), {"in_atomic_block": False}))
    assert media.claims_are_settled() is True
    monkeypatch.setattr(bus, "carries_in_process", lambda topic: False)
    assert media.claims_are_settled() is False


def test_a_private_document_is_named_and_gets_no_link(user):
    listing, ref = Listing.objects.create(owner=user), document(user)
    assert _add(user, listing, ref).status_code == 200
    r = client_for(user).get(f"{URL}{listing.pk}/draft/")
    named = r.json()["images_withheld"]
    # stapel-cdn before 0.37 gives every caller the link of a private file
    assert named == ([ref] if CDN >= (0, 37) else [])
    assert "http" not in r.content.decode() and "/media/" not in r.content.decode()


# ── what reading costs ────────────────────────────────────────────────────


def test_the_list_and_the_card_ask_the_cdn_nothing(user, other_user, ownership, described, stub_categories):
    calls = ownership(_down)

    def rows(n):
        for k in range(n):
            Listing.objects.create(owner=user, category_id="7", title="t", status=ListingStatus.PUBLISHED,
                                   images=[picture(user, f"{n}-{k}")], images_draft=[document(user, f"{n}-{k}")])

    api, counted = client_for(user), []
    for n in (2, 10):
        rows(n)
        first = Listing.objects.first().pk
        costs = []
        for url in (URL, f"{URL}my/listings/", f"{URL}{first}/"):
            api.get(url)  # the first open of a listing counts the view
            with CaptureQueriesContext(connection) as queries:
                r = api.get(url)
            assert r.status_code == 200
            costs.append(len(queries))
        counted.append(costs)
    assert counted[0] == counted[1], counted
    assert calls == [] and described == []


def test_public_pictures_are_not_described(user, described):
    listing = Listing.objects.create(owner=user, images_draft=[picture(user)])
    r = client_for(user).get(f"{URL}{listing.pk}/draft/")
    assert r.json()["images_withheld"] == [] and described == []


# ── the claims ────────────────────────────────────────────────────────────


@pytest.mark.django_db(transaction=True)
def test_the_claims_are_as_before(user, stub_categories, monkeypatch):
    """One claim per listing, without an uploader; a refused write claims nothing."""
    from stapel_cdn.models import Image

    own = picture(user)
    listing = Listing.objects.create(owner=user)
    holder = f"listings/listing/{listing.pk}"
    row = Image.objects.get(file_hash=own.split("/")[1])
    monkeypatch.setitem(function_registry._providers, "cdn.ownership", _down)
    assert _add(user, listing, own).status_code == 503
    row.refresh_from_db()
    assert row.refs == []
    monkeypatch.undo()
    for _ in range(2):
        assert _add(user, listing, own).status_code == 200
        row.refresh_from_db()
        assert row.refs == [holder]
    assert _add(user, listing).status_code == 200
    row.refresh_from_db()
    assert row.refs == []


def test_restoring_an_archived_listing_asks_nothing(draft_listing, ownership):
    calls = ownership(_down)
    publish_service.publish_listing(draft_listing)
    draft_listing.transition_to(ListingStatus.ARCHIVED)
    publish_service.restore_listing(draft_listing)
    assert calls == []
