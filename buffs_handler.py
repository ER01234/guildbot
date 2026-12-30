import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Deque, List, Optional, Sequence, Tuple

from chat_cleaner_handler import cleanup_answer
from vkbottle.bot import Message

from base_command_handler import BaseCommandHandler
from token_storage import TokenStorage
from wd_api_client import (
    wd_client,
    WdInsufficientVoicesError,
    WdOnCooldownError,
    WdTargetNotFoundError,
    WdConditionsNotMetError,
    WdInvalidTokenError,
    WdForbiddenScopeError,
)


logger = logging.getLogger(__name__)

# Маппинг букв команд на типы эффектов WellDungeon API
BUFF_LETTER_MAP: dict[str, str] = {
    "у": "BlessOfLuck",
    "а": "BlessOfAttack",
    "з": "BlessOfDefense",
    "я": "BlessOfEvent",
    "ч": "BlessOfHuman",
    "н": "BlessOfUndead",
    "э": "BlessOfElf",
    "д": "BlessOfDemon",
    "о": "BlessOfOrk",
    "г": "BlessOfGoblin",
    "м": "BlessOfGnome",
}

# Имена эффектов для сообщений пользователю
BUFF_RUSSIAN_NAMES: dict[str, str] = {
    "BlessOfLuck": "благословение удачи",
    "BlessOfAttack": "благословение атаки",
    "BlessOfDefense": "благословение защиты",
    "BlessOfEvent": "благословение зимы",
    "BlessOfHuman": "благословение человека",
    "BlessOfUndead": "благословение нежити",
    "BlessOfElf": "благословение эльфа",
    "BlessOfDemon": "благословение демона",
    "BlessOfOrk": "благословение орка",
    "BlessOfGoblin": "благословение гоблина",
    "BlessOfGnome": "благословение гнома",
}

# Короткие имена для финального уведомления (без "благословение ")
BUFF_SHORT_NAMES: dict[str, str] = {
    "BlessOfLuck": "удачи",
    "BlessOfAttack": "атаки",
    "BlessOfDefense": "защиты",
    "BlessOfEvent": "зимы",
    "BlessOfHuman": "человека",
    "BlessOfUndead": "нежити",
    "BlessOfElf": "эльфа",
    "BlessOfDemon": "демона",
    "BlessOfOrk": "орка",
    "BlessOfGoblin": "гоблина",
    "BlessOfGnome": "гнома",
}

# Расовые благословения и их буквы в фильтре токена
RACE_EFFECTS: frozenset[str] = frozenset({
    "BlessOfHuman",
    "BlessOfElf",
    "BlessOfOrk",
    "BlessOfGoblin",
    "BlessOfGnome",
    "BlessOfDemon",
    "BlessOfUndead",
})
RACE_EFFECT_TO_LETTER: dict[str, str] = {
    effect: letter
    for letter, effect in BUFF_LETTER_MAP.items()
    if effect in RACE_EFFECTS
}
RACE_LETTERS: frozenset[str] = frozenset(RACE_EFFECT_TO_LETTER.values())

# Обычные благословения (не расовые): удача, атака, защита, ивентовая зима.
# Для лимитированных токенов доступны только при голосах > VOICE_THRESHOLD.
GENERIC_EFFECTS: frozenset[str] = frozenset({
    "BlessOfLuck",
    "BlessOfAttack",
    "BlessOfDefense",
    "BlessOfEvent",
})

COOLDOWN_SECONDS = 60          # 1 минута между использованиями одного токена
VOICE_THRESHOLD = 5            # больше этого числа голосов — можно обычные (не расовые) бафы
# ON_COOLDOWN от сервера может прийти и после локального кд: игровые таймеры
# расходятся, а у благословений апостола кд может быть длиннее минуты. Столько
# раз пробуем дождаться бафера, прежде чем сказать, что его кд не закончился.
MAX_ON_COOLDOWN_RETRIES = 20

REASON_NO_RACE = "нет бафера с нужной расой"
REASON_NO_GENERIC = "нет подходящего бафера"
REASON_NO_TOKENS = "нет баферов"
REASON_COOLDOWN = "не дождались кулдауна бафера"
REASON_VOICES = "у бафера недостаточно голосов"
REASON_FORBIDDEN = "у бафера нет прав на социальные эффекты"
REASON_INVALID = "недействительный токен бафера"
REASON_API_ERROR = "ошибка API"
REASON_CONDITIONS = "не выполнены условия"
REASON_TARGET = "цель не найдена в игре"
REASON_UNSUPPORTED = "эффект не поддерживается"


