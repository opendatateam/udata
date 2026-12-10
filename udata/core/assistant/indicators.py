"""Declarative indicator tool input, validation and conversion to the indicator model."""

import math
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints, model_validator

from udata.core.assistant.charts import (
    StrippedText,
    WithUnit,
    aggregate_error,
    unknown_column_errors,
)
from udata.core.assistant.data_query import (
    Aggregate,
    APIModel,
    GenericFilter,
    filter_columns,
    filter_errors,
)
from udata.core.assistant.tabular import TabularPage
from udata.core.visualizations.models import (
    Indicator,
    indicator_column,
    indicator_column_error,
)

INDICATOR_CLASS = Indicator.__name__


# The `content` of an indicator, as the agent writes it: the resource is the active one.
class IndicatorContentInput(WithUnit):
    column: Annotated[str, StringConstraints(min_length=1)] | None = Field(
        None, description="Column of the aggregate; none for count, which counts the rows"
    )
    aggregate: Aggregate
    filters: GenericFilter | None = None

    @model_validator(mode="after")
    def _count_ignores_the_column(self):
        self.column = indicator_column(self.aggregate, self.column)
        return self


class CreateIndicatorInput(BaseModel):
    title: StrippedText = Field(description="Title of the indicator, not empty")
    description: StrippedText = Field(description="Description of the indicator, not empty")
    content: IndicatorContentInput


def validate_indicator(config: CreateIndicatorInput, columns: dict[str, str]) -> list[str]:
    content = config.content
    errors = unknown_column_errors(
        [content.column, *sorted(filter_columns(content.filters))], columns
    )
    if error := indicator_column_error(content.aggregate, content.column):
        errors.append(error)
    if content.column in columns and (
        error := aggregate_error(content.column, content.aggregate, columns[content.column])
    ):
        errors.append(error)
    errors.extend(filter_errors(content.filters))
    return errors


# The content of an indicator handed to cdata, in the shape of the visualizations API.
class IndicatorContentOutput(WithUnit):
    cls: Literal[INDICATOR_CLASS] = Field(INDICATOR_CLASS, alias="class")
    resource_id: str
    column: str | None = None
    aggregate: Aggregate
    filters: GenericFilter | None = None


class IndicatorOutput(APIModel):
    title: str
    description: str
    content: IndicatorContentOutput


def to_indicator_output(config: CreateIndicatorInput, resource_id: str) -> IndicatorOutput:
    content = config.content
    return IndicatorOutput(
        title=config.title,
        description=config.description,
        content=IndicatorContentOutput(
            resource_id=resource_id,
            column=content.column,
            aggregate=content.aggregate,
            filters=content.filters,
            unit=content.unit,
            unit_position=content.unit_position,
        ),
    )


def _number(value) -> int | float | None:
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return value if math.isfinite(value) else None


def indicator_value(content: IndicatorContentInput, page: TabularPage) -> int | float | None:
    """The value as the viewer reads it: the aggregate of the first row, else the row count."""
    if content.column is None:
        return page.meta.total
    first = page.data[0] if page.data else {}
    return _number(first.get(f"{content.column}__{content.aggregate}"))
