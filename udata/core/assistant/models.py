from mongoengine import EmbeddedDocument
from mongoengine.fields import (
    EmbeddedDocumentField,
    IntField,
    ListField,
    ReferenceField,
    StringField,
)
from pydantic import ConfigDict, TypeAdapter
from pydantic_ai.messages import ModelMessage

from udata.mongo.datetime_fields import Datetimed
from udata.mongo.document import UDataDocument as Document

__all__ = ("AssistantConversation", "AssistantMessage", "DailyTokens")

# One message, with the settings of pydantic-ai's ModelMessagesTypeAdapter.
MESSAGE_ADAPTER = TypeAdapter(
    ModelMessage,
    config=ConfigDict(defer_build=True, ser_json_bytes="base64", val_json_bytes="base64"),
)


class AssistantMessage(EmbeddedDocument):
    # JSON text, not a dict: Mongo refuses keys with a dot, as column names may have.
    content = StringField(required=True)


class DailyTokens(EmbeddedDocument):
    day = StringField(required=True)
    tokens = IntField(required=True)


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
    daily_tokens = ListField(EmbeddedDocumentField(DailyTokens))

    meta = {
        "indexes": [{"fields": ["user", "chat_id"], "unique": True}, ("user", "daily_tokens.day")],
        "auto_create_index_on_save": True,
    }

    def add_tokens(self, input_tokens: int, output_tokens: int, day: str) -> None:
        """Add the tokens of a model request to the totals and to those of `day`, atomically."""
        tokens = input_tokens + output_tokens
        totals = {"inc__input_tokens": input_tokens, "inc__output_tokens": output_tokens}
        in_database = AssistantConversation.objects(id=self.id)
        if in_database(daily_tokens__day=day).update_one(
            inc__daily_tokens__S__tokens=tokens, **totals
        ):
            return
        new_day = DailyTokens(day=day, tokens=tokens)
        if in_database(daily_tokens__day__ne=day).update_one(push__daily_tokens=new_day, **totals):
            return
        # Another request pushed the entry of the day in between.
        in_database(daily_tokens__day=day).update_one(inc__daily_tokens__S__tokens=tokens, **totals)

    @classmethod
    def tokens_of_the_day(cls, user, day: str) -> int:
        """The tokens of all the conversations of `user` on `day`."""
        conversations = cls.objects(user=user, daily_tokens__day=day).only("daily_tokens")
        return sum(
            daily.tokens
            for conversation in conversations
            for daily in conversation.daily_tokens
            if daily.day == day
        )

    def model_messages(self) -> list[ModelMessage]:
        return [MESSAGE_ADAPTER.validate_json(stored.content) for stored in self.messages]

    @staticmethod
    def stored_messages(messages: list[ModelMessage]) -> list[AssistantMessage]:
        return [
            AssistantMessage(content=MESSAGE_ADAPTER.dump_json(message).decode())
            for message in messages
        ]
