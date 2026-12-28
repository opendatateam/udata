"""Declarative chart tool inputs, validation and conversion to the chart model."""

from collections.abc import Iterable
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_serializer,
)

from udata.core.assistant.data_query import (
    Aggregate,
    APIModel,
    GenericFilter,
    filter_columns,
    filter_errors,
    model_choices,
)
from udata.core.visualizations import models as visualization_models
from udata.core.visualizations.constants import MAX_CHART_SERIES

NUMERIC_TYPES = frozenset({"int", "float"})

# Never empty: a chart needs a title and a description to be saved.
StrippedText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]

ChartType = model_choices(visualization_models.DataSeries.type)
AxisType = model_choices(visualization_models.XAxis.type)
SortBy = model_choices(visualization_models.XAxis.sort_x_by)
SortDirection = model_choices(visualization_models.XAxis.sort_x_direction)
UnitPosition = model_choices(visualization_models.YAxis.unit_position)
X_AXIS_LIMIT = visualization_models.XAxis.limit
CHART_CLASS = visualization_models.Chart.__name__


class WithUnit(APIModel):
    unit: str | None = Field(None, description="Unit of the values")
    unit_position: UnitPosition = Field(
        "suffix", description="Whether the unit is written before or after the value"
    )

    # A null from the model takes the default, rather than a validation error that costs a retry.
    @field_validator("unit_position", mode="before")
    @classmethod
    def _null_is_the_default(cls, value, info):
        return cls.model_fields[info.field_name].default if value is None else value


class XAxis(APIModel):
    column_x: str = Field(description="Column of the X axis")
    sort_x_by: SortBy = Field(
        "axis_x", description="axis_x: sort by X; axis_y: sort by the Y value"
    )
    sort_x_direction: SortDirection = Field("asc", description="Sort direction")
    type: AxisType = Field(
        description="discrete for categories, continuous for ordered dates or numbers"
    )
    limit: int | None = Field(
        None,
        ge=X_AXIS_LIMIT.min_value,
        le=X_AXIS_LIMIT.max_value,
        description="Number of values shown after the sort "
        f"({X_AXIS_LIMIT.min_value} to {X_AXIS_LIMIT.max_value})",
    )


class YAxis(WithUnit):
    min: float | None = Field(None, description="Lower bound of the Y axis")
    max: float | None = Field(None, description="Upper bound of the Y axis")
    label: str | None = Field(None, description="Label of the Y axis")


# A series without what the whole chart sets: its type, its filters and its resource.
class SeriesInput(APIModel):
    model_config = ConfigDict(extra="forbid")

    column_y: str = Field(
        description="Column of the Y values; a count counts the rows of each X value"
    )
    aggregate_y: Aggregate | None = None


# The `content` of a chart, as the agent writes it: no `class`, the tool says the class.
class ChartContentInput(APIModel):
    x_axis: XAxis
    y_axis: YAxis | None = None
    series: list[SeriesInput] = Field(min_length=1, max_length=MAX_CHART_SERIES)
    # One type and one filter for every series: the chart form edits no other chart.
    type: ChartType = Field(description="Type of every series of the chart")
    filters: GenericFilter | None = Field(None, description="Filters of every series")


class CreateChartInput(BaseModel):
    title: StrippedText = Field(description="Title of the chart, not empty")
    description: StrippedText = Field(description="Description of the chart, not empty")
    content: ChartContentInput


class YAxisUpdate(YAxis):
    # A null from the model is no change, rather than a validation error that costs a retry.
    unit_position: UnitPosition | None = Field(
        None, description="Whether the unit is written before or after the value"
    )


class ContentUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: ChartType | None = Field(None, description="Type of every series of the chart")
    y_axis: YAxisUpdate | None = None


class UpdateChartInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: StrippedText | None = None
    description: StrippedText | None = None
    content: ContentUpdate | None = None


def aggregate_error(column: str, aggregate: Aggregate, column_type: str | None) -> str | None:
    """Refusal of an aggregate other than count on a column the profile does not type as numeric."""
    if aggregate == "count" or column_type is None or column_type in NUMERIC_TYPES:
        return None
    return f"The {aggregate} aggregate needs a numeric column: {column} is of type {column_type}."


def query_aggregate_error(column: str, aggregate: Aggregate, column_type: str | None) -> str | None:
    """Like `aggregate_error`, but min and max order any type (e.g. the latest date)."""
    if aggregate in ("min", "max"):
        return None
    return aggregate_error(column, aggregate, column_type)


def unknown_column_errors(names: Iterable[str | None], known: dict[str, str]) -> list[str]:
    """One error per distinct unknown column, in order; empty names are skipped."""
    unknown = dict.fromkeys(name for name in names if name and name not in known)
    return [f"Unknown column: {name}." for name in unknown]


