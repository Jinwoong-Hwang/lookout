"""Built-in model defaults, validated user overrides, and last-known-good recovery."""

import copy
import fcntl
import hashlib
import json
import os
import re
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path

from . import config

# Model IDs are passed to CLIs, so they must never start with a flag prefix.
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:\[\]-]{0,79}$")
_BUILTIN_PATH = Path(__file__).with_name("models.json")
_MODEL_LISTS = {"claude": "models", "agy": "fallback_models"}
_OVERRIDE_KEYS = {"version", "extra_models", "effort_contracts", "agy_family_contracts"}
_LOCK = threading.RLock()
_builtin_cache = None
_catalog_cache = None


class CatalogError(ValueError):
    """A user model catalog does not satisfy the built-in contracts."""


def _file_stamp(path: Path):
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)


def _builtin_snapshot():
    global _builtin_cache
    stamp = (_BUILTIN_PATH, _file_stamp(_BUILTIN_PATH))
    if _builtin_cache is None or _builtin_cache[0] != stamp:
        raw = _BUILTIN_PATH.read_bytes()
        _builtin_cache = (stamp, hashlib.sha256(raw).hexdigest(), json.loads(raw))
    return _builtin_cache[1:]


def builtin_catalog() -> dict:
    """Return the shipped catalog snapshot."""
    with _LOCK:
        return copy.deepcopy(_builtin_snapshot()[1])


def _custom_path() -> Path:
    return Path(config.path(config.CFG.get("custom_dir") or "custom")) / "models.json"


def _lkg_path() -> Path:
    return Path(config.HERMES_HOME) / ".lookout-state" / "lkg" / "models.lkg.json"


