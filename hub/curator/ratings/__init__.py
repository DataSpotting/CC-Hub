"""Outlet ratings from outside raters (Media Bias/Fact Check so far).

A provider is one ``parse_*(data) -> ParseResult`` function registered below;
reading the file, the once-a-year guard, storing and matching are shared. See
CLAUDE.md, "Outlet ratings".
"""

from __future__ import annotations

from collections.abc import Callable

from hub.curator.ratings.mbfc import PROVIDER as MBFC
from hub.curator.ratings.mbfc import parse_mbfc
from hub.curator.ratings.rows import ParseResult

PROVIDERS: dict[str, Callable[[object], ParseResult]] = {
    MBFC: parse_mbfc,
}