def validate_create(config: CreateChartInput, columns: dict[str, str]) -> list[str]:
    content = config.content
    errors = unknown_column_errors(
        [
            content.x_axis.column_x,
            # A count series counts the X column: its column_y is never read.
            *(series.column_y for series in content.series if series.aggregate_y != "count"),
            *sorted(filter_columns(content.filters)),
        ],
        columns,
    )
    for series in content.series:
        if series.aggregate_y == "count":
            continue
        column_type = columns.get(series.column_y)
        if series.aggregate_y is not None:
            if error := aggregate_error(series.column_y, series.aggregate_y, column_type):
                errors.append(error)
        elif column_type is not None and column_type not in NUMERIC_TYPES:
            errors.append(f"The {series.column_y} series must be numeric or aggregated by count.")
    errors.extend(filter_errors(content.filters))
    drawn = drawn_series(content)
    if error := visualization_models.circular_chart_error(
        content.type, len(drawn), drawn[0].aggregate_y
    ):
        errors.append(error)
    return errors


class DataSeries(APIModel):
    type: ChartType
    column_y: str | None = None
    aggregate_y: Aggregate | None = None
    resource_id: str
    column_x_name_override: str | None = None
    filters: GenericFilter | None = None


# The content of a chart handed to cdata, in the shape of the visualizations API.
class ChartContentOutput(APIModel):
    cls: Literal[CHART_CLASS] = Field(CHART_CLASS, alias="class")
    x_axis: XAxis
    y_axis: YAxis | None = None
    series: list[DataSeries] = Field(max_length=MAX_CHART_SERIES)


class ChartOutput(APIModel):
    title: str
    description: str
    content: ChartContentOutput


def drawn_series(content: ChartContentInput) -> list[SeriesInput]:
    """The series of the chart, in order, with only the first of its count series.

    The chart form reads a series as a count when `column_y` is `column_x`: every
    count series is then the same.
    """
    first_count = next((s for s in content.series if s.aggregate_y == "count"), None)
    return [s for s in content.series if s.aggregate_y != "count" or s is first_count]


def to_chart_output(config: CreateChartInput, resource_id: str) -> ChartOutput:
    """Chart of the frontend model; a count series has the X column as `column_y`."""
    content = config.content
    x = content.x_axis.column_x
    return ChartOutput(
        title=config.title,
        description=config.description,
        content=ChartContentOutput(
            x_axis=content.x_axis.model_copy(update={"type": "discrete"})
            if content.type in visualization_models.CIRCULAR_SERIES_TYPES
            else content.x_axis,
            y_axis=content.y_axis or YAxis(),
            series=[
                DataSeries(
                    type=content.type,
                    column_y=x if s.aggregate_y == "count" else s.column_y,
                    aggregate_y=s.aggregate_y,
                    resource_id=resource_id,
                    filters=content.filters,
                )
                for s in drawn_series(content)
            ],
        ),
    )


def _given_only(model: BaseModel, data: dict) -> dict:
    keys = {type(model).model_fields[name].alias or name for name in model.model_fields_set}
    return {key: value for key, value in data.items() if key in keys}


class _Changes(BaseModel):
    """Serialized with the fields it was given only: a field left out stays unchanged."""

    model_config = ConfigDict(serialize_by_alias=True, validate_by_name=True)

    # No return annotation: it would replace the model in the return schema of the tool.
    @model_serializer(mode="wrap")
    def _changes_only(self, handler):
        data = _given_only(self, handler(self))
        for name in self.model_fields_set:
            value = getattr(self, name)
            if isinstance(value, BaseModel) and not isinstance(value, _Changes):
                key = type(self).model_fields[name].alias or name
                data[key] = _given_only(value, data[key])
        return data


class ChartContentChanges(_Changes):
    cls: Literal[CHART_CLASS] = Field(alias="class")
    type: ChartType | None = None
    # Inside the Y axis, an explicit null clears a field without a default.
    y_axis: YAxis | None = None


class ChartChanges(_Changes):
    title: str | None = None
    description: str | None = None
    content: ChartContentChanges


def to_update_output(patch: UpdateChartInput) -> ChartChanges | None:
    """The changed fields as a patch of the visualization, None without any change.

    A null outside the Y axis, or for its unit position, means "leave unchanged": the field
    is left out.
    """
    changes = {
        name: getattr(patch, name)
        for name in ("title", "description")
        if getattr(patch, name) is not None
    }
    content = patch.content or ContentUpdate()
    content_changes = {}
    if content.type is not None:
        content_changes["type"] = content.type
    if content.y_axis is not None:
        given = content.y_axis.model_fields_set
        if content.y_axis.unit_position is None:
            given = given - {"unit_position"}
        if given:
            content_changes["y_axis"] = YAxis(
                **{name: getattr(content.y_axis, name) for name in given}
            )
    if not changes and not content_changes:
        return None
    return ChartChanges(**changes, content=ChartContentChanges(cls=CHART_CLASS, **content_changes))
