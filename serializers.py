"""Serializers for stapel-listings.

Feature values are polymorphic; their DTO/DAO serializers and OpenAPI schemas
come from stapel-attributes (``get_feature_dto_serializer_class`` /
``get_feature_dao_proxy_serializer``) — this module never re-describes attribute
types. The draft-write serializer replaces the legacy catalog's ~150-line hand-rolled
per-field validation in the ``save-draft`` view with declarative DRF fields.
"""
import decimal
import json
from contextlib import contextmanager
from copy import deepcopy

from django.core.exceptions import ValidationError as DjangoValidationError
from drf_spectacular.extensions import OpenApiSerializerFieldExtension
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers
from rest_framework.fields import DecimalField

from stapel_attributes import (
    get_feature_dao_proxy_serializer,
    get_feature_dto_proxy_serializer,
    get_feature_dto_serializer_class,
)
from stapel_attributes import visibility
from stapel_core.django.api.errors import StapelServiceError, StapelValidationError
from stapel_core.django.api.permissions import IsServiceRequest
from stapel_core.django.api.serializers import StapelDataclassSerializer

from .conf import listings_settings
from .dto import (
    DeleteResponse,
    FavoriteToggleResponse,
    ListingActionResponse,
    MyCountersResponse,
    PublishResponse,
)
from .errors import (
    ERR_400_DRAFT_META_TOO_LARGE,
    ERR_400_FEATURES_DRAFT_SHAPE,
    ERR_400_FEATURES_DRAFT_UNKNOWN_SLUG,
    ERR_400_FEATURES_DRAFT_VALUE_SHAPE,
    ERR_404_LISTING_NOT_FOUND,
)
from .models import (
    Favorite,
    Listing,
    ListingStatus,
    validate_category_id as category_id_validator,
    validate_countable_stock,
)
from .services import media
from .services.features import PRESENTATIONS, decorate_card_elements
from .services.stock import STOCK_SOURCES


# --- Polymorphic feature fields ------------------------------------------


class ListingFeaturesInputField(serializers.DictField):
    """``{slug: FeatureDto}`` — draft attribute values keyed by feature slug.

    This is the CANONICAL write shape. A listing read, though, hands back
    features as a *list* of decorated DAOs (``features`` /
    ``ListingCardFeaturesOutputField`` — ``{slug, name, label, presentation,
    …}``), and a client that fetches a listing and posts that same list back
    under ``features_draft`` is a round trip anyone would expect to work.
    :func:`normalize_features_draft` is what makes it work: both write entry
    points (create/update, save-draft — see ``views.py``) run the raw request
    payload through it before this field ever sees it, so by the time
    ``to_internal_value`` runs, ``features_draft`` is always already the dict
    form below.
    """

    def __init__(self, **kwargs):
        super().__init__(child=get_feature_dto_serializer_class()(), **kwargs)


#: One-line JSON examples quoted verbatim in ``features_draft_*`` error
#: messages (``params["example"]``) — computed once, not per-error, since the
#: whole point is a client sees the exact shape that would have worked.
FEATURES_DRAFT_DICT_EXAMPLE = json.dumps(
    {"mileage": {"type": "int", "value": 42000}}, separators=(",", ":")
)
FEATURES_DRAFT_LIST_EXAMPLE = json.dumps(
    [{"slug": "mileage", "type": "int", "value": 42000}], separators=(",", ":")
)

#: Keys of a FeatureDto — everything else on a read-shape DAO element
#: (``name``, ``order``, ``title``, ``badge``, ``translate``, ``labels``,
#: ``label``, ``unit``, ``presentation``, ``visibility``, per-type display
#: metadata such as ``prefix``/``uiStyle``/``vocabulary``, …) is decoration
#: this module itself put there on the way OUT and is silently dropped on
#: the way back IN, exactly as a client that never inspected the extra keys
#: would expect.
_DTO_KEYS = ("type", "value")


def normalize_features_draft(raw):
    """Coerce a raw ``features_draft`` write payload to the canonical shape.

    Accepts, on top of the canonical ``{slug: {"type": ..., "value": ...}}``
    dict:

    - the READ shape — a list of DAO-like objects, each carrying its own
      ``slug`` (what ``features`` returns) — ``slug``/``type``/``value`` are
      pulled back out and every decoration key is dropped;
    - ``None`` (the field is nullable — a client clearing the whole map).

    Returns ``(normalized, None, None)`` on success, or
    ``(None, error_key, params)`` naming exactly one of the three
    ``features_draft_*`` shape errors — ``params["example"]`` is always the
    one-line shape that WOULD have worked, so a caller can hand it straight
    to :func:`stapel_core.django.api.errors.StapelErrorResponse` without a
    second lookup.

    Deliberately returns a tuple rather than raising: raising from inside
    ``ListingFeaturesInputField.to_internal_value`` would ONLY get here via
    DRF's serializer field-validation loop, which re-wraps any
    ``ValidationError`` into a generic ``{field: [message]}`` shape and
    drops arbitrary ``params`` on the way — see the release notes for
    0.22.3. Both write entry points therefore call this directly on the raw
    request payload, before the serializer ever sees it.
    """
    if raw is None:
        return None, None, None

    if isinstance(raw, dict):
        for slug, entry in raw.items():
            if not isinstance(entry, dict):
                return None, ERR_400_FEATURES_DRAFT_VALUE_SHAPE, {
                    "slug": str(slug),
                    "got_type": type(entry).__name__,
                    "example": FEATURES_DRAFT_DICT_EXAMPLE,
                }
        return raw, None, None

    if isinstance(raw, list):
        normalized: dict = {}
        for index, entry in enumerate(raw):
            if not isinstance(entry, dict):
                return None, ERR_400_FEATURES_DRAFT_VALUE_SHAPE, {
                    "slug": f"[{index}]",
                    "got_type": type(entry).__name__,
                    "example": FEATURES_DRAFT_LIST_EXAMPLE,
                }
            slug = entry.get("slug")
            if not isinstance(slug, str) or not slug:
                return None, ERR_400_FEATURES_DRAFT_UNKNOWN_SLUG, {
                    "index": index,
                    "example": FEATURES_DRAFT_LIST_EXAMPLE,
                }
            normalized[slug] = {
                key: entry[key] for key in _DTO_KEYS if key in entry
            }
        return normalized, None, None

    return None, ERR_400_FEATURES_DRAFT_SHAPE, {
        "got_type": type(raw).__name__,
        "example": FEATURES_DRAFT_DICT_EXAMPLE,
    }


