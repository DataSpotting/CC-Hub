"""The operator's list of "this source is that outlet", for names no rule can join.

Google News names an outlet one way ("AP News", "WSJ") and MBFC another
("Associated Press", "Wall Street Journal"). A looser name match would sooner
or later give one outlet another's rating -- "Dallas" alone fits fifteen of
them -- so the join is written down by a person instead: curator source name ->
the address MBFC lists the outlet under. It is the highest-priority match
because it is a decision, not a guess.
"""

from __future__ import annotations

import json
from pathlib import Path

from hub.curator.ratings.normalise import name_key, outlet_domain

ALIASES_PATH = Path(__file__).with_name("aliases.json")


class AliasError(Exception):
    """The alias file cannot be read; the message says what to fix."""


def load_aliases(path: Path | None = None) -> dict[str, str]:
    """``name_key(source name)`` -> the outlet's address, from the alias file."""
    path = path or ALIASES_PATH
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except OSError as exc:
        raise AliasError(f"Cannot read {path}: {exc.strerror or exc}") from exc
    except json.JSONDecodeError as exc:
        raise AliasError(f"{path} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise AliasError(f"{path} must be a JSON object of name: address pairs.")
    aliases: dict[str, str] = {}
    for name, target in data.items():
        if name.startswith("_"):
            continue
        key, address = name_key(name), outlet_domain(target if isinstance(target, str) else None)
        if not key or address is None:
            raise AliasError(f"{path}: {name!r} needs an address like pbs.org, not {target!r}.")
        aliases[key] = address
    return aliases
