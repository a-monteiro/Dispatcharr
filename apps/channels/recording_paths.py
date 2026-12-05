"""Confine DVR artifact paths taken from Recording.custom_properties.

``custom_properties`` is writable by DVR managers through the API, so the
``file_path`` / ``_hls_dir`` values it carries must never reach a filesystem
sink (resume, startup recovery, remux input/output, rmtree/remove) unless they
name a real child of the fixed recordings root.
"""
import logging
import os
import shutil

logger = logging.getLogger(__name__)

# Upstream's fixed DVR library root (see _build_output_paths and
# apps.channels.api_views.RECORDINGS_STORAGE_ROOT). Read at call time so
# tests can point it at a temporary directory.
RECORDINGS_ROOT = "/data/recordings"


def confine_recording_path(path, *, root=None):
    """Return the canonical path if ``path`` is a strict descendant of the root.

    Returns None for non-string/relative/NUL-containing values, the root itself
    or any alias of it, anything resolving outside the root (``..`` or symlinked
    parents), and symlink leaves. A missing leaf is allowed (e.g. an MKV not yet
    written); its parents are still resolved.
    """
    if not isinstance(path, str) or not path or "\x00" in path:
        return None
    if not os.path.isabs(path):
        return None
    try:
        if os.path.islink(path):
            return None
        real = os.path.realpath(path)
        root_real = os.path.realpath(root or RECORDINGS_ROOT)
    except (OSError, ValueError):
        return None
    if real == root_real or not real.startswith(root_real.rstrip(os.sep) + os.sep):
        return None
    return real


def rmtree_confined(path, *, label="DVR", root=None):
    """Remove a confined HLS working directory; refuse anything else.

    Returns True when a directory was removed. Errors from rmtree propagate so
    callers keep their existing exception handling and logging.
    """
    safe = confine_recording_path(path, root=root)
    if safe is None:
        if path:
            logger.warning(f"{label}: refusing to remove unconfined path {path!r}")
        return False
    if not os.path.isdir(safe):
        return False
    shutil.rmtree(safe)
    return True