class ListingFeaturesInputFieldExtension(OpenApiSerializerFieldExtension):
    target_class = ListingFeaturesInputField

    def map_serializer_field(self, auto_schema, direction):
        dto_proxy = get_feature_dto_proxy_serializer()
        auto_schema.resolve_serializer(dto_proxy, direction)
        return {
            "type": "object",
            "additionalProperties": {"$ref": "#/components/schemas/FeatureDto"},
            "description": (
                "The WRITE shape of features_draft: an object keyed by "
                "feature slug, each value a FeatureDto — e.g. "
                f"{FEATURES_DRAFT_DICT_EXAMPLE}. A listing READ hands back "
                "features as a *list* of decorated DAOs instead "
                "(`features` / `features_title` / `features_badges` — "
                "`{slug, name, label, presentation, …}`); posting that same "
                "list back here is also accepted, e.g. "
                f"{FEATURES_DRAFT_LIST_EXAMPLE} — only `slug`, `type` and "
                "`value` are read back out, every other (decoration) key is "
                "ignored. A malformed payload of either shape gets a "
                "features_draft_shape / features_draft_value_shape / "
                "features_draft_unknown_slug 400 naming the shape that "
                "would have worked."
            ),
        }


class ListingFeaturesOutputField(serializers.JSONField):
    """``List[FeatureDao]`` — the stored, ordered feature projection.

    Emits the column verbatim. Redaction is NOT here: a DRF field is handed a
    value, not the row it came off, so it cannot tell whether the person asking
    owns the listing. :class:`FeatureVisibilityMixin` does it one level up,
    where the instance and the request are both in hand.
    """


class ListingFeaturesOutputFieldExtension(OpenApiSerializerFieldExtension):
    target_class = ListingFeaturesOutputField

    #: What a reader gets instead of a value they are not entitled to. Declared
    #: here rather than on ``FeatureDao`` because it is never *stored*: it only
    #: exists on the wire, produced by :class:`FeatureVisibilityMixin`. A client
    #: branches on ``redacted``, renders the field's presence from ``present``,
    #: and may claim a check was run only if ``verification`` is there.
    REDACTED_SCHEMA = {
        "type": "object",
        "title": "RedactedFeatureDao",
        "description": (
            "A feature the catalogue marked non-public (visibility 'owner' or "
            "'staff') read by someone without that entitlement — an identifier "
            "such as a VIN or an IMEI. Carries no value. `present` says whether "
            "the seller filled it in, which is all this system observes; "
            "`verification` is absent unless an outside check was actually run, "
            "so a UI may say the value was supplied and must not say it was "
            "verified."
        ),
        "required": ["redacted", "present"],
        "properties": {
            "slug": {"type": "string"},
            "type": {"type": "string"},
            "name": {"type": "string", "nullable": True},
            "order": {"type": "integer", "nullable": True},
            "translate": {"type": "string", "nullable": True},
            "visibility": {"enum": ["owner", "staff"]},
            "verification": {"type": "object", "additionalProperties": True},
            "redacted": {"const": True},
            "present": {"type": "boolean"},
        },
    }

    def map_serializer_field(self, auto_schema, direction):
        dao_proxy = get_feature_dao_proxy_serializer()
        auto_schema.resolve_serializer(dao_proxy, direction)
        return {
            "type": "array",
            "items": {
                "oneOf": [
                    {"$ref": "#/components/schemas/FeatureDao"},
                    self.REDACTED_SCHEMA,
                ]
            },
        }


class ListingCardFeaturesOutputField(ListingFeaturesOutputField):
    """``features_title`` / ``features_badges`` — the DAO plus the card contract.

    A card draws these two columns as one short summary line, and a bare DAO
    left it guessing: a live apartment card read «Кирпичный · 3 · 9». The
    stored column is untouched; the contract
    (:func:`services.features.decorate_card_elements` — the rule lives there,
    once) is derived per element on the way out, which is why it applies to
    every listing already in the database without a re-projection pass.

    ``features`` deliberately does NOT go through here: the detail table
    already prints a name next to every value, and the column is also the
    owner's and moderation's view of the raw stored DAO.
    """

    def to_representation(self, value):
        rows = super().to_representation(value)
        if rows is None:
            return None
        return decorate_card_elements(rows)


