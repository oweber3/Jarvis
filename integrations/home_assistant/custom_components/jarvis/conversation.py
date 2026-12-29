"""Jarvis as the conversation agent of an Assist pipeline."""
from __future__ import annotations

from typing import Literal

from homeassistant.components import conversation
from homeassistant.const import MATCH_ALL
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import JarvisConfigEntry
from .client import JarvisError
from .entity import JarvisEntity


async def async_setup_entry(hass: HomeAssistant, entry: JarvisConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    """Add the conversation agent."""
    async_add_entities([JarvisConversation(entry)])


class JarvisConversation(JarvisEntity, conversation.ConversationEntity):
    """Sends each request to Jarvis, which keeps the thread of a conversation itself."""

    _attr_name = None

    def __init__(self, entry: JarvisConfigEntry) -> None:
        super().__init__(entry, "conversation")

    @property
    def supported_languages(self) -> list[str] | Literal["*"]:
        """Jarvis answers in the language it is spoken to in."""
        return MATCH_ALL

    async def _async_handle_message(self, user_input: conversation.ConversationInput,
                                    chat_log: conversation.ChatLog) -> conversation.ConversationResult:
        """Jarvis's reply, or the reason there is none, spoken like a reply."""
        try:
            reply = await self.client.converse(user_input.text, chat_log.conversation_id)
        except JarvisError as err:
            reply = self.failed(err)
        chat_log.async_add_assistant_content_without_tools(
            conversation.AssistantContent(agent_id=user_input.agent_id, content=reply))
        return conversation.async_get_result_from_chat_log(user_input, chat_log)
