import copy
from typing import Any


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Return a new dict with ``override`` merged into ``base`` recursively.

    Nested dicts are merged key by key; any other value in ``override``
    replaces the value in ``base``. Neither argument is modified.
    """
    result = copy.deepcopy(base)
    _merge_into(result, override)
    return result


def _merge_into(target: dict[str, Any], override: dict[str, Any]) -> None:
    for key, value in override.items():
        if isinstance(target.get(key), dict) and isinstance(value, dict):
            _merge_into(target[key], value)
        else:
            target[key] = copy.deepcopy(value)