class ListingCardFeaturesOutputFieldExtension(OpenApiSerializerFieldExtension):
    target_class = ListingCardFeaturesOutputField

    #: The keys the card contract ADDS to a stored `FeatureDao`. Nothing is
    #: renamed and nothing is dropped, so a client written against the
    #: pre-0.21.3 shape keeps reading `value` / `labels` as before.
    CARD_ELEMENT_SCHEMA = {
        "type": "object",
        "title": "CardFeatureElement",
        "description": (
            "What a card needs to render one element of the summary line "
            "unambiguously, with no category schema in hand. `presentation` "
            "is decided server-side so every client draws the same line: "
            "`value` — the caption alone («Кирпичный»); `value_unit` — "
            "caption then unit («42 м²»); `name_value` — feature name then "
            "caption, name gets a trailing colon («Этаж: 3»); `name` — the "
            "feature name alone, a true "
            "boolean. A false boolean is absent from the list entirely. "
            "`label`, `unit` and `name` are translation keys or literals "
            "exactly as the catalogue wrote them — this module never "
            "translates."
        ),
        "required": ["label", "name", "presentation"],
        "properties": {
            "label": {"type": "string"},
            "unit": {"type": "string"},
            "name": {"type": "string"},
            "presentation": {"enum": list(PRESENTATIONS)},
        },
    }

    def map_serializer_field(self, auto_schema, direction):
        dao_proxy = get_feature_dao_proxy_serializer()
        auto_schema.resolve_serializer(dao_proxy, direction)
        return {
            "type": "array",
            "items": {
                "oneOf": [
                    {
                        "allOf": [
                            {"$ref": "#/components/schemas/FeatureDao"},
                            self.CARD_ELEMENT_SCHEMA,
                        ]
                    },
                    ListingFeaturesOutputFieldExtension.REDACTED_SCHEMA,
                ]
            },
        }


# --- Who may read a stored feature value ----------------------------------


class AudienceRedactionMixin:
    """Redacts what the person actually asking may not read.

    Two column families come through here, and they share one audience
    resolver on purpose — a second "who is this?" predicate is a second place
    to get it wrong.

    **Feature values.** Some attributes identify a specific physical unit
    instead of describing it: a VIN, an IMEI, a serial number. See
    :meth:`_redact_features`.

    **Coordinates.** ``lat``/``lon``/``geohash`` are, for a private person
    selling from home, their front door — printed next to their phone number
    on the same page. See :meth:`_coarsen_geo`.

    It fails closed. No request in the serializer context — a ``many=True``
    instantiation, a comm caller, a management command rendering a payload —
    resolves to ``anonymous`` and redacts, because the only safe answer to
    "who is this?" when nobody said is "a stranger".
    """

    # --- coordinates -------------------------------------------------------

    #: Columns that carry the seller's literal point. A serializer listing any
    #: of them must inherit this mixin;
    #: ``tests/test_public_read.py::TestEveryCoordinateColumnIsGated`` fails if
    #: a new one is added without it.
    PRECISE_GEO_FIELDS = ("lat", "lon", "geohash")

    #: Kilometres per degree of latitude — the same constant stapel-search's
    #: ``coarse_coordinates`` uses, so both public cards report the same width
    #: for the same rounding.
    KM_PER_DEGREE = 111.32

    def public_coord_precision(self) -> int:
        from .conf import listings_settings

        return int(listings_settings.PUBLIC_COORD_PRECISION)

    def public_geo_precision_km(self, audience: str) -> float:
        """How wide the area in this payload is. ``0`` means an exact point.

        Present for every audience and always answered, so a client never has
        to infer precision from how many digits happen to be printed — the
        same sentence stapel-search's card makes with ``geo_precision_km``.
        """
        if audience != visibility.ANONYMOUS:
            return 0.0
        return round(self.KM_PER_DEGREE * (10.0 ** -self.public_coord_precision()), 3)

    def _coarsen_geo(self, data, audience: str) -> None:
        """Replace the pin with the neighbourhood, in place, for a stranger.

        ``lat``/``lon`` are rounded to ``PUBLIC_COORD_PRECISION`` (~1.1km at
        the default 2) and stay strings, so the wire type does not move.

        ``geohash`` is BLANKED, not truncated. A truncated prefix is a second,
        differently-aligned area around the same true point, and the
        intersection of two areas is smaller than either of them: a prefix
        beside a rounded pair, for a listing whose point sits near a cell
        boundary, still pins it to a sliver tens of metres wide. One area, one
        encoding, nothing to intersect. ``""`` is a value the column already
        holds (``blank=True, default=""``) and every client already handles,
        so the public key set does not move either.
        """
        if audience != visibility.ANONYMOUS:
            return
        places = self.public_coord_precision()
        step = decimal.Decimal(1).scaleb(-places)
        for field in ("lat", "lon"):
            raw = data.get(field)
            if raw in (None, ""):
                continue
            rounded = decimal.Decimal(str(raw)).quantize(step)
            data[field] = type(raw)(rounded) if isinstance(raw, str) else rounded
        if "geohash" in data:
            data["geohash"] = ""

    @extend_schema_field({
        "type": "number",
        "format": "double",
        "description": (
            "How wide the area `lat`/`lon` describe, in kilometres. On a "
            "PUBLIC read this is ~1.113 (the pair is rounded to two decimals "
            "and `geohash` comes back empty): draw a CIRCLE, never a marker — "
            "the listing is somewhere in it, and for a private seller the "
            "true point is a home address. `0` means the exact point, which "
            "only the listing's own owner, staff and the service transport "
            "get. Proximity itself is unaffected: `distance_km` on a search "
            "hit is computed server-side from the true coordinates."
        ),
    })
    def get_geo_precision_km(self, instance) -> float:
        return self.public_geo_precision_km(self.resolve_audience(instance))

    # --- feature values ----------------------------------------------------
    #
    # The catalogue marks a unit-identifying attribute ``visibility: "owner"``
    # (or ``"staff"``) and stapel-attributes stamps that onto every stored
    # DAO, so this mixin needs no category schema — the value says for itself
    # who may read it.
    #
    # It is applied to every serializer in this module that emits a feature
    # column, and ``tests/test_feature_visibility.py`` fails if a new one is
    # added without it. That gate is the point: the leak it fixed existed
    # because ``features`` was a plain ``JSONField``, so each serializer that
    # listed the field inherited the disclosure for free and nothing anywhere
    # said "wait". The coordinate gate below it exists for exactly the same
    # reason, one column family later.

    #: Columns carrying ``List[FeatureDao]``. ``features_search`` is absent on
    #: purpose: it is a ``{slug: [value]}`` map with no DAO to read a stamp
    #: off, and it is built already-clean (``services.features``), which is the
    #: only correct place for a column that is also read raw by the indexer and
    #: by two bus payloads.
    FEATURE_DAO_FIELDS = ("features", "features_title", "features_badges")

    def resolve_audience(self, instance) -> str:
        """``anonymous`` / ``owner`` / ``staff`` for this request and row.

        Mirrors ``views._may_see_full_status``: a fleet service (X-API-KEY) and
        a staff user read as staff, the row's owner reads as owner. Note that
        moderation does NOT come through this viewset at all — a moderator
        reads a listing through stapel-moderation and the
        ``listings.moderation_content`` function — so the staff branch here is
        for the service transport and the admin, not for the console.
        """
        request = self.context.get("request")
        if request is None:
            return visibility.ANONYMOUS
        if IsServiceRequest().has_permission(request, None):
            return visibility.AUDIENCE_STAFF
        user = getattr(request, "user", None)
        if user is None or not getattr(user, "is_authenticated", False):
            return visibility.ANONYMOUS
        if getattr(user, "is_staff", False):
            return visibility.AUDIENCE_STAFF
        owner_id = getattr(instance, "owner_id", None)
        if owner_id is not None and str(getattr(user, "pk", "")) == str(owner_id):
            return visibility.AUDIENCE_OWNER
        return visibility.ANONYMOUS

    #: Kept under its old name for anyone who overrode it before 0.21.0.
    resolve_feature_audience = resolve_audience

    def _redact_features(self, data, audience: str) -> None:
        for field in self.FEATURE_DAO_FIELDS:
            rows = data.get(field)
            if rows:
                # `features` keeps the hidden row as a value-free stub so the
                # public attribute table has the same shape as the seller's and
                # a buyer can see that a VIN exists and was filled in. The
                # title and badge projections are built without hidden values
                # at all, so this is a no-op on them unless the row predates
                # the axis and has not been re-projected yet.
                data[field] = visibility.redact_daos(rows, audience)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        audience = self.resolve_audience(instance)
        self._redact_features(data, audience)
        self._coarsen_geo(data, audience)
        return data


