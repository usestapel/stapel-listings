"""Whose files a request puts into a listing, asked of stapel-cdn over comm.

A ref is stored when the acting account uploaded it, or when the CDN provides it
for everybody (``shared``). Refs the listing holds already, on its published or its
draft side, pass without a question. No answer is never a yes. A deployment without
a CDN (:func:`cdn_configured`) has nobody to ask: its writes are not checked.

The draft serializer and the admin form ask here. A host's own endpoint that takes
refs from a request (an import, a copy of a listing) calls :func:`check_refs`.
"""
from __future__ import annotations

import logging
from typing import Iterable, Optional

from stapel_core.django.api.errors import StapelServiceError

from ..errors import ERR_403_IMAGE_NOT_OWNED, ERR_503_IMAGE_UNAVAILABLE

logger = logging.getLogger(__name__)

OWNERSHIP_FUNCTION = "cdn.ownership"
#: Most refs one ``cdn.ownership`` call answers for.
OWNERSHIP_BATCH = 100
#: Most refs one ``cdn.describe_many`` call answers for.
DESCRIBE_BATCH = 50

_CDN_FUNCTIONS = (OWNERSHIP_FUNCTION, "cdn.describe_many", "cdn.describe")
#: Transports whose wiring is on record here: the registry and FUNCTION_ROUTES.
_KNOWN_TRANSPORTS = frozenset({"inprocess", "http"})

#: The ref types a CDN may keep private. Pictures are not among them, so a listing
#: of pictures costs no call when it is read.
_MAY_BE_PRIVATE = ("video/", "file/", "audio/")


def cdn_configured() -> bool:
    """Whether this deployment has a CDN, as far as its settings tell.

    Over ``inprocess`` and ``http``: one of ``_CDN_FUNCTIONS`` is registered here or
    matched by ``FUNCTION_ROUTES``. A route to another ``cdn.*`` Function alone does
    not count; check ``W003`` names it. A bus or a custom transport does its
    own addressing, so there it is ``True`` unless ``MEDIA_FUNCTION`` is ``""``.
    Nothing is called.
    """
    from stapel_core.comm import comm_setting, function_registry

    from ..conf import listings_settings

    if str(comm_setting("FUNCTION_TRANSPORT", "inprocess") or "") not in _KNOWN_TRANSPORTS:
        return bool(listings_settings.MEDIA_FUNCTION)
    routes = tuple(comm_setting("FUNCTION_ROUTES", {}) or {})
    registered = function_registry.names()
    return any(name in registered or name.startswith(routes) for name in _CDN_FUNCTIONS)


def held_refs(listing) -> set[str]:
    """Every ref the loaded row holds, published or draft."""
    stored = [] if listing is None else [*(listing.images or []), *(listing.images_draft or [])]
    return {ref for ref in stored if isinstance(ref, str)}


def _may_add(item) -> Optional[bool]:
    """What one item of the answer says; ``None`` when it does not say enough."""
    if not isinstance(item, dict) or not isinstance(item.get("exists"), bool):
        return None
    if not item["exists"]:
        return False
    if not isinstance(item.get("owned"), bool):
        return None
    return item["owned"] or item.get("shared") is True


def answers_for(refs: Iterable[str], actor: str) -> dict[str, Optional[bool]]:
    """Whether ``actor`` may add each of ``refs``; ``None``: no usable answer.

    One call per :data:`OWNERSHIP_BATCH`. It stops at the first batch with a ref that
    may not be added: the write is refused then, whatever the others say, and refs
    that were not reached are ``None``."""
    from stapel_core.comm import call

    refs = list(refs)
    answers: dict[str, Optional[bool]] = dict.fromkeys(refs)
    for start in range(0, len(refs), OWNERSHIP_BATCH):
        batch = refs[start:start + OWNERSHIP_BATCH]
        try:
            answer = call(OWNERSHIP_FUNCTION, {"refs": batch, "owner_id": actor})
            items = {i.get("ref"): i for i in answer["items"] if isinstance(i, dict)}
        except Exception as exc:  # noqa: BLE001 — whatever failed, there is no answer
            logger.warning("listings: %s did not answer for %d ref(s) (%s)",
                           OWNERSHIP_FUNCTION, len(batch), type(exc).__name__)
            items = {}
        answers.update({ref: _may_add(items.get(ref)) for ref in batch})
        if not all(answers[ref] for ref in batch):
            break
    return answers


