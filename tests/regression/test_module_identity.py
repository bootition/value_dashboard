"""Cached-module identity/freshness primitive regression (task-118 stage B).

Isolated filesystem + constructed ModuleType only: no analysed script is
imported or executed, no database is opened, and no maintenance command runs.

Covered contract from app/core/storage/module_identity.py:
- exact types.ModuleType (subclass/look-alike rejected);
- __spec__.origin and __file__ must both be non-empty strings resolving to the
  caller-supplied literal source path;
- marker comes from that same module and must equal the source st_mtime_ns;
- non-regular/missing/unresolvable sources return False;
- Unicode and '#' paths are real paths, resolved normally;
- a legitimate cached-module monkeypatch contract keeps working;
- unexpected exceptions from foreign objects are not swallowed.
"""

from __future__ import annotations

import os
import sys
import types
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.storage.module_identity import cached_module_matches_source  # noqa: E402

MARKER = "_loaded_source_mtime_ns"
_UNSET = object()


def _write_source(tmp_path: Path, name: str = "candidate.py", body: str = "VALUE = 1\n") -> Path:
    source = tmp_path / name
    source.write_text(body, encoding="utf-8")
    return source


def _module(
    source: Path,
    *,
    marker: object = _UNSET,
    marker_attr: str = MARKER,
    origin: object = _UNSET,
    file_value: object = _UNSET,
    name: str = "candidate",
) -> types.ModuleType:
    module = types.ModuleType(name)
    module.__spec__ = types.SimpleNamespace(
        origin=str(source) if origin is _UNSET else origin
    )
    module.__file__ = str(source) if file_value is _UNSET else file_value
    value = source.stat().st_mtime_ns if marker is _UNSET else marker
    setattr(module, marker_attr, value)
    return module


def _probe(module: object, source: Path) -> bool:
    return cached_module_matches_source(
        module, source_path=source, marker_attr=MARKER
    )


def test_only_exact_module_type_matches(tmp_path: Path) -> None:
    source = _write_source(tmp_path)
    assert _probe(_module(source), source) is True

    subclass = types.ModuleType("subclass")
    subclass.__class__ = type("ModuleSubclass", (types.ModuleType,), {})
    assert _probe(subclass, source) is False

    assert _probe(object(), source) is False
    assert _probe({"__file__": str(source)}, source) is False
    assert _probe(types.SimpleNamespace(__file__=str(source)), source) is False


def test_origin_and_file_must_target_the_literal_source(tmp_path: Path) -> None:
    source = _write_source(tmp_path)
    other = _write_source(tmp_path, "other.py")

    assert _probe(_module(source, origin=str(other)), source) is False
    assert _probe(_module(source, file_value=str(other)), source) is False
    assert _probe(_module(source, origin=""), source) is False
    assert _probe(_module(source, file_value=""), source) is False
    assert _probe(_module(source, origin=123), source) is False
    assert _probe(_module(source, file_value=123), source) is False
    assert _probe(_module(source, origin=None), source) is False
    assert _probe(_module(source, file_value=None), source) is False

    no_spec = types.ModuleType("no-spec")
    no_spec.__file__ = str(source)
    setattr(no_spec, MARKER, source.stat().st_mtime_ns)
    assert _probe(no_spec, source) is False

    relative = str(tmp_path / "nested" / ".." / source.name)
    assert _probe(_module(source, origin=relative, file_value=relative), source) is True
    assert _probe(_module(source, origin=Path(source)), source) is False


def test_marker_must_be_int_from_the_same_module(tmp_path: Path) -> None:
    source = _write_source(tmp_path)
    assert _probe(_module(source), source) is True
    assert _probe(_module(source, marker="stale"), source) is False
    assert _probe(_module(source, marker=float(source.stat().st_mtime_ns)), source) is False
    assert _probe(_module(source, marker=True), source) is False

    missing = types.ModuleType("missing-marker")
    missing.__spec__ = types.SimpleNamespace(origin=str(source))
    missing.__file__ = str(source)
    assert _probe(missing, source) is False

    wrong_attribute = _module(source)
    delattr(wrong_attribute, MARKER)
    assert _probe(wrong_attribute, source) is False

    assert (
        cached_module_matches_source(
            _module(source), source_path=source, marker_attr=""
        )
        is False
    )

    first = _module(source)
    second = _module(source, marker=source.stat().st_mtime_ns + 1)
    assert _probe(first, source) is True
    assert _probe(second, source) is False