#: The mixin was named for the only column family it gated before 0.21.0.
FeatureVisibilityMixin = AudienceRedactionMixin


# --- Coordinates ----------------------------------------------------------


class CoordinateField(DecimalField):
    """A latitude or a longitude, rounded to the column's precision.

    ``DecimalField`` refuses a number carrying more decimal places than its
    column holds. For money that is right: silently dropping a digit changes
    what somebody is charged, so the caller has to say what it meant. For a
    coordinate it is not a defect at all — every geocoder answers in whatever
    precision its source happened to carry, Photon in seven places, a phone's
    GPS in fourteen, and the seventh place of a latitude is **eleven
    centimetres**. Nothing downstream of this field can tell the difference:
    the geohash is computed from the stored value, and search boxes it.

    So a coordinate is quantized on the way in, not rejected. The bounds still
    apply — ``max_digits`` keeps 1000.5 out — because a longitude of 1000 is a
    wrong answer, while a longitude of 37.6174782 is a right one written more
    precisely than the column.

    Rounding happens BEFORE ``validate_precision``, which is the only reason
    this is a subclass and not a ``validate_<field>`` method: DRF raises inside
    ``to_internal_value``, before any per-field validator gets to see the value.
    """

    def validate_precision(self, value):
        return super().validate_precision(self._quantize_to_column(value))

    def _quantize_to_column(self, value):
        if self.decimal_places is None:
            return value
        return value.quantize(
            decimal.Decimal(1).scaleb(-self.decimal_places),
            rounding=self.rounding,
        )


def coordinate_field_for(field_name):
    """A ``CoordinateField`` matching the model column, so it cannot drift.

    The precision is read off the field rather than repeated here: a migration
    that widens the column widens what the API accepts, in one place.
    """
    model_field = Listing._meta.get_field(field_name)
    return CoordinateField(
        max_digits=model_field.max_digits,
        decimal_places=model_field.decimal_places,
        required=False,
        allow_null=True,
    )


# --- Write (draft) --------------------------------------------------------


class ListingDraftListSerializer(serializers.ListSerializer):
    """``ListingDraftSerializer(many=True)``: the files of all rows are checked
    together, before the first row is stored."""

    def create(self, validated_data):
        with self.child._one_write():
            self.child._check_images(None, *validated_data)
            return super().create(validated_data)


