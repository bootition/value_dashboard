"""Bounded cached-module identity/freshness primitive (task-118).

One question only: does this already-loaded module object still truthfully
identify the caller-supplied *literal source file* at call time?

The answer is derived from the actual module metadata and the actual file
metadata, never from names, registries or a second lazy wrapper:

* the object must be an exact types.ModuleType instance (a subclass or a
  look-alike object does not qualify);
* module.__spec__.origin and module.__file__ must both be non-empty strings
  that resolve to the same caller-provided source path;
* the cached marker attribute (read from that same module object) must equal
  the source file's current st_mtime_ns, and the source must be a regular
  file.

Contract failures (wrong type, missing/non-str/empty spec origin or __file__,
missing/non-int marker, unresolvable path, missing file, stat OSError,
non-regular file) return False so a loader can re-assemble the module from its
literal path. Unexpected exceptions raised by foreign objects (for example a
module-level __getattr__ raising something other than AttributeError) are not
swallowed.

Narrow honesty boundary: this is metadata identity plus file-mtime freshness,
**not cryptographic content authentication**. Module/spec/__file__/marker data
fields can be synthesised, an in-process actor can monkeypatch module members,
and a check-then-use caller still has a TOCTOU window; none of those are
prevented here. Callers must pass the literal source path and a literal marker
attribute name on every call and must not treat True as an integrity signature.

This module only reads Path metadata and module attributes; it never imports
the target, opens a database or executes analysed source.
"""

from __future__ import annotations

import stat
import types
from pathlib import Path


def cached_module_matches_source(
    module: object,
    *,
    source_path: str | Path,
    marker_attr: str,
) -> bool:
    """Return whether the actual module object tracks the source right now.

    module is the actual cached module object to validate, source_path is the
    caller's literal source path, and marker_attr is the literal attribute name
    where that module recorded the loaded file mtime. All three are required;
    there is no registry lookup or name-based fallback.
    """
    if type(module) is not types.ModuleType:
        return False
    if not isinstance(source_path, (str, Path)) or isinstance(source_path, bytes):
        return False
    if not isinstance(marker_attr, str) or not marker_attr:
        return False
    try:
        resolved_source = Path(source_path).resolve()
    except (OSError, ValueError, TypeError):
        return False
    spec = getattr(module, "__spec__", None)
    origin = getattr(spec, "origin", None)
    file_value = getattr(module, "__file__", None)
    marker = getattr(module, marker_attr, None)
    if not isinstance(origin, str) or not origin:
        return False
    if not isinstance(file_value, str) or not file_value:
        return False
    if type(marker) is not int:
        return False
    try:
        origin_path = Path(origin).resolve()
        file_path = Path(file_value).resolve()
    except (OSError, ValueError, TypeError):
        return False
    if origin_path != resolved_source or file_path != resolved_source:
        return False
    try:
        source_status = resolved_source.stat()
    except (OSError, ValueError, TypeError):
        return False
    if not stat.S_ISREG(source_status.st_mode):
        return False
    return source_status.st_mtime_ns == marker
