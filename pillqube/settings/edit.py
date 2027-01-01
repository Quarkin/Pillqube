"""Comment-preserving, validated TOML writer for Pillqube's config.toml."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from pillqube.core import config as config_mod
from pillqube.core import kept
from pillqube.core.constants import CONFIG_DIR, CONFIG_FILE

logger = logging.getLogger(__name__)

_HEADER_RE = re.compile(r"^\s*\[([^\[\]]+)\]\s*(?:#.*)?$")
_ARRAY_HEADER_RE = re.compile(r"^\s*\[\[([^\[\]]+)\]\]\s*(?:#.*)?$")


def toml_literal(value: Any) -> str:
    """Format a Python scalar or list of strings/numbers as a TOML literal."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value.is_integer():
            return f"{int(value)}.0"
        return f"{value:.4g}"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(toml_literal(item) for item in value) + "]"
    raise ValueError(f"unsupported TOML value type: {type(value).__name__}")


def _replace_key_in_text(text: str, section: str, key: str, value_toml: str) -> str:
    """Replace or insert ``key = value_toml`` inside ``section`` (empty string = top-level)."""
    has_bom = text.startswith("\ufeff")
    body = text[1:] if has_bom else text
    newline = "\r\n" if "\r\n" in body else "\n"
    lines = body.splitlines(keepends=True)

    key_re = re.compile(rf"^(\s*{re.escape(key)}\s*=\s*)([^#\r\n]*)(#.*)?$")
    out: list[str] = []
    current_section = ""
    found_section = section == ""
    replaced = False
    skip_brackets = 0

    for raw_line in lines:
        if skip_brackets > 0:
            code = raw_line.split("#", 1)[0]
            skip_brackets += code.count("[") - code.count("]")
            if skip_brackets < 0:
                skip_brackets = 0
            continue

        ending = (
            "\r\n"
            if raw_line.endswith("\r\n")
            else ("\n" if raw_line.endswith("\n") else "")
        )
        line = raw_line[: len(raw_line) - len(ending)]

        hdr = _HEADER_RE.match(line)
        arr_hdr = _ARRAY_HEADER_RE.match(line)
        if hdr or arr_hdr:
            if current_section == section and not replaced:
                if section == "" and out and out[-1].strip() != "":
                    out.append(f"{key} = {value_toml}{newline}")
                    out.append(newline)
                else:
                    out.append(f"{key} = {value_toml}{ending or newline}")
                replaced = True
            current_section = (hdr.group(1) if hdr else arr_hdr.group(1)).strip()
            if hdr and current_section == section:
                found_section = True
            out.append(raw_line)
            continue

        if current_section == section and not replaced:
            km = key_re.match(line)
            if km:
                rhs = km.group(2)
                depth = rhs.count("[") - rhs.count("]")
                if depth > 0:
                    skip_brackets = depth
                comment = f" {km.group(3)}" if km.group(3) else ""
                out.append(f"{km.group(1)}{value_toml}{comment}{ending}")
                replaced = True
                continue

        out.append(raw_line)

    if current_section == section and not replaced:
        if out and not out[-1].endswith(("\n", "\r\n")):
            out[-1] += newline
        out.append(f"{key} = {value_toml}{newline}")
        replaced = True
    elif not found_section and not replaced:
        if out and not out[-1].endswith(("\n", "\r\n")):
            out[-1] += newline
        if out and out[-1].strip() != "":
            out.append(newline)
        out.append(f"[{section}]{newline}{key} = {value_toml}{newline}")

    return ("\ufeff" if has_bom else "") + "".join(out)


def save_key(section: str, key: str, value: Any) -> tuple[bool, str]:
    """Update one key in ``config.toml``, validating before atomic write.

    Returns ``(ok, error_message)``.
    """
    try:
        value_toml = toml_literal(value)
    except ValueError as exc:
        return (False, str(exc))

    try:
        text = CONFIG_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    except OSError as exc:
        return (False, f"Could not read config.toml: {exc}")

    updated = _replace_key_in_text(text, section, key, value_toml)
    try:
        config_mod.parse(updated)
    except config_mod.ConfigError as exc:
        logger.debug("refusing invalid config update %s.%s=%s: %s", section, key, value_toml, exc)
        return (False, str(exc))

    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        kept.write_plain(CONFIG_FILE, updated.encode("utf-8"))
        return (True, "")
    except OSError as exc:
        return (False, f"Could not save config.toml: {exc}")


def save_keys(updates: list[tuple[str, str, Any]]) -> tuple[bool, str]:
    """Update multiple ``(section, key, value)`` entries in a single atomic write."""
    try:
        text = CONFIG_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    except OSError as exc:
        return (False, f"Could not read config.toml: {exc}")

    updated = text
    for section, key, value in updates:
        try:
            updated = _replace_key_in_text(updated, section, key, toml_literal(value))
        except ValueError as exc:
            return (False, str(exc))

    try:
        config_mod.parse(updated)
    except config_mod.ConfigError as exc:
        return (False, str(exc))

    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        kept.write_plain(CONFIG_FILE, updated.encode("utf-8"))
        return (True, "")
    except OSError as exc:
        return (False, f"Could not save config.toml: {exc}")