class ListingDraftSerializer(serializers.ModelSerializer):
    """Create/update the draft twin fields.

    All user-editable content is a ``*_draft`` field promoted on publish.
    DRF's declarative field validation (max_length, decimal bounds, types)
    replaces the source view's hand-rolled per-field checks.
    """

    # Declared, not inherited from the model field, so the contract states it:
    # a draft may exist with NO category and the owner's read answers
    # ``"category_id": null`` — an explicit "not chosen yet", never an omitted
    # key a client has to guess about. The composer opens the row on the first
    # photo (the analysis job is addressed by the draft id), and the category
    # arrives on a later save-draft. ``allow_blank`` accepts a cleared field
    # from a client that sends "" for empty; it is normalised to NULL below so
    # the column has one spelling of "no category".
    category_id = serializers.CharField(
        max_length=64,
        required=False,
        allow_null=True,
        allow_blank=True,
        validators=[category_id_validator],
    )
    features_draft = ListingFeaturesInputField(required=False, allow_null=True)
    images_draft = serializers.ListField(
        child=serializers.CharField(), required=False, allow_empty=True
    )
    images_withheld = serializers.SerializerMethodField()
    # A geocoder's precision is not a client error. See CoordinateField.
    lat_draft = coordinate_field_for("lat_draft")
    lon_draft = coordinate_field_for("lon_draft")

    class Meta:
        model = Listing
        list_serializer_class = ListingDraftListSerializer
        fields = [
            "id",
            "category_id",
            "currency",
            "language",
            "title_draft",
            "description_draft",
            "price_draft",
            "images_draft",
            "images_withheld",
            "location_id_draft",
            "location_label_draft",
            "geohash_draft",
            "lat_draft",
            "lon_draft",
            "features_draft",
            "draft_meta",
            "auto_republish",
            "countable",
            "stock_quantity",
            "status",
            "moderation_status",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "status",
            "moderation_status",
            "created_at",
            "updated_at",
            # Server-computed from lat_draft/lon_draft (Listing.save() /
            # compute_geohash_draft) via the geo.geohash_encode comm
            # Function — a client sends coordinates, not a geohash.
            "geohash_draft",
        ]

    def validate_category_id(self, value):
        # One spelling of "no category" in the column: a client that clears the
        # field with "" and one that sends null both store NULL, so no reader
        # has to treat the empty string as a third state.
        return value or None

    def validate_price_draft(self, value):
        if value is not None and value < 0:
            raise serializers.ValidationError("Price must be >= 0.")  # noqa: R002
        return value

    def validate_images_draft(self, value):
        if not value:
            return value
        seen, unique = set(), []
        for item in value:
            if item not in seen:
                seen.add(item)
                unique.append(item)
        return unique

    def validate_draft_meta(self, value):
        # Opaque to this module — the one shape check is "an object", not
        # a list/string/number a composer could not have meant.
        if value is not None and not isinstance(value, dict):
            raise serializers.ValidationError(  # noqa: R002
                "draft_meta must be a JSON object."
            )
        return value

    #: What :meth:`_decide` completes from the stored row.
    _DECIDED = ("countable", "stock_quantity", "draft_meta")
    _sent = _decided = None
    #: The row this serializer was given and a copy of its values.
    _known = (None, {})

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._remember(self.instance)

    @staticmethod
    def _values(row) -> dict:
        """The loaded column values of ``row``; a deferred one is not fetched."""
        names = (field.attname for field in row._meta.concrete_fields)
        return {name: row.__dict__[name] for name in names if name in row.__dict__}

    def _remember(self, row) -> None:
        self._known = (row, deepcopy(self._values(row))) if isinstance(row, Listing) else (None, {})

    def _read_again(self, row) -> None:
        """Take what was stored since, except where the host set a value on ``row``."""
        known_row, known = self._known
        mine = {name: value for name, value in self._values(row).items()
                if row is known_row and name in known and value != known[name]}
        row.refresh_from_db()
        self._remember(row)
        for name, value in mine.items():
            setattr(row, name, value)

    def validate(self, attrs):
        self._sent = {name: attrs[name] for name in self._DECIDED if name in attrs}
        self._decide(self.instance, attrs)
        self._decided = {name: attrs[name] for name in self._DECIDED if name in attrs}
        return attrs

    def _decide_again(self) -> None:
        """Validation went by a row that has been read again since."""
        attrs = self.validated_data
        # Values a subclass set after ``validate`` are its own and stay.
        if self._decided == {name: attrs[name] for name in self._DECIDED if name in attrs}:
            for name in self._decided:
                del attrs[name]
            attrs.update(self._sent)
        self._decide(self.instance, attrs)

    def _decide(self, row, attrs) -> None:
        """Complete ``attrs`` from ``row`` (``None``: a new listing), or refuse them."""
        # Cross-field: countable/stock_quantity may arrive independently (or
        # not at all, e.g. on a partial save-draft PATCH), so fall back to the
        # current instance's value for whichever side of the pair is absent
        # from this request. DRF's ModelSerializer does *not* auto-populate a
        # missing field with the Django model field's ``default`` on create
        # (that only happens later, inside ``Model.__init__``) — so on create
        # the fallback must be the model field default explicitly, not
        # ``None``, or a bare ``{"category_id": "7"}`` POST would be rejected.
        # The absent quantity is the one exception: it depends on the resolved
        # ``countable``, which no column default can express (see below).
        if row is not None:
            countable_default = row.countable
            stock_quantity_default = row.stock_quantity
        else:
            countable_default = Listing._meta.get_field("countable").get_default()
            stock_quantity_default = Listing._meta.get_field(
                "stock_quantity"
            ).get_default()

        countable = attrs.get("countable", countable_default)
        if "stock_quantity" in attrs:
            stock_quantity = attrs["stock_quantity"]
        elif countable:
            stock_quantity = stock_quantity_default
        else:
            # "How many" is the question `countable: false` says does not
            # apply, so an absent quantity is NULL — the only value the
            # invariant allows — not the fallback above, which is the column
            # default 0 on create and the quantity the listing carried while
            # it was still countable on update. Written into `attrs` so the
            # model sees it too: without this the create falls back to the
            # same column default and trips the DB constraint instead.
            stock_quantity = None
            attrs["stock_quantity"] = None
        try:
            validate_countable_stock(countable, stock_quantity)
        except DjangoValidationError as exc:
            detail = exc.message_dict if hasattr(exc, "message_dict") else {
                "stock_quantity": exc.messages
            }
            raise serializers.ValidationError(detail) from exc  # noqa: R002

        # draft_meta: SHALLOW merge, not replace. The composer's tenant is
        # per-field provenance (`{"title": "seller", "price": "ai"}`) built up
        # over several save-draft calls as the seller edits one field at a
        # time; a whole-object replace would drop every key a previous call
        # set that this one does not mention. Only top-level keys merge — a
        # nested value under a repeated key is replaced whole, same as any
        # dict.update(). Sending `null` clears it outright (there is nothing
        # to merge a "no object at all" into).
        if "draft_meta" in attrs:
            incoming = attrs["draft_meta"]
            if incoming is None:
                merged = None
            else:
                existing = (row.draft_meta if row else None) or {}
                merged = {**existing, **incoming}
                size = len(json.dumps(merged, ensure_ascii=False).encode("utf-8"))
                max_bytes = listings_settings.DRAFT_META_MAX_BYTES
                if size > max_bytes:
                    raise StapelValidationError(
                        ERR_400_DRAFT_META_TOO_LARGE,
                        params={"max_bytes": max_bytes},
                    )
            attrs["draft_meta"] = merged

    @extend_schema_field({"type": "array", "items": {"type": "string"}, "nullable": True})
    def get_images_withheld(self, obj) -> list | None:
        """Videos, documents and recordings of `images_draft` that readers of the
        listing get no link to. `null`: not known yet, read the draft again."""
        return media.withheld_refs(obj.images_draft or [], just_added=self._added_private)

    #: Whether this serializer added a file the CDN may keep private.
    _added_private = False
    #: What the CDN answered during the write in progress.
    _answers = None

    @contextmanager
    def _one_write(self):
        """Within it no ref is asked about twice."""
        self._answers, self._added_private = {}, False
        try:
            yield
        finally:
            self._answers = None

    def save(self, **kwargs):
        """Store the draft; first the files it adds are checked (``services.media``).

        The account is the one of ``context["request"]``. Server-side code that
        answers for the refs itself passes ``context={"images_vouched": True}``;
        no request can set it. ``create`` and ``update`` check too, for a caller
        that does not come through here; ``save`` does it for a subclass that
        replaces them.
        """
        with self._one_write():
            if self._check_images(self.instance, {**self.validated_data, **kwargs}):
                self._decide_again()
            saved = super().save(**kwargs)
            self._remember(saved)
            return saved

    def create(self, validated_data):
        self._check_images(None, validated_data)
        return super().create(validated_data)

    def update(self, instance, validated_data):
        if self._check_images(instance, validated_data):
            validated_data = dict(validated_data)
            self._decide(instance, validated_data)
        return super().update(instance, validated_data)

    def _check_images(self, row, *writes) -> bool:
        """Refuse files of ``writes`` that may not be added to ``row`` (``None``: new
        listings). Whether ``row`` was read again, which happens after a question."""
        refs = list(dict.fromkeys(
            ref for values in writes
            for name in ("images", "images_draft") for ref in (values.get(name) or [])
        ))

        def new():
            held = media.held_refs(row)
            return [ref for ref in refs if ref not in held]

        added = new()
        self._added_private = self._added_private or bool(media.may_be_private(added))
        if not added or self.context.get("images_vouched") is True or not media.cdn_configured():
            return False
        actor = getattr(getattr(self.context.get("request"), "user", None), "pk", None)
        if actor is None:
            raise TypeError(
                "ListingDraftSerializer adds files to a listing: pass the request in its "
                "context, or context={'images_vouched': True} when the caller answers for them."
            )
        answers = {} if self._answers is None else self._answers
        read_again = False
        while missing := [ref for ref in new() if ref not in answers]:
            # The second question, when the listing changed during the first, covers
            # every other ref of the request: there is no third.
            rest = [r for r in refs if r not in answers and r not in missing] if read_again else []
            answers.update(media.answers_for([*missing, *rest], str(actor)))
            media.refuse_unproven(missing, answers)
            if row is not None:
                try:
                    self._read_again(row)
                except Listing.DoesNotExist:
                    raise StapelServiceError(404, ERR_404_LISTING_NOT_FOUND) from None
                read_again = True
        media.refuse_unproven(new(), answers)
        return read_again


