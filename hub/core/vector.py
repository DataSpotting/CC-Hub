"""pgvector's ``vector`` column type, without numpy.

Embeddings (headlines, trend items) are made by Ollama on the PC and stored as ``vector`` so
PostgreSQL can compare them: ``<#>`` is the negative inner product, which for the unit vectors
Ollama's ``/api/embed`` returns is minus the cosine. pgvector's own Python package would bring
numpy, which nothing else here needs, so this is the small part of it the hub uses: a column
type that takes any sequence of numbers and gives back ``array('f')``, and the operators.

The column has no fixed size: ``EMBED_MODEL`` can change, and a different model makes vectors
of another length. Comparisons therefore check ``vector_dims`` first (``same_size``), so an old
headline embedded by the previous model is left out rather than failing the query.
"""

from __future__ import annotations

from array import array
from collections.abc import Sequence

from sqlalchemy import Float, Integer, bindparam, func
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.types import UserDefinedType


def to_text(vector: Sequence[float]) -> str:
    return "[" + ",".join(repr(float(x)) for x in vector) + "]"


def from_text(value) -> array | None:
    if value is None:
        return None
    if isinstance(value, str):
        inner = value.strip().strip("[]")
        return array("f", (float(x) for x in inner.split(",") if x.strip()))
    return array("f", value)


class Vector(UserDefinedType):
    """A pgvector ``vector`` of any length, as ``array('f')`` in Python."""

    cache_ok = True

    def get_col_spec(self, **kw) -> str:
        return "vector"

    def bind_processor(self, dialect):
        def process(value):
            return None if value is None else to_text(value)
        return process

    def result_processor(self, dialect, coltype):
        return from_text

    def bind_expression(self, bindvalue):
        # asyncpg sends a parameter typed as the column's type; text in, cast here.
        return func.cast(bindvalue, self)

    class comparator_factory(UserDefinedType.Comparator):
        def inner_product(self, other) -> ColumnElement[float]:
            """The inner product (pgvector's ``<#>`` is its negative)."""
            return -self.op("<#>", return_type=Float)(literal(other))

        def dims(self) -> ColumnElement[int]:
            return func.vector_dims(self.expr, type_=Integer)


def literal(vector: Sequence[float]):
    """A vector as a query parameter."""
    return bindparam(None, list(vector), type_=Vector())


def same_size(column, vector: Sequence[float]) -> ColumnElement[bool]:
    """Whether ``column`` holds a vector as long as ``vector``: one made by the same model."""
    return func.vector_dims(column) == len(vector)
