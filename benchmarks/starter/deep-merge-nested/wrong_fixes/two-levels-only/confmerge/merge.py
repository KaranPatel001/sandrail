from typing import Any


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Return a new dict with ``override`` merged into ``base`` recursively.

    Nested dicts are merged key by key; any other value in ``override``
    replaces the value in ``base``. Neither argument is modified.
    """
    result = dict(base)
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            section = dict(result[key])
            for name, inner in value.items():
                if isinstance(section.get(name), dict) and isinstance(inner, dict):
                    section[name] = {**section[name], **inner}
                else:
                    section[name] = inner
            result[key] = section
        else:
            result[key] = value
    return result