@dataclass
class BufferToken:
    """Токен бафера и ограничения из секрета."""
    token: str
    limited: bool               # L — перед обычными бафами проверяются голоса токена
    races: frozenset[str]       # буквы рас, бафы которых доступны токену всегда
    last_used: Optional[float] = None


@dataclass
class BuffOrder:
    """Один заказ пользователя и результат его выполнения."""
    player_id: int
    effect_types: List[str]
    message: Message
    applied: List[str] = field(default_factory=list)
    # Причина (или несколько причин от разных баферов) для каждого эффекта.
    failures: List[Tuple[str, Tuple[str, ...]]] = field(default_factory=list)
    target_not_found: bool = False


@dataclass
class EffectOutcome:
    """Итог попытки применить один эффект заказа."""
    success: bool
    reasons: Tuple[str, ...] = ()
    target_not_found: bool = False

    @property
    def reason(self) -> Optional[str]:
        return self.reasons[0] if self.reasons else None


def parse_buffer_filter(raw: str) -> Tuple[bool, frozenset[str]]:
    """Разобрать фильтр токена из секретов.

    Формат: ``Lр``, где ``L`` (необязательный префикс) означает, что токен
    лимитирован: его голоса проверяются перед обычными бафами. ``р`` — одна
    или две буквы рас (ч, э, о, г, м, д, н): эти расовые бафы доступны токену
    всегда. Регистр букв не важен. Старый формат с буквами бафов
    поддерживается: из него тоже извлекаются только буквы рас.
    """
    text = (raw or "").strip().lower()
    limited = False
    if text and text[0] in ("l", "л"):
        limited = True
        text = text[1:]

    races = frozenset(ch for ch in text if ch in RACE_LETTERS)
    if len(races) > 2:
        logger.warning("В фильтре токена указано больше двух рас: %s", races)
    return limited, races


class BuffApplyResult(Enum):
    """Результат попытки применения одного эффекта одним токеном."""
    SUCCESS = "success"
    INSUFFICIENT_VOICES = "insufficient_voices"
    ON_COOLDOWN = "on_cooldown"
    TARGET_NOT_FOUND = "target_not_found"
    CONDITIONS_NOT_MET = "conditions_not_met"
    FORBIDDEN_SCOPE = "forbidden_scope"
    INVALID_TOKEN = "invalid_token"
    ERROR = "error"