def test_stale_and_other_file_mtime_do_not_match(tmp_path: Path) -> None:
    source = _write_source(tmp_path)
    stamp = source.stat().st_mtime_ns

    assert _probe(_module(source, marker=stamp + 1), source) is False

    other = _write_source(tmp_path, "other.py")
    os.utime(other, ns=(stamp + 50_000_000, stamp + 50_000_000))
    other_stamp = other.stat().st_mtime_ns
    assert _probe(_module(source, marker=other_stamp), source) is False
    assert _probe(_module(other, marker=other_stamp), other) is True
    assert _probe(_module(other, marker=other_stamp), source) is False


def test_missing_unusable_and_non_regular_sources_fail_closed(tmp_path: Path) -> None:
    source = _write_source(tmp_path)
    missing = tmp_path / "does-not-exist.py"
    assert _probe(_module(source), missing) is False
    assert _probe(_module(source), tmp_path) is False

    directory_module = types.ModuleType("directory")
    directory_module.__spec__ = types.SimpleNamespace(origin=str(tmp_path))
    directory_module.__file__ = str(tmp_path)
    setattr(directory_module, MARKER, tmp_path.stat().st_mtime_ns)
    assert _probe(directory_module, tmp_path) is False

    assert (
        cached_module_matches_source(
            _module(source), source_path="bad" + chr(0) + "path.py", marker_attr=MARKER
        )
        is False
    )
    assert (
        cached_module_matches_source(
            _module(source), source_path=b"bytes-path", marker_attr=MARKER
        )
        is False
    )


def test_unicode_and_hash_paths_are_real_paths(tmp_path: Path) -> None:
    source = _write_source(tmp_path, "冷库#v1.py", "PARKED = '冷库'\n")
    module = _module(source)
    assert _probe(module, source) is True
    assert _probe(module, str(source)) is True
    resolved = source.resolve()
    assert _probe(module, resolved) is True


def test_legal_cached_module_monkeypatch_contract(tmp_path: Path) -> None:
    source = _write_source(tmp_path)
    module = _module(source)
    module.schema_ddl_hints = lambda names: ["mock"]
    assert _probe(module, source) is True
    assert module.schema_ddl_hints([]) == ["mock"]

    stamp = source.stat().st_mtime_ns
    setattr(module, MARKER, stamp)
    assert _probe(module, source) is True
    setattr(module, MARKER, stamp + 1)
    assert _probe(module, source) is False


def test_unexpected_foreign_exception_is_not_swallowed(tmp_path: Path) -> None:
    source = _write_source(tmp_path)

    class ExplodingSpec:
        @property
        def origin(self) -> str:
            raise RuntimeError("unexpected spec failure")

    module = types.ModuleType("exploding")
    module.__spec__ = ExplodingSpec()
    module.__file__ = str(source)
    setattr(module, MARKER, source.stat().st_mtime_ns)
    with pytest.raises(RuntimeError):
        _probe(module, source)


def test_source_is_never_imported_or_executed(tmp_path: Path) -> None:
    source = _write_source(
        tmp_path,
        "explosive.py",
        "raise RuntimeError('must not execute')\nprint('must not run')\n",
    )
    received: list[str] = []

    class RecordingSpec:
        origin = str(source)

    module = types.ModuleType("recording")
    module.__spec__ = RecordingSpec()
    module.__file__ = str(source)
    setattr(module, MARKER, source.stat().st_mtime_ns)
    module.record = received.append
    assert _probe(module, source) is True
    assert received == []
