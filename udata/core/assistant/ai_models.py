"""The models offered by the assistant, as configured in `AI_MODELS`."""

from dataclasses import dataclass

from flask import current_app


class UnknownModel(ValueError):
    """The requested model is not one of the configured `AI_MODELS`."""


@dataclass(frozen=True)
class AIModel:
    """An `AI_MODELS` entry, its missing settings defaulted (see docs/adapting-settings.md)."""

    name: str
    label: str
    max_output_tokens: int | None
    reasoning_effort: str | None

    @classmethod
    def from_config(cls, entry: dict) -> "AIModel":
        return cls(
            name=entry["name"],
            label=entry.get("label") or entry["name"],
            max_output_tokens=entry.get("max_output_tokens"),
            reasoning_effort=entry.get("reasoning_effort"),
        )


def find_model(name: str) -> AIModel:
    """Return the `AI_MODELS` entry named `name`."""
    for entry in current_app.config["AI_MODELS"]:
        if entry["name"] == name:
            return AIModel.from_config(entry)
    raise UnknownModel(name)


def default_model() -> AIModel:
    """The first `AI_MODELS` entry."""
    return AIModel.from_config(current_app.config["AI_MODELS"][0])
