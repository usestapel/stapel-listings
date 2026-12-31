"""Admin registration for stapel-listings.

Listings are operational data; the admin is read-mostly (status/moderation are
driven by the lifecycle and comm, not hand-edited) to avoid bypassing the state
machine and event emission.
"""
from django import forms
from django.contrib import admin
from stapel_core.django.api.errors import StapelServiceError

from .errors import STAPEL_LISTINGS_ERRORS
from .models import Favorite, Listing
from .services import media


class ListingAdminForm(forms.ModelForm):
    """Files a staff member adds are checked for that account; the others stay as they are."""

    #: Set by ``ListingAdmin.get_form`` on the class it builds for one request.
    actor = None

    def clean(self):
        cleaned = super().clean()
        held = media.held_refs(self.instance)
        for name in ("images", "images_draft"):
            value = (cleaned or {}).get(name)
            is_refs = isinstance(value, list) and all(isinstance(r, str) for r in value)
            if not is_refs:
                # An old row keeps what it has: it can still be edited elsewhere.
                if value is not None and value != getattr(self.instance, name):
                    self.add_error(name, 'Enter a list of file refs: ["<type>/<hash>", ...].')
                continue
            try:
                media.check_refs(value, actor=self.actor, stored=held)
            except StapelServiceError as exc:
                self.add_error(name, STAPEL_LISTINGS_ERRORS[exc.error_key])
        return cleaned


@admin.register(Listing)
class ListingAdmin(admin.ModelAdmin):
    form = ListingAdminForm
    list_display = (
        "id", "title", "owner_id", "category_id", "status", "moderation_status",
        "price", "countable", "stock_quantity", "created_at",
    )
    list_filter = ("status", "moderation_status", "currency", "countable")
    search_fields = ("id", "title", "category_id")
    readonly_fields = (
        "features", "features_title", "features_badges", "features_search",
        "price_base", "published_at", "created_at", "updated_at", "deleted_at",
    )
    ordering = ("-id",)

    def get_form(self, request, obj=None, change=False, **kwargs):
        form = super().get_form(request, obj, change=change, **kwargs)
        form.actor = str(request.user.pk)
        return form


@admin.register(Favorite)
class FavoriteAdmin(admin.ModelAdmin):
    list_display = ("id", "user_id", "listing_id", "created_at")
    search_fields = ("user_id", "listing_id")
    ordering = ("-id",)
