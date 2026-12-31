"""The one place that may go without libvips: the publish job.

It has no libvips and waits for a green CI run on the same commit, where the
tests marked ``needs_image_stack`` run. They are deselected there, not skipped:
stapel-cdn's claim proof judges only a whole run. Everywhere else a missing
libvips is a failure.
"""
from __future__ import annotations

import os


def _loadable() -> bool:
    try:
        import pyvips  # noqa: F401
    except (ImportError, OSError):
        return False
    return True


def deselect_without_libvips(config, items) -> None:
    if os.environ.get("GITHUB_WORKFLOW") != "Publish to PyPI" or _loadable():
        return
    left_out = [item for item in items if item.get_closest_marker("needs_image_stack")]
    if left_out:
        config.hook.pytest_deselected(items=left_out)
        items[:] = [item for item in items if item not in left_out]
