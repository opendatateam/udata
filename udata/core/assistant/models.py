from functools import cache
from typing import TYPE_CHECKING

from mongoengine import EmbeddedDocument
from mongoengine.fields import (
    EmbeddedDocumentField,
    IntField,
    ListField,
    MapField,
    ReferenceField,
    StringField,
)
from pydantic import ConfigDict, TypeAdapter

from udata.mongo.datetime_fields import Datetimed
from udata.mongo.document import UDataDocument as Document

if TYPE_CHECKING:
    from pydantic_ai.messages import ModelMessage

__all__ = ("AssistantConversation", "AssistantMessage")


@cache
def message_adapter() -> "TypeAdapter[ModelMessage]":
    """One message, with the settings of pydantic-ai's ModelMessagesTypeAdapter."""
    # Imported here: this module is loaded by every command and worker, and pydantic-ai takes
    # half a second to import.
    from pydantic_ai.messages import ModelMessage

    return TypeAdapter(
        ModelMessage,
        config=ConfigDict(ser_json_bytes="base64", val_json_bytes="base64"),
    )


class AssistantMessage(EmbeddedDocument):
    # JSON text, not a dict: Mongo refuses keys with a dot, as column names may have.
    content = StringField(required=True)


class AssistantConversation(Datetimed, Document):
    """A conversation with the assistant, as the model reads it again on the next turn."""

    # The chat id the client sends: unique per user only.
    chat_id = StringField(required=True)
    user = ReferenceField("User", required=True)
    subject = ReferenceField("Dataset")
    # The `name` of the model that answers: the stored history never mixes two models.
    ai_model = StringField(required=True)
    messages = ListField(EmbeddedDocumentField(AssistantMessage))
    # Only ever changed by add_tokens, so that save() never writes them back.
    input_tokens = IntField(default=0)
    output_tokens = IntField(default=0)
    daily_tokens = MapField(IntField())

    meta = {
        "indexes": [{"fields": ["user", "chat_id"], "unique": True}],
        "auto_create_index_on_save": True,
    }

    def add_tokens(self, input_tokens: int, output_tokens: int, day: str) -> None:
        """Add the tokens of a model request to the totals and to those of `day`, atomically."""
        AssistantConversation.objects(id=self.id).update_one(
            inc__input_tokens=input_tokens,
            inc__output_tokens=output_tokens,
            **{f"inc__daily_tokens__{day}": input_tokens + output_tokens},
        )

    @classmethod
    def tokens_of_the_day(cls, user, day: str) -> int:
        """The tokens of all the conversations of `user` on `day`."""
        conversations = cls.objects(user=user, **{f"daily_tokens__{day}__exists": True})
        return sum(c.daily_tokens.get(day, 0) for c in conversations.only("daily_tokens"))

    def model_messages(self) -> "list[ModelMessage]":
        return [message_adapter().validate_json(stored.content) for stored in self.messages]

    @staticmethod
    def stored_messages(messages: "list[ModelMessage]") -> list[AssistantMessage]:
        return [
            AssistantMessage(content=message_adapter().dump_json(message).decode())
            for message in messages
        ]