# --- Read -----------------------------------------------------------------


class ListingCardSerializer(AudienceRedactionMixin, serializers.ModelSerializer):
    """Compact card projection for lists."""

    # How wide the area `lat`/`lon` describe. `0` for the owner and staff, who
    # get the exact point; ~1.1km for everybody else. See
    # AudienceRedactionMixin._coarsen_geo — the card is read by strangers, and
    # a marker drawn on a coarsened pair is a lie about a real address.
    geo_precision_km = serializers.SerializerMethodField()

    # Published twin of `images_draft` — same shape (opaque CDN refs,
    # `<type>/<hash>`, models.py "Opaque list of CDN image references"), but
    # ModelSerializer has no source override for it, so without this explicit
    # declaration it falls back to a bare untyped JSONField in the OpenAPI
    # schema (contract-pipeline.md A1 — typed where typeable, no free-form
    # blob for something that is, in fact, `list[str]`).
    images = serializers.ListField(
        child=serializers.CharField(), read_only=True, allow_null=True
    )
    features_title = ListingCardFeaturesOutputField(read_only=True)
    features_badges = ListingCardFeaturesOutputField(read_only=True)
    is_favorited = serializers.BooleanField(read_only=True, allow_null=True)
    # Three-state on purpose (models.py ``with_viewed``): true / false /
    # null-for-anonymous. A storefront greys out a card on `true`; `null`
    # means the answer is not knowable for this reader, which is a different
    # sentence from "not seen".
    viewed = serializers.BooleanField(read_only=True, allow_null=True)

    class Meta:
        model = Listing
        fields = [
            "id",
            "title",
            "price",
            "price_base",
            "currency",
            "images",
            "features_title",
            "features_badges",
            "location_label",
            "geohash",
            "lat",
            "lon",
            "geo_precision_km",
            "countable",
            "stock_quantity",
            "status",
            "is_favorited",
            "viewed",
            "view_count",
        ]


