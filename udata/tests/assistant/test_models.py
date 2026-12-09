import threading

from pydantic_ai.messages import ModelRequest

from udata.core.assistant import models
from udata.core.assistant.models import AssistantConversation, DailyTokens
from udata.core.user.factories import UserFactory
from udata.tests.api import PytestOnlyDBTestCase

TODAY = "2026-12-09"
YESTERDAY = "2026-12-08"


def conversation(user=None, chat_id="chat"):
    return AssistantConversation(user=user or UserFactory(), chat_id=chat_id, ai_model="m").save()


class AssistantConversationTokensTest(PytestOnlyDBTestCase):
    def test_add_tokens_adds_to_the_totals_and_to_the_day(self):
        stored = conversation()
        stored.add_tokens(100, 20, TODAY)
        stored.add_tokens(30, 5, TODAY)
        stored.add_tokens(1, 1, YESTERDAY)
        stored.reload()
        assert (stored.input_tokens, stored.output_tokens) == (131, 26)
        assert {d.day: d.tokens for d in stored.daily_tokens} == {TODAY: 155, YESTERDAY: 2}

    def test_concurrent_additions_are_all_counted(self):
        stored = conversation()
        start = threading.Barrier(8)

        def add():
            start.wait()
            AssistantConversation.objects.get(id=stored.id).add_tokens(10, 1, TODAY)

        threads = [threading.Thread(target=add) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        stored.reload()
        assert (stored.input_tokens, stored.output_tokens) == (80, 8)
        assert [(d.day, d.tokens) for d in stored.daily_tokens] == [(TODAY, 88)]

    def test_an_addition_racing_for_the_first_entry_of_the_day_is_counted(self, mocker):
        stored = conversation()

        def pushed_by_another_request(**kwargs):
            AssistantConversation.objects(id=stored.id).update_one(
                push__daily_tokens=DailyTokens(day=TODAY, tokens=7), inc__input_tokens=7
            )
            return DailyTokens(**kwargs)

        mocker.patch.object(models, "DailyTokens", side_effect=pushed_by_another_request)
        stored.add_tokens(10, 1, TODAY)
        stored.reload()
        assert (stored.input_tokens, stored.output_tokens) == (17, 1)
        assert [(d.day, d.tokens) for d in stored.daily_tokens] == [(TODAY, 18)]

    def test_saving_the_conversation_keeps_the_tokens_added_since_it_was_loaded(self):
        stored = conversation()
        loaded = AssistantConversation.objects.get(id=stored.id)
        stored.add_tokens(100, 20, TODAY)
        loaded.messages = AssistantConversation.stored_messages(
            [ModelRequest.user_text_prompt("Q")]
        )
        loaded.save()
        stored.reload()
        assert len(stored.messages) == 1
        assert (stored.input_tokens, stored.output_tokens) == (100, 20)
        assert [(d.day, d.tokens) for d in stored.daily_tokens] == [(TODAY, 120)]

    def test_tokens_of_the_day_sum_the_user_conversations_of_that_day_only(self):
        user = UserFactory()
        conversation(user, "a").add_tokens(100, 20, TODAY)
        both_days = conversation(user, "b")
        both_days.add_tokens(10, 2, TODAY)
        both_days.add_tokens(1000, 1000, YESTERDAY)
        conversation(user, "c").add_tokens(1000, 1000, YESTERDAY)
        conversation(chat_id="a").add_tokens(1000, 1000, TODAY)
        assert AssistantConversation.tokens_of_the_day(user, TODAY) == 132

    def test_tokens_of_the_day_are_zero_without_conversation(self):
        assert AssistantConversation.tokens_of_the_day(UserFactory(), TODAY) == 0