def _unique_keys(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise CatalogError(f"duplicate model catalog key: {key!r}")
        obj[key] = value
    return obj


def _merge_custom(builtin: dict, data) -> dict:
    if not isinstance(data, dict) or data.keys() - _OVERRIDE_KEYS:
        raise CatalogError("model overrides must be an object with only version, extra_models, "
                           "effort_contracts, and agy_family_contracts")
    version = data.get("version", builtin["version"])
    if type(version) is not int or version != builtin["version"]:
        raise CatalogError(f"unsupported model catalog version: {version!r}")

    merged = copy.deepcopy(builtin)
    extra = data.get("extra_models", {})
    if not isinstance(extra, dict) or extra.keys() - _MODEL_LISTS.keys():
        raise CatalogError("extra_models must map claude or agy to a list of model IDs")
    for engine, models in extra.items():
        if not isinstance(models, list) or any(not isinstance(m, str) or not _MODEL_RE.fullmatch(m) for m in models):
            raise CatalogError(f"extra_models.{engine} contains an invalid model list")
        key = _MODEL_LISTS[engine]
        base = merged["engines"][engine][key]
        merged["engines"][engine][key] = list(dict.fromkeys([*base, *models]))

    model_efforts = tuple(dict.fromkeys(e for engine in builtin["engines"].values() for e in engine["efforts"]))
    agy_efforts = tuple(suffix.removeprefix("-") for suffix in builtin["engines"]["agy"]["effort_suffixes"])
    claude = merged["engines"]["claude"]
    codex = merged["engines"]["codex"]
    light_fallback = claude["light_fallback"]
    for field, allowed_efforts in (("effort_contracts", model_efforts), ("agy_family_contracts", agy_efforts)):
        overrides = data.get(field, {})
        if not isinstance(overrides, dict):
            raise CatalogError(f"{field} must be an object")
        existing = builtin[field]
        for name, efforts in overrides.items():
            if not isinstance(name, str) or not _MODEL_RE.fullmatch(name):
                raise CatalogError(f"invalid {field} key: {name!r}")
            allowed = existing.get(name, allowed_efforts)
            if name not in existing:
                if field == "agy_family_contracts":
                    if not name.endswith("-"):
                        raise CatalogError(f"{field}.{name} must end with '-'")
                elif name == codex["sol_model"]:
                    allowed = codex["efforts"]
                elif name in claude["models"]:
                    allowed = claude["efforts"]
            if not isinstance(efforts, list) or not efforts or any(e not in allowed for e in efforts):
                raise CatalogError(f"{field}.{name} requires a non-empty subset of {list(allowed)}")
            if field == "effort_contracts" and name not in existing and name == light_fallback["model"]:
                if light_fallback["effort"] not in efforts:
                    raise CatalogError(f"{field}.{name} must include the light fallback effort {light_fallback['effort']!r}")
            merged[field][name] = [effort for effort in allowed if effort in efforts]

    # In sorted order, a prefix that overlaps any later entry also overlaps its neighbor.
    prefixes = sorted(merged["agy_family_contracts"])
    for prefix, next_prefix in zip(prefixes, prefixes[1:]):
        if next_prefix.startswith(prefix):
            raise CatalogError(f"agy_family_contracts prefixes {prefix!r} and {next_prefix!r} overlap")
    return merged


def validate_custom_catalog(data) -> dict:
    """Validate an override and return its merged catalog without changing files."""
    with _LOCK:
        return _merge_custom(_builtin_snapshot()[1], data)


def _atomic_json(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as tmp:
        temporary = Path(tmp.name)
        try:
            json.dump(data, tmp, ensure_ascii=False, indent=2)
            tmp.write("\n")
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp.close()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


@contextmanager
def _write_lock(lkg: Path):
    """Serialize override mutations with LKG updates from other processes."""
    lkg.parent.mkdir(parents=True, exist_ok=True)
    with lkg.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _load_lkg(path: Path, builtin_hash: str, builtin: dict) -> dict | None:
    try:
        saved = json.loads(path.read_bytes(), object_pairs_hook=_unique_keys)
        if saved["builtin_hash"] != builtin_hash:
            return None
        catalog = saved["catalog"]
        merged = _merge_custom(builtin, {
            "version": catalog["version"],
            "extra_models": {engine: catalog["engines"][engine][key] for engine, key in _MODEL_LISTS.items()},
            "effort_contracts": catalog["effort_contracts"],
            "agy_family_contracts": catalog["agy_family_contracts"],
        })
        return merged if merged == catalog else None
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return None


def _snapshot():
    global _catalog_cache
    with _LOCK:
        builtin_hash, builtin = _builtin_snapshot()
        custom, lkg = _custom_path(), _lkg_path()
        try:
            custom_stamp = _file_stamp(custom)
        except OSError as exc:
            custom_stamp = (type(exc), exc.errno)
        key = (builtin_hash, custom, custom_stamp, lkg)
        warning = None
        try:
            stale_lkg = custom_stamp is None and _file_stamp(lkg) is not None
        except OSError as exc:
            stale_lkg = False
            warning = f"Cannot inspect the last known good model catalog ({exc})."
        if _catalog_cache is not None and _catalog_cache[0] == key and not stale_lkg and warning is None:
            return _catalog_cache[1:]

        catalog, source = builtin, "builtin"
        if stale_lkg:
            try:
                with _write_lock(lkg):
                    if _file_stamp(custom) is None:
                        lkg.unlink(missing_ok=True)
            except OSError as exc:
                warning = f"Cannot remove the last known good model catalog ({exc})."
        elif custom_stamp is not None:
            try:
                data = json.loads(custom.read_bytes(), object_pairs_hook=_unique_keys)
                catalog = _merge_custom(builtin, data)
            except (OSError, ValueError, RecursionError) as exc:
                catalog = _load_lkg(lkg, builtin_hash, builtin)
                source = "lkg" if catalog is not None else "builtin_fallback"
                catalog = catalog if catalog is not None else builtin
                warning = f"Cannot load custom model catalog ({exc}); using {source}."
            else:
                source = "custom"
                try:
                    with _write_lock(lkg):
                        # The override or built-in may have changed during validation.
                        if (_file_stamp(custom) == custom_stamp and _builtin_snapshot()[0] == builtin_hash
                                and _load_lkg(lkg, builtin_hash, builtin) != catalog):
                            _atomic_json(lkg, {"builtin_hash": builtin_hash, "catalog": catalog})
                except OSError as exc:
                    warning = f"Cannot persist the last known good model catalog ({exc})."
        # Keep the original engines module's tuple values and mutable contract
        # dictionaries available for existing callers and patch.dict users.
        catalog = {
            **catalog,
            "effort_contracts": {model: tuple(efforts) for model, efforts in catalog["effort_contracts"].items()},
            "agy_family_contracts": {prefix: tuple(efforts) for prefix, efforts in catalog["agy_family_contracts"].items()},
        }
        if custom_stamp is None and warning:
            _catalog_cache = None  # Retry cleanup on the next read.
        else:
            _catalog_cache = (key, catalog, source, warning)
        return catalog, source, warning


def _runtime_catalog() -> dict:
    return _snapshot()[0]


def load_catalog() -> dict:
    """Return a copy of the effective model catalog."""
    catalog = copy.deepcopy(_runtime_catalog())
    for field in ("effort_contracts", "agy_family_contracts"):
        catalog[field] = {key: list(efforts) for key, efforts in catalog[field].items()}
    return catalog


def catalog_source() -> str:
    return _snapshot()[1]


def catalog_warning() -> str | None:
    return _snapshot()[2]


def save_custom_catalog(data) -> dict:
    """Validate before replacing the override, then refresh the effective catalog and LKG."""
    with _LOCK:
        validate_custom_catalog(data)
        with _write_lock(_lkg_path()):
            _atomic_json(_custom_path(), data)
        return load_catalog()


def reset_custom_catalog() -> dict:
    """Remove the override and its LKG so a later invalid override cannot revive it."""
    with _LOCK:
        custom, lkg = _custom_path(), _lkg_path()
        with _write_lock(lkg):
            custom.unlink(missing_ok=True)
            lkg.unlink(missing_ok=True)
        return load_catalog()
