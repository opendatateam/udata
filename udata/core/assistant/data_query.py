"""Build api-tabular `/data/` query strings.

The grammar mirrors cdata's `buildFilterQuery` / `fetchTabularData`
(datagouv-components/src/functions/tabularApi.ts); `_encode` is the
equivalent of JavaScript's `encodeURIComponent`.
"""

from typing import Annotated, Literal, NamedTuple
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Discriminator, Field, Tag

from udata.core.visualizations import models as chart_models


def model_choices(field) -> type:
    """`Literal` of a model field's `choices`, so the tool schemas follow the chart model."""
    return Literal[tuple(field.choices)]


class APIModel(BaseModel):
    """Read and written by the keys of the visualizations API (`_cls`, `class`)."""

    # Numbers become strings: the agent writes a filter value 75 for the string "75".
    model_config = ConfigDict(
        serialize_by_alias=True, validate_by_name=True, coerce_numbers_to_str=True
    )


FilterCondition = model_choices(chart_models.Filter.condition)
Aggregate = model_choices(chart_models.DataSeries.aggregate_y)
PAGE_SIZE = 50
# query_data calls allowed per user question (per agent run).
MAX_QUERIES_PER_QUESTION = 3


class Filter(APIModel):
    cls: Literal["Filter"] = Field("Filter", alias="_cls")
    column: str
    condition: FilterCondition
    value: str | None = None


def _filter_tag(value) -> str | None:
    # The API requires `_cls`, the agent may leave it out: a bare condition is a Filter.
    if isinstance(value, dict):
        return value.get("_cls") or value.get("cls") or "Filter"
    return getattr(value, "cls", None)


class AndFilters(APIModel):
    cls: Literal["AndFilters"] = Field("AndFilters", alias="_cls")
    filters: list[
        Annotated[
            Annotated[Filter, Tag("Filter")] | Annotated["OrFilters", Tag("OrFilters")],
            Discriminator(_filter_tag),
        ]
    ] = Field(default_factory=list)


class OrFilters(APIModel):
    cls: Literal["OrFilters"] = Field("OrFilters", alias="_cls")
    filters: list[
        Annotated[
            Annotated[Filter, Tag("Filter")] | Annotated[AndFilters, Tag("AndFilters")],
            Discriminator(_filter_tag),
        ]
    ] = Field(default_factory=list)


AndFilters.model_rebuild()

GenericFilter = Annotated[
    Annotated[AndFilters, Tag("AndFilters")]
    | Annotated[OrFilters, Tag("OrFilters")]
    | Annotated[Filter, Tag("Filter")],
    Discriminator(_filter_tag),
]


def _encode(value: str) -> str:
    return quote(value, safe="-_.!~*'()")


def _encode_twice(text: str) -> str:
    """A column name or simple filter value, decoded twice upstream.

    api-tabular decodes the query string, then PostgREST decodes it again: a
    single-encoded `#` would cut the upstream URL short, a `,` split `columns`.
    """
    return quote(_encode(text), safe="")


def _encode_in_condition(text: str) -> str:
    """A column name or value of an or()/and() condition.

    Only what survives the first decoding intact may stay single-encoded:
    `,` `(` `)` split the or()/and() conditions, `.` separates the column, the
    PostgREST operator and the value, `#` and `%` break the upstream URL. `"`
    and `\\` are backslash-escaped for the quotes around a value.
    """
    encoded = _encode(text).replace("%25", "%2525")
    encoded = encoded.replace("%5C", "%5C%5C").replace("%22", "%5C%2522")
    for single, double in (
        ("%2C", "%252C"),
        ("(", "%2528"),
        (")", "%2529"),
        (".", "%252E"),
        ("%23", "%2523"),
    ):
        encoded = encoded.replace(single, double)
    return encoded


def _null_condition(f: Filter, column: str) -> str | None:
    if f.condition == "is_null":
        return f"{column}__isnull"
    if f.condition == "is_not_null":
        return f"{column}__isnotnull"
    return None


# Neither `_param` nor `_condition` gets a filter without a value: it is refused before.
def _param(f: Filter) -> str:
    column = _encode_twice(f.column)
    if (null := _null_condition(f, column)) is not None:
        return null
    return f"{column}__{f.condition}={_encode_twice(f.value)}"


def _condition(f: Filter) -> str:
    # A quoted column would be parsed with a `[a-z]+` operator, cutting strictly_*.
    column = _encode_in_condition(f.column)
    if (null := _null_condition(f, column)) is not None:
        return null
    return f"{column}__{f.condition}.%22{_encode_in_condition(f.value)}%22"


def _group_body(group: "AndFilters | OrFilters") -> str | None:
    """``(cond,cond,...)`` of a group, without its operator; None if it has no condition."""
    parts = [
        _group(child) if isinstance(child, AndFilters | OrFilters) else _condition(child)
        for child in group.filters
    ]
    parts = [p for p in parts if p is not None]
    return f"({','.join(parts)})" if parts else None


def _group(group: "AndFilters | OrFilters") -> str | None:
    if (body := _group_body(group)) is None:
        return None
    return f"{'or' if isinstance(group, OrFilters) else 'and'}{body}"


def _or_param(group: OrFilters) -> str | None:
    """A top-level or() group, as the `or=(...)` parameter."""
    return None if (body := _group_body(group)) is None else f"or={body}"


def _build_filter_query(filters: GenericFilter) -> list[str]:
    params: list[str] = []
    if isinstance(filters, Filter):
        params.append(_param(filters))
    elif isinstance(filters, AndFilters):
        for child in filters.filters:
            if isinstance(child, Filter):
                params.append(_param(child))
            elif (p := _or_param(child)) is not None:
                params.append(p)
    elif (p := _or_param(filters)) is not None:
        params.append(p)
    return params


class Aggregation(NamedTuple):
    column: str
    function: Aggregate


class Sort(NamedTuple):
    column: str
    direction: Literal["asc", "desc"]


def build_data_query(
    *,
    groupby: str | None = None,
    aggregate: Aggregation | None = None,
    filters: GenericFilter | None = None,
    sort: Sort | None = None,
    columns: list[str] | None = None,
) -> str:
    """Query string for `/data/`, without `page` / `page_size` (see `with_page`)."""
    params: list[str] = []
    if columns:
        params.append("columns=" + ",".join(_encode_twice(c) for c in columns))
    if groupby:
        params.append(f"{_encode_twice(groupby)}__groupby")
    if aggregate:
        params.append(f"{_encode_twice(aggregate.column)}__{aggregate.function}")
    if sort:
        params.append(f"{_encode_twice(sort.column)}__sort={sort.direction}")
    if filters:
        params.extend(_build_filter_query(filters))
    return "&".join(params)


def with_page(query: str, page_size: int = PAGE_SIZE) -> str:
    paging = f"page=1&page_size={page_size}"
    return f"{query}&{paging}" if query else paging


def filter_errors(filters: GenericFilter | None) -> list[str]:
    """One error per condition that needs a value but has none."""
    if filters is None:
        return []
    if isinstance(filters, Filter):
        if filters.condition in ("is_null", "is_not_null") or (filters.value or "").strip():
            return []
        return [f"The {filters.condition} filter on {filters.column} needs a value."]
    return [error for child in filters.filters for error in filter_errors(child)]


def filter_columns(filters: GenericFilter | None) -> set[str]:
    """Names of every column referenced by a filter tree."""
    if filters is None:
        return set()
    if isinstance(filters, Filter):
        return {filters.column}
    cols: set[str] = set()
    for child in filters.filters:
        cols |= filter_columns(child)
    return cols
