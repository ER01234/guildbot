import asyncio
from dataclasses import dataclass
from typing import Generic, TypeVar

from vkbottle import API

TokenT = TypeVar("TokenT")


@dataclass
class TokenState(Generic[TokenT]):
    """Состояние токена: сам токен + флаг использования."""
    token: TokenT
    used: bool = False


def _normalize_title(title: str) -> str:
    """Нормализация названия беседы: регистр и пробелы не важны («TheEmpty» == «The Empty»)."""
    return "".join((title or "").lower().split())


async def resolve_peer_id(api: API, title: str) -> int:
    """
    Найти peer_id чата по названию.

    Сравнение нечувствительно к регистру и пробелам. Сначала ищем точное
    совпадение названия, затем — вхождение подстроки (например, «The Empty | Гильдия»).
    """
    await asyncio.sleep(1)
    conversations = await api.messages.get_conversations(count=200)

    needle = _normalize_title(title)
    if not needle:
        return 0

    partial_match = 0
    for item in conversations.items:
        conversation = item.conversation
        chat_settings = conversation.chat_settings
        if not chat_settings or not chat_settings.title:
            continue

        normalized = _normalize_title(chat_settings.title)
        if normalized == needle:
            return conversation.peer.id
        if not partial_match and needle in normalized:
            partial_match = conversation.peer.id

    return partial_match

