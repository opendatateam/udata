from udata.core.assistant.charts import CreateChartInput
from udata.core.assistant.indicators import CreateIndicatorInput


def make_chart_input(**overrides):
    content = {
        "type": "line",
        "x_axis": {"column_x": "dep", "type": "discrete"},
        "series": [{"column_y": "n_cum_dose1", "aggregate_y": "max"}],
    }
    for key in ("type", "filters", "x_axis", "y_axis", "series"):
        if key in overrides:
            content[key] = overrides.pop(key)
    data = {"title": "Doses", "description": "Doses par département", "content": content}
    data.update(overrides)
    return CreateChartInput(**data)


def make_indicator_input(**overrides):
    content = {"aggregate": "sum", "column": "n_cum_dose1"}
    for key in ("aggregate", "column", "filters", "unit", "unit_position"):
        if key in overrides:
            content[key] = overrides.pop(key)
    data = {"title": "Doses", "description": "Total des doses", "content": content}
    data.update(overrides)
    return CreateIndicatorInput(**data)
