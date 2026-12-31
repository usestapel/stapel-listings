"""Which tests need libvips, and the one place that may go without it."""
from __future__ import annotations

import os

import pytest


def _loadable() -> bool:
    try:
        import pyvips  # noqa: F401
    except (ImportError, OSError):
        return False
    return True


# The publish job has no libvips and waits for a green CI run on the same commit,
# where these tests run. Everywhere else a missing libvips is a failure.
needs_image_stack = pytest.mark.skipif(
    os.environ.get("GITHUB_WORKFLOW") == "Publish to PyPI" and not _loadable(),
    reason="no libvips in the publish job; CI ran this test on the same commit",
)