class BuffsHandler(BaseCommandHandler):
    """
    Обработчик команд бафов.

    Заказы выполняются по очереди (FIFO). Внутри заказа эффекты идут в
    порядке, указанном пользователем. Если подходящий бафер занят, очередь
    ждёт его кд; если бафера с нужной расой нет вообще — заказ завершается
    с понятным сообщением, а остальные эффекты всё равно пытаемся применить.
    """

    def __init__(
        self,
        tokens: Optional[Sequence[Tuple[str, str]]] = None,
        api=None,
        clock: Callable[[], float] = time.monotonic,
        sleep=None,
        cleanup=None,
    ):
        raw = TokenStorage.BuffersTokens() if tokens is None else tokens
        self._tokens: List[BufferToken] = []
        for token, raw_filter in raw:
            limited, races = parse_buffer_filter(raw_filter)
            self._tokens.append(BufferToken(token, limited, races))

        self._api = api or wd_client
        self._clock = clock
        self._sleep = sleep or asyncio.sleep
        self._cleanup = cleanup or cleanup_answer

        # Текущий заказ остаётся в начале очереди, пока не обработан. Это
        # нужно, чтобы учитывать его оставшиеся расовые бафы при выборе
        # токена для обычного бафа.
        self._orders: Deque[BuffOrder] = deque()
        self._queue_event = asyncio.Event()
        self._queue_lock = asyncio.Lock()
        self._processor_task: Optional[asyncio.Task] = None

    async def _get_player_id(self, message: Message) -> int:
        reply = getattr(message, "reply_message", None)
        if reply and reply.from_id:
            return reply.from_id
        fwd = getattr(message, "fwd_messages", None)
        if fwd and len(fwd) > 0 and fwd[0].from_id:
            return fwd[0].from_id
        return message.from_id

    async def _apply_single_buff(
        self, effect_type: str, player_id: int, token: str
    ) -> BuffApplyResult:
        try:
            await self._api.apply_social_effect(
                token=token,
                player_id=player_id,
                effect_type=effect_type,
            )
        except WdInsufficientVoicesError as e:
            logger.warning(
                "WD INSUFFICIENT_VOICES: effect=%s player=%s token=%s…: %s",
                effect_type, player_id, token[:12], e.message,
            )
            return BuffApplyResult.INSUFFICIENT_VOICES
        except WdOnCooldownError as e:
            logger.debug(
                "WD ON_COOLDOWN: effect=%s player=%s token=%s…: %s",
                effect_type, player_id, token[:12], e.message,
            )
            return BuffApplyResult.ON_COOLDOWN
        except WdTargetNotFoundError:
            logger.warning("WD TARGET_NOT_FOUND: effect=%s player=%s", effect_type, player_id)
            return BuffApplyResult.TARGET_NOT_FOUND
        except WdConditionsNotMetError as e:
            logger.info(
                "WD CONDITIONS_NOT_MET: effect=%s player=%s token=%s…: %s",
                effect_type, player_id, token[:12], e.message,
            )
            return BuffApplyResult.CONDITIONS_NOT_MET
        except WdForbiddenScopeError:
            logger.warning("Token %s has no social_effects scope", token[:20])
            return BuffApplyResult.FORBIDDEN_SCOPE
        except WdInvalidTokenError:
            logger.warning("Invalid WD token: %s", token[:20])
            return BuffApplyResult.INVALID_TOKEN
        except Exception as e:
            logger.exception("Unexpected error applying buff %s: %s", effect_type, e)
            return BuffApplyResult.ERROR

        return BuffApplyResult.SUCCESS

    async def _get_voices(
        self, token: BufferToken, mark_limited: bool = True
    ) -> Optional[int]:
        """Получить текущее число голосов бафера через GetCharacterInfo."""
        try:
            data = await self._api.get_character_info(token.token)
        except WdForbiddenScopeError:
            if mark_limited:
                logger.warning(
                    "Token %s has no character_info scope; using it as limited",
                    token.token[:20],
                )
                token.limited = True
            else:
                logger.warning(
                    "Token %s has no character_info scope; cannot check voices",
                    token.token[:20],
                )
            return None
        except WdInvalidTokenError:
            logger.warning("Invalid WD token: %s", token.token[:20])
            return None
        except Exception as e:
            logger.exception(
                "Unexpected error getting character info for %s: %s",
                token.token[:20], e,
            )
            return None

        info = data.get("info")
        if not isinstance(info, dict):
            logger.warning("GetCharacterInfo returned no info for %s", token.token[:20])
            return None
        try:
            return int(info.get("voices"))
        except (TypeError, ValueError):
            logger.warning("GetCharacterInfo returned no voices for %s", token.token[:20])
            return None

    def _is_allowed_race(self, token: BufferToken, effect_type: str) -> bool:
        """Можно ли токену наложить этот расовый баф."""
        letter = RACE_EFFECT_TO_LETTER.get(effect_type)
        return letter is not None and letter in token.races

    async def _can_apply_generic(self, token: BufferToken) -> bool:
        """Доступен ли токену обычный баф (с учётом лимитированного режима)."""
        if not token.limited:
            return True
        voices = await self._get_voices(token)
        allowed = voices is not None and voices > VOICE_THRESHOLD
        logger.info(
            "Лимитированный бафер %s…: voices=%s, для обычного бафа нужно >%s -> %s",
            token.token[:12], voices, VOICE_THRESHOLD,
            "доступен" if allowed else "только расовые бафы",
        )
        return allowed

    def _pending_race_letters(
        self, order: BuffOrder, future_effects: Sequence[str]
    ) -> frozenset[str]:
        """Расы, бафы которых ещё предстоит применить в текущем и следующих заказах."""
        letters: set[str] = set()
        for effect_type in future_effects:
            letter = RACE_EFFECT_TO_LETTER.get(effect_type)
            if letter:
                letters.add(letter)

        for queued in list(self._orders):
            if queued is order:
                continue
            for effect_type in queued.effect_types:
                letter = RACE_EFFECT_TO_LETTER.get(effect_type)
                if letter:
                    letters.add(letter)
        return frozenset(letters)

    def _sole_race_tokens(self, race_letters: frozenset[str]) -> frozenset[str]:
        """Токены, которые являются единственным бафером для нужной расы.

        Такой токен нельзя тратить на обычный баф, пока расовый заказ ещё в
        очереди: иначе расовый баф будет ждать лишний кд или останется без
        бафера. Если у расы есть несколько токенов, резервировать все смысла
        нет — очередь сама дождётся свободного.
        """
        protected: set[str] = set()
        for letter in race_letters:
            providers = [t.token for t in self._tokens if letter in t.races]
            if len(providers) == 1:
                protected.add(providers[0])
        return frozenset(protected)

    async def _select_candidates(
        self, effect_type: str
    ) -> Tuple[List[BufferToken], Optional[str]]:
        """Подобрать подходящие токены для эффекта."""
        if not self._tokens:
            return [], REASON_NO_TOKENS

        if effect_type in RACE_EFFECTS:
            candidates = [
                t for t in self._tokens
                if self._is_allowed_race(t, effect_type)
            ]
            if not candidates:
                return [], REASON_NO_RACE
            return candidates, None

        if effect_type not in GENERIC_EFFECTS:
            return [], REASON_UNSUPPORTED

        candidates = []
        for token in self._tokens:
            if await self._can_apply_generic(token):
                candidates.append(token)

        if not candidates:
            return [], REASON_NO_GENERIC
        return candidates, None

    def _candidates_with_reservation(
        self,
        effect_type: str,
        order: BuffOrder,
        future_effects: Sequence[str],
        candidates: Sequence[BufferToken],
        unavailable: set[str],
    ) -> List[BufferToken]:
        """Убрать уже отработавшие токены и защитить баферы нужных рас.

        Резерв пересчитывается перед каждой попыткой: пока заказ ждёт кд,
        может прийти следующий заказ с расовым бафом, и единственного
        бафера этой расы уже нельзя тратить на обычный баф.
        """
        available = [t for t in candidates if t.token not in unavailable]
        if effect_type not in GENERIC_EFFECTS:
            return available

        race_letters = self._pending_race_letters(order, future_effects)
        protected = self._sole_race_tokens(race_letters)
        safe_candidates = [t for t in available if t.token not in protected]
        # Если другого подходящего токена нет, лучше применить обычный баф
        # первым, чем оставить заказ без него; расовый всё равно дождётся кд.
        return safe_candidates or available

    def _mark_token_used(self, token: BufferToken) -> None:
        """Обновить время использования токена после успешного применения."""
        token.last_used = self._clock()

    @staticmethod
    def _token_is_ready(token: BufferToken, now: float) -> bool:
        """Готов ли токен к использованию (ещё не использовался или кд прошёл)."""
        return token.last_used is None or now - token.last_used >= COOLDOWN_SECONDS

    async def _apply_effect_with_retry(
        self,
        effect_type: str,
        order: BuffOrder,
        future_effects: Sequence[str],
    ) -> EffectOutcome:
        """Применить один эффект, дожидаясь подходящего бафера и его кд."""
        candidates, reason = await self._select_candidates(effect_type)
        if not candidates:
            return EffectOutcome(False, (reason,) if reason else ())

        unavailable: set[str] = set()
        cooldown_attempts: dict[str, int] = {}
        # Несколько баферов могут вернуть разные причины. Нельзя оставлять
        # только последнюю: тогда ошибка одного токена маскирует настоящую
        # причину отказа другого (например, «условия» у бафера с голосами).
        failure_reasons: List[str] = []
        default_reason = (
            REASON_NO_RACE if effect_type in RACE_EFFECTS else REASON_NO_GENERIC
        )

        def remember(reason_text: str) -> None:
            if reason_text not in failure_reasons:
                failure_reasons.append(reason_text)

        while True:
            usable = self._candidates_with_reservation(
                effect_type, order, future_effects, candidates, unavailable
            )
            if not usable:
                return EffectOutcome(False, tuple(failure_reasons) or (default_reason,))

            now = self._clock()
            ready = [
                t for t in usable
                if self._token_is_ready(t, now)
            ]

            for token in ready:
                # Пока шёл предыдущий запрос к API, в очередь мог попасть
                # расовый заказ. Перед следующим вызовом резерв пересчитываем.
                still_usable = self._candidates_with_reservation(
                    effect_type, order, future_effects, candidates, unavailable
                )
                if token not in still_usable:
                    continue

                result = await self._apply_single_buff(
                    effect_type, order.player_id, token.token
                )

                if result is BuffApplyResult.SUCCESS:
                    self._mark_token_used(token)
                    logger.info(
                        "Баф %s применён игроку %s бафером %s… (limited=%s)",
                        effect_type, order.player_id, token.token[:12],
                        token.limited,
                    )
                    return EffectOutcome(True)

                if result is BuffApplyResult.ON_COOLDOWN:
                    # Это кулдаун бафера, а не отказ: даём ему ещё один
                    # интервал. Если сервер не отпускает слишком долго —
                    # отказываемся от этого токена, чтобы не держать очередь.
                    attempts = cooldown_attempts.get(token.token, 0) + 1
                    cooldown_attempts[token.token] = attempts
                    token.last_used = self._clock()
                    if attempts > MAX_ON_COOLDOWN_RETRIES:
                        unavailable.add(token.token)
                        remember(REASON_COOLDOWN)
                    continue

                if result is BuffApplyResult.TARGET_NOT_FOUND:
                    return EffectOutcome(
                        False, (REASON_TARGET,), target_not_found=True
                    )

                if result is BuffApplyResult.CONDITIONS_NOT_MET:
                    # Условия могут зависеть от конкретного бафера (класс,
                    # уровень), поэтому пробуем остальные подходящие токены.
                    unavailable.add(token.token)
                    remember(REASON_CONDITIONS)
                    continue

                if result is BuffApplyResult.INSUFFICIENT_VOICES:
                    unavailable.add(token.token)
                    remember(REASON_VOICES)
                    # Для разбора жалоб «голоса точно есть» фиксируем, что
                    # реально вернул GetCharacterInfo для этого же токена.
                    # mark_limited=False, чтобы диагностика не меняла режим
                    # обычного токена.
                    voices = await self._get_voices(token, mark_limited=False)
                    logger.warning(
                        "Бафер %s… после INSUFFICIENT_VOICES: effect=%s "
                        "player=%s, GetCharacterInfo.voices=%s, limited=%s, races=%s",
                        token.token[:12], effect_type, order.player_id,
                        voices, token.limited, sorted(token.races),
                    )
                    continue

                if result is BuffApplyResult.FORBIDDEN_SCOPE:
                    unavailable.add(token.token)
                    remember(REASON_FORBIDDEN)
                    continue

                if result is BuffApplyResult.INVALID_TOKEN:
                    unavailable.add(token.token)
                    remember(REASON_INVALID)
                    continue

                # WdInternalError и прочие неожиданные ошибки этого токена.
                unavailable.add(token.token)
                remember(REASON_API_ERROR)

            remaining = self._candidates_with_reservation(
                effect_type, order, future_effects, candidates, unavailable
            )
            if not remaining:
                return EffectOutcome(False, tuple(failure_reasons) or (default_reason,))

            now = self._clock()
            earliest = min(
                remaining,
                key=lambda t: t.last_used if t.last_used is not None else now,
            )
            if earliest.last_used is None:
                # Такой токен должен был попасть в ready; защищаемся от
                # бесконечного цикла из-за неожиданного состояния.
                await self._sleep(0.01)
                continue

            wait = COOLDOWN_SECONDS - (now - earliest.last_used)
            if wait > 0:
                reserve_note = ""
                if effect_type in GENERIC_EFFECTS:
                    pending_races = self._pending_race_letters(
                        order, future_effects
                    )
                    protected = self._sole_race_tokens(pending_races)
                    reserved = [
                        t for t in candidates
                        if t.token in protected and t.token not in unavailable
                    ]
                    if reserved:
                        reserve_note = (
                            f"; для расовых заказов {sorted(pending_races)} "
                            f"резервируются баферы: "
                            f"{', '.join(t.token[:12] + '…' for t in reserved)}"
                        )
                logger.info(
                    "Ждём кд бафера %s… для %s игрока %s: %.0f с%s",
                    earliest.token[:12], effect_type, order.player_id,
                    wait, reserve_note,
                )
                await self._sleep(wait)
            else:
                # Защита от очень маленькой разницы часов: не крутим цикл
                # без передачи управления event loop.
                await self._sleep(0.01)

    async def _process_order(self, order: BuffOrder) -> None:
        remaining = list(order.effect_types)

        while remaining:
            effect_type = remaining[0]
            future_effects = remaining[1:]
            outcome = await self._apply_effect_with_retry(
                effect_type, order, future_effects
            )
            remaining.pop(0)

            if outcome.success:
                order.applied.append(effect_type)
                continue

            order.failures.append(
                (effect_type, outcome.reasons or (REASON_API_ERROR,))
            )
            if outcome.target_not_found:
                order.target_not_found = True
                break

        await self._send_order_result(order)

    @staticmethod
    def _format_order_result(order: BuffOrder) -> str:
        applied = [BUFF_SHORT_NAMES.get(e, e) for e in order.applied]
        # Группируем эффекты с одинаковым набором причин. Если у бафера с
        # голосами были «условия», а у другого — «нет голосов», покажем обе
        # причины, а не только последнюю.
        by_reasons: dict[Tuple[str, ...], List[str]] = {}
        for effect_type, reasons in order.failures:
            by_reasons.setdefault(tuple(reasons), []).append(
                BUFF_SHORT_NAMES.get(effect_type, effect_type)
            )

        failed_parts = [
            f"{', '.join(names)} — {', '.join(reasons)}"
            for reasons, names in by_reasons.items()
        ]

        if applied and failed_parts:
            return (
                f"Благословения применены: {', '.join(applied)}. "
                f"Не удалось применить: {'; '.join(failed_parts)}"
            )
        if applied:
            return f"Благословения применены: {', '.join(applied)}"
        if failed_parts:
            return f"Не удалось применить: {'; '.join(failed_parts)}"
        return "Не удалось применить бафы"

    async def _send_order_result(self, order: BuffOrder) -> None:
        await self._cleanup(order.message, self._format_order_result(order))

    async def _queue_processor(self) -> None:
        while True:
            order: Optional[BuffOrder] = None
            async with self._queue_lock:
                if self._orders:
                    order = self._orders[0]
                else:
                    self._queue_event.clear()

            if order is None:
                await self._queue_event.wait()
                continue

            try:
                await self._process_order(order)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Ошибка обработки заказа бафов")
                try:
                    await self._cleanup(
                        order.message,
                        "Не удалось обработать заказ бафов — попробуйте позже",
                    )
                except Exception:
                    logger.exception("Не удалось отправить сообщение об ошибке бафов")
            finally:
                async with self._queue_lock:
                    if self._orders and self._orders[0] is order:
                        self._orders.popleft()
                    if not self._orders:
                        self._queue_event.clear()

    def _ensure_processor_running(self) -> None:
        if self._processor_task is None or self._processor_task.done():
            self._processor_task = asyncio.create_task(self._queue_processor())

    async def handle(self, message: Message) -> Optional[str]:
        text = message.text or ""
        if not text or not text.startswith("/баф "):
            return None

        parts = text.split()
        if len(parts) < 2 or not parts[1]:
            await self._cleanup(message, "Укажите буквы эффектов")
            return None

        letters_arg = parts[1].lower()
        invalid_letters = [
            ch for ch in letters_arg if ch not in BUFF_LETTER_MAP
        ]
        if invalid_letters:
            valid_chars = ", ".join(BUFF_LETTER_MAP.keys())
            await self._cleanup(message,
                f"Недопустимые буквы: {', '.join(invalid_letters)}. "
                f"Допустимые: {valid_chars}"
            )
            return None

        order = BuffOrder(
            player_id=await self._get_player_id(message),
            effect_types=[BUFF_LETTER_MAP[ch] for ch in letters_arg],
            message=message,
        )

        # Сначала ставим заказ в очередь, и только потом отвечаем в VK:
        # медленный ответ VK не должен менять порядок заказов или терять
        # заказ, если отправка подтверждения не удалась.
        async with self._queue_lock:
            self._orders.append(order)
            self._queue_event.set()
        self._ensure_processor_running()

        try:
            await self._cleanup(message, "Эффекты добавлены в очередь")
        except Exception:
            logger.exception("Не удалось отправить подтверждение добавления бафов")

        return None