def refuse_unproven(refs: Iterable[str], answers: dict[str, Optional[bool]]) -> None:
    """Raise unless ``answers`` allows every one of ``refs``: 403 for a file that is
    not the account's or that the CDN does not have, 503 without a complete answer."""
    refs = list(refs)
    for ref in refs:
        if answers.get(ref) is False:
            raise StapelServiceError(403, ERR_403_IMAGE_NOT_OWNED, {"ref": ref[:80]})
    if any(answers.get(ref) is None for ref in refs):
        raise StapelServiceError(503, ERR_503_IMAGE_UNAVAILABLE)


def check_refs(refs: Iterable[str], *, actor: str, stored: Iterable[str] = ()) -> None:
    """Check the refs a write by the account ``actor`` adds to a listing.

    ``stored`` are the refs the listing holds already. Raises ``StapelServiceError``
    403 ``listing_image_not_owned`` or 503 ``listing_image_unavailable``; call it
    before anything is written.
    """
    held = set(stored)
    new = [ref for ref in dict.fromkeys(refs) if ref not in held]
    if new and cdn_configured():
        refuse_unproven(new, answers_for(new, actor))


def claims_are_settled() -> bool:
    """Whether a claim published by a write that just returned has been applied:
    no transaction is open, and the bus delivers inside this process."""
    from django.db import router, transaction
    from stapel_core.bus import carries_in_process
    from stapel_core.django.cdn.ref_sync import get_ref_sync_topic

    from ..models import Listing

    if transaction.get_connection(router.db_for_write(Listing)).in_atomic_block:
        return False
    return carries_in_process(get_ref_sync_topic())


def may_be_private(refs: Iterable[str]) -> list[str]:
    """Those of ``refs`` whose type a CDN may keep private."""
    strings = dict.fromkeys(r for r in refs if isinstance(r, str))
    return [r for r in strings if r.startswith(_MAY_BE_PRIVATE)]


def withheld_refs(refs: Iterable[str], *, just_added: bool = False) -> Optional[list[str]]:
    """Those of ``refs`` a reader of the listing gets no link to; ``None``: not known.

    The CDN is asked as a reader without an account would. Only videos, documents and
    recordings are asked about; for other refs nothing is called. ``just_added``: some
    of them were stored by this very write, whose claim may still be on its way.
    """
    from stapel_core.comm import call

    from ..conf import listings_settings

    asked = may_be_private(refs)
    function = listings_settings.MEDIA_FUNCTION
    if not asked or not function or not cdn_configured():
        return []
    if just_added and not claims_are_settled():
        return None
    withheld = []
    try:
        for start in range(0, len(asked), DESCRIBE_BATCH):
            batch = asked[start:start + DESCRIBE_BATCH]
            items = call(function, {"refs": batch, "consumer": "listings"})["items"]
            withheld += [
                ref for ref in batch
                if (items.get(ref) or {}).get("meta_reason") == "not_authorized"
            ]
    except Exception as exc:  # noqa: BLE001 — a read or a finished write never fails on this
        logger.warning("listings: %s did not answer for %d ref(s) (%s)",
                       function, len(asked), type(exc).__name__)
        return None
    return withheld


__all__ = [
    "answers_for",
    "cdn_configured",
    "check_refs",
    "claims_are_settled",
    "held_refs",
    "may_be_private",
    "refuse_unproven",
    "withheld_refs",
]
