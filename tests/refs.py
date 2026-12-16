"""Hash-shaped CDN refs for tests.

Since 0.31.0 the ref fields claim only what stapel-cdn issues,
``<type>/<64 hex>``. ``R("product/aa")`` keeps a readable tag and maps it to
that shape; the hash depends on the tag only, so ``R("avatar/aa")`` and
``R("product/aa")`` name the same bytes under two asset types (a retype).
"""
import hashlib


def R(readable: str) -> str:
    kind, tag = readable.split("/", 1)
    return f"{kind}/{hashlib.sha256(tag.encode()).hexdigest()}"
