from typing import List, Tuple

from local_secrets import get_secret


def _pairs(name: str) -> List[Tuple[str, str]]:
    """Пары (wd_token, фильтр) из секретов."""
    raw = get_secret(name, []) or []
    pairs: List[Tuple[str, str]] = []
    for item in raw:
        if isinstance(item, (list, tuple)) and len(item) == 2:
            pairs.append((str(item[0]), str(item[1])))
    return pairs


class TokenStorage:
    """
    Хранилище токенов (VK и WellDungeon API).

    В коде значения НЕ хранятся: берутся из переменных окружения или из
    data/secrets.json (файл в .gitignore — в репозиторий не попадает).
    Второй элемент кортежа — фильтр токена. Для баферов это одна или две
    буквы рас (ч, э, о, г, м, д, н); расовые бафы из фильтра доступны токену
    всегда. Перед обычными бафами (удача, атака, защита, зима) голоса
    проверяются у всех токенов. Если права character_info нет, токен работает
    как обычный; если права есть и голосов меньше 5 — доступны только расовые
    бафы. Префикс ``L`` больше не нужен и игнорируется.
    """

    @staticmethod
    def JibrillToken() -> str:
        """VK токен бота (не WD)."""
        return str(get_secret("VK_JIBRILL_TOKEN", "") or "")

    @staticmethod
    def BuffersTokens() -> List[Tuple[str, str]]:
        """Токены для бафов (BlessOfAttack, BlessOfDefense, BlessOfLuck,
        BlessOfEvent, расовые).

        Фильтр — одна или две буквы рас. Расовые бафы из фильтра доступны
        всегда. Перед удачей/атакой/защитой/зимой у всех токенов проверяются
        голоса: если character_info недоступен, токен работает как обычный;
        если голосов меньше 5, доступны только расовые бафы. Префикс L
        игнорируется.
        """
        return _pairs("WD_BUFFERS_TOKENS")

    @staticmethod
    def WarlocksTokens() -> List[str]:
        """Токены для проклятий (CurseOfPain, CurseOfLoot, CurseOfUnluck)."""
        raw = get_secret("WD_WARLOCKS_TOKENS", []) or []
        return [str(token) for token in raw]

    @staticmethod
    def PaladinsTokens() -> List[Tuple[str, str]]:
        """Токены для благословений паладинов (свет, огонь, воскрешение, очищение)."""
        return _pairs("WD_PALADINS_TOKENS")

    @staticmethod
    def AutopostToken() -> str:
        """Токен автопоста (пустая строка/список = выключено)."""
        return str(get_secret("AUTOPOST_TOKEN", "") or "")