class MyListingCardSerializer(ListingCardSerializer):
    """The owner's own card — the public card plus what only an owner sees.

    Same family as :class:`ListingCardSerializer` (one shape for every grid a
    product renders), extended along two axes and no further:

    - **the moderation axis** (``moderation_status``): visibility is decided
      by ``status`` alone, but since 0.5.0 a *published* listing can be under
      re-review, and its owner is the one person who has to be told. A
      dashboard cannot derive that sentence from ``status``.
    - **the draft twins** (``title_draft`` / ``price_draft`` /
      ``images_draft``): the published fields are empty on a listing that has
      never been published, so a drafts tab built on the public card would
      render a column of blank rows. This is the list half of the pair's
      upstream ask #2 — the detail read is unchanged and still serializes the
      published fields only.

    Owner-scoped by construction: this serializer is used by exactly one
    route, ``my/listings``, whose queryset is ``owned_by(request.user)``.
    """

    images_draft = serializers.ListField(
        child=serializers.CharField(), read_only=True, allow_null=True
    )
    available_transitions = serializers.SerializerMethodField()

    @extend_schema_field(
        {"type": "array", "items": {"type": "string", "enum": ListingStatus.values}}
    )
    def get_available_transitions(self, obj) -> list:
        """The moves this seller may make from here — the third axis.

        ``status`` says where the listing is and ``moderation_status`` says
        what is being waited on; neither answers *what can I do about it*, and
        a cabinet that has to work that out re-implements a state machine it
        cannot see. It got it wrong in the direction that matters: for a
        listing in ARCHIVED, REJECTED, PAUSED, EXPIRED, SOLD or BLOCKED, the
        API's answer for a long time was genuinely nothing but ``DELETE``, and
        the UI showed exactly that.

        Read from ``models.OWNER_TRANSITIONS``, which the transition route
        also validates against, so this is a report of the server's rule
        rather than a second opinion about it.
        """
        from .models import owner_transitions_for

        return owner_transitions_for(obj.status)

    class Meta(ListingCardSerializer.Meta):
        fields = ListingCardSerializer.Meta.fields + [
            "moderation_status",
            "available_transitions",
            "title_draft",
            "price_draft",
            "images_draft",
            "created_at",
            "updated_at",
        ]


class ListingStockSerializer(serializers.Serializer):
    """The stock indicator of a listing detail.

    Attributes:
        in_stock: Whether one more unit can be bought now.
        quantity: Units available, or null when uncounted or unlimited.
        source: Who answered: "inventory" (the inventory Function) or "listing" (the listing's own count).
    """

    in_stock = serializers.BooleanField()
    quantity = serializers.IntegerField(allow_null=True, min_value=0)
    source = serializers.ChoiceField(choices=list(STOCK_SOURCES))


class ListingDetailSerializer(AudienceRedactionMixin, serializers.ModelSerializer):
    """Full listing detail."""

    # Read-only stock indicator: the inventory's answer when the inventory
    # Function is reachable, else the listing's own countable/stock_quantity
    # (services/stock.py). The editable stock_quantity stays the owner's
    # column either way.
    stock = serializers.SerializerMethodField()

    @extend_schema_field(ListingStockSerializer)
    def get_stock(self, instance) -> dict:
        from .services.stock import stock_for

        in_stock, quantity, source = stock_for([instance])[instance.pk]
        return {"in_stock": in_stock, "quantity": quantity, "source": source}

    # See ListingCardSerializer.geo_precision_km — same field, same reason.
    geo_precision_km = serializers.SerializerMethodField()

    # See ListingCardSerializer.images — same fix, same reason.
    images = serializers.ListField(
        child=serializers.CharField(), read_only=True, allow_null=True
    )
    features = ListingFeaturesOutputField(read_only=True)
    features_title = ListingCardFeaturesOutputField(read_only=True)
    features_badges = ListingCardFeaturesOutputField(read_only=True)
    # NOT typed further on purpose (A1 delta note, docs/readme.md): this is a
    # flattened per-category search index (mileage_int, condition_select,
    # ... — one dynamic key per feature slug, keyed and shaped by whatever
    # category schema this listing happens to carry). There is no fixed
    # property set to declare, so `object` is the honest schema, not a gap to
    # "fix" — a oneOf over every live category's feature set would go stale
    # the moment a category adds a feature.
    features_search = serializers.JSONField(read_only=True)
    is_favorited = serializers.BooleanField(read_only=True, allow_null=True)
    # Three-state on purpose (models.py ``with_viewed``): true / false /
    # null-for-anonymous. A storefront greys out a card on `true`; `null`
    # means the answer is not knowable for this reader, which is a different
    # sentence from "not seen".
    viewed = serializers.BooleanField(read_only=True, allow_null=True)

    class Meta:
        model = Listing
        fields = [
            "id",
            "owner",
            "category_id",
            "title",
            "description",
            "language",
            "price",
            "price_base",
            "currency",
            "images",
            "location_id",
            "location_label",
            "geohash",
            "lat",
            "lon",
            "geo_precision_km",
            "features",
            "features_title",
            "features_badges",
            "features_search",
            "status",
            "moderation_status",
            "auto_republish",
            "countable",
            "stock_quantity",
            "stock",
            "published_at",
            "expires_at",
            "created_at",
            "updated_at",
            "is_favorited",
            "viewed",
            "view_count",
        ]


class ListingEngagementSerializer(serializers.Serializer):
    """The per-viewer overlay for ONE listing in a batch read.

    Exists because a storefront's grid does not come from this module: the
    SERP is served by the search index, whose stored card can carry neither a
    flag that differs per reader nor a counter that moves faster than a
    document re-indexed on a listing event. So the grid draws the card from
    search and asks HERE, once for the whole page, for the three things that
    are about the person looking.
    """

    view_count = serializers.IntegerField(
        help_text="Distinct viewers who have opened this listing. Public — it "
        "is the same number for every reader.",
    )
    viewed = serializers.BooleanField(
        allow_null=True,
        help_text="Whether the CALLER has opened this listing before. `null` "
        "for an anonymous caller: nothing is remembered for a stranger, and "
        "`false` would be a claim rather than an absence.",
    )
    is_favorited = serializers.BooleanField(
        allow_null=True,
        help_text="Whether the CALLER has favorited it. `null` for anonymous, "
        "same reason.",
    )


class ListingEngagementBatchSerializer(serializers.Serializer):
    """``{listing id: overlay}``. An id with no listing is simply absent."""

    items = serializers.DictField(child=ListingEngagementSerializer())


class ListingStatusPublicSerializer(serializers.Serializer):
    """What a STRANGER may learn from the status probe: that a row exists.

    The probe reads ``all_objects``, so it answers for soft-deleted and
    unpublished listings — that is the point: it is what lets a page say "this
    listing was removed" instead of the 404 a made-up id also produces.

    But the full status view carries ``owner_id`` and ``moderation_status``,
    and listing ids are sequential. Under ``AllowAny`` that made the endpoint
    an enumeration oracle: walk the ids and harvest, for every listing in the
    fleet including other people's drafts and rejected rows, who owns it and
    what a moderator decided about it. Verified live on a stand.

    Deleting the endpoint would have been the wrong fix — a real client uses
    it, and the capability it grants a stranger (learning that a listing
    existed and is gone) is the feature. So the CAPABILITY stays and the
    DISCLOSURE goes: one boolean, which is all the removed-versus-never-existed
    sentence needs.

    Both shapes carry ``scope``, so a client reads which one it got instead
    of probing for a field: the route answers two bodies and the contract
    says so (``ListingStatusResponse``, a discriminated union on ``scope``).
    """

    scope = serializers.ChoiceField(
        choices=[("public", "public")],
        help_text="Always `public`: the narrow body every caller who is "
        "neither the owner nor a service gets.",
    )
    is_deleted = serializers.BooleanField()

    def to_representation(self, instance):
        return {"scope": "public", "is_deleted": instance.is_deleted}


class ListingStatusSerializer(serializers.Serializer):
    """Lightweight status view (mirrors the listings.status comm Function).

    Answered to the listing's owner and to the service transport only; every
    other caller gets ``ListingStatusPublicSerializer``. ``scope`` is the
    discriminator that tells the two apart on the wire.
    """

    scope = serializers.ChoiceField(
        choices=[("owner", "owner")],
        help_text="Always `owner`: the full body, answered to the listing's "
        "owner and to the service transport.",
    )
    status = serializers.ChoiceField(choices=ListingStatus.choices)
    moderation_status = serializers.CharField()
    is_deleted = serializers.BooleanField()
    is_expired = serializers.BooleanField()
    is_active = serializers.BooleanField()
    owner_id = serializers.CharField()

    def to_representation(self, instance):
        return {
            "scope": "owner",
            "status": instance.status,
            "moderation_status": instance.moderation_status,
            "is_deleted": instance.is_deleted,
            "is_expired": instance.is_expired,
            "is_active": instance.is_active,
            "owner_id": str(instance.owner_id),
        }


class FavoriteSerializer(serializers.ModelSerializer):
    class Meta:
        model = Favorite
        fields = ["id", "listing", "created_at"]
        read_only_fields = fields


# --- Dataclass response serializers --------------------------------------


class PublishResponseSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = PublishResponse


class ListingActionResponseSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = ListingActionResponse


class ListingTransitionRequestSerializer(serializers.Serializer):
    """The body of ``POST listings/{id}/transition/``: where to move it.

    A ``ChoiceField`` over the whole lifecycle rather than over the moves this
    particular listing has, because the two refusals are different sentences
    and a client should be able to tell them apart: a status that does not
    exist is a 400 (the caller is confused about the vocabulary), a status
    that exists but is not this listing's to reach is a 409 with
    ``from_status`` (the caller is confused about the row). Narrowing the
    field to the per-row set would collapse both into 400 and lose the
    ``from_status`` that tells a storefront what to re-render.
    """

    to = serializers.ChoiceField(choices=ListingStatus.choices)


class DeleteResponseSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = DeleteResponse


class MyCountersResponseSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = MyCountersResponse


class FavoriteToggleResponseSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = FavoriteToggleResponse
