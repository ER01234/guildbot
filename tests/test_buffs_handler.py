import asyncio
import sys
import types
import unittest
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


# В окружении тестов может не быть vkbottle/aiohttp. Ставим минимальные
# заглушки только для отсутствующих зависимостей, чтобы импортировать
# настоящий buffs_handler и тестировать его логику без сети.
try:
    import vkbottle  # noqa: F401
except ModuleNotFoundError:
    vkbottle = types.ModuleType("vkbottle")

    class VKAPIError(Exception):
        pass

    vkbottle.VKAPIError = VKAPIError
    sys.modules["vkbottle"] = vkbottle

    vkbottle_bot = types.ModuleType("vkbottle.bot")

    class Message:
        pass

    vkbottle_bot.Message = Message
    sys.modules["vkbottle.bot"] = vkbottle_bot
    vkbottle.bot = vkbottle_bot

try:
    import wd_api_client  # noqa: F401
except ModuleNotFoundError:
    wd_api_client = types.ModuleType("wd_api_client")

    class WdApiError(Exception):
        def __init__(self, code: str = "TEST", message: str = "test"):
            self.code = code
            self.message = message
            super().__init__(f"[{code}] {message}")

    class WdInsufficientVoicesError(WdApiError):
        pass

    class WdOnCooldownError(WdApiError):
        pass

    class WdTargetNotFoundError(WdApiError):
        pass

    class WdConditionsNotMetError(WdApiError):
        pass

    class WdForbiddenScopeError(WdApiError):
        pass

    class WdInvalidTokenError(WdApiError):
        pass

    wd_api_client.WdApiError = WdApiError
    wd_api_client.wd_client = None
    wd_api_client.WdInsufficientVoicesError = WdInsufficientVoicesError
    wd_api_client.WdOnCooldownError = WdOnCooldownError
    wd_api_client.WdTargetNotFoundError = WdTargetNotFoundError
    wd_api_client.WdConditionsNotMetError = WdConditionsNotMetError
    wd_api_client.WdForbiddenScopeError = WdForbiddenScopeError
    wd_api_client.WdInvalidTokenError = WdInvalidTokenError
    sys.modules["wd_api_client"] = wd_api_client


import buffs_handler as bh  # noqa: E402


LUCK = bh.BUFF_LETTER_MAP["у"]
ATTACK = bh.BUFF_LETTER_MAP["а"]
DEFENSE = bh.BUFF_LETTER_MAP["з"]
ELF = bh.BUFF_LETTER_MAP["э"]
HUMAN = bh.BUFF_LETTER_MAP["ч"]
WINTER = bh.BUFF_LETTER_MAP["я"]


class FakeClock:
    """Часы, которые двигаются только при вызове sleep бафов."""

    def __init__(self):
        self.value = 0.0
        self.pause_next_sleep = False
        self.sleep_started = asyncio.Event()
        self.release_sleep = asyncio.Event()
        self._sleep_paused = False

    def __call__(self) -> float:
        return self.value

    async def sleep(self, delay: float) -> None:
        if self.pause_next_sleep and not self._sleep_paused:
            self._sleep_paused = True
            self.sleep_started.set()
            await self.release_sleep.wait()
        self.value += max(delay, 0.0)
        await asyncio.sleep(0)


class Notifier:
    def __init__(self):
        self.calls: List[Tuple[FakeMessage, str]] = []

    async def __call__(self, message, text: str) -> None:
        self.calls.append((message, text))

    @property
    def texts(self) -> List[str]:
        return [text for _, text in self.calls]


@dataclass
class FakeMessage:
    text: str
    from_id: int = 100
    reply_message: object = None
    fwd_messages: List[object] = field(default_factory=list)


class FakeApi:
    """Управляемый API: локальный кд, голоса и заданные ошибки."""

    def __init__(
        self,
        clock: FakeClock,
        cooldown_seconds: float = 60.0,
        token_cooldowns: Optional[Dict[str, float]] = None,
    ):
        self.clock = clock
        self.cooldown_seconds = cooldown_seconds
        self.token_cooldowns = token_cooldowns or {}
        self.available_at: Dict[str, float] = {}
        self.calls: List[Tuple[float, str, int, str]] = []
        self.applied: List[Tuple[float, str, int, str]] = []
        self.info_calls: List[str] = []
        self.voices: Dict[str, object] = {}
        self.fail_always: Dict[Tuple[str, str], Exception] = {}
        self.fail_once: Dict[Tuple[str, str], Exception] = {}
        self.block_first_call = False
        self.first_call_started = asyncio.Event()
        self.release_first_call = asyncio.Event()
        self._first_call_was_blocked = False

    async def get_character_info(self, token: str) -> dict:
        self.info_calls.append(token)
        value = self.voices.get(token, 6)
        if isinstance(value, Exception):
            raise value
        if isinstance(value, dict):
            return value
        return {"result": 1, "info": {"voices": value}}

    async def apply_social_effect(
        self, token: str, player_id: int, effect_type: str
    ) -> dict:
        now = self.clock()
        self.calls.append((now, token, player_id, effect_type))

        if self.block_first_call and not self._first_call_was_blocked:
            self._first_call_was_blocked = True
            self.first_call_started.set()
            await self.release_first_call.wait()

        failure = self.fail_once.pop((token, effect_type), None)
        if failure is None:
            failure = self.fail_always.get((token, effect_type))
        if failure is not None:
            raise failure

        if now < self.available_at.get(token, 0.0):
            raise bh.WdOnCooldownError("ON_COOLDOWN", "бафер на кулдауне")

        cooldown = self.token_cooldowns.get(token, self.cooldown_seconds)
        self.available_at[token] = now + cooldown
        self.applied.append((now, token, player_id, effect_type))
        return {"result": 1}


def make_handler(
    tokens: List[Tuple[str, str]], api: FakeApi, clock: FakeClock, notifier: Notifier
) -> bh.BuffsHandler:
    return bh.BuffsHandler(
        tokens=tokens,
        api=api,
        clock=clock,
        sleep=clock.sleep,
        cleanup=notifier,
    )


async def wait_until(predicate, timeout: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("Условие не выполнилось за отведённое время")
        await asyncio.sleep(0.001)


class BuffsHandlerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.clock = FakeClock()
        self.notifier = Notifier()
        self.handler: Optional[bh.BuffsHandler] = None

    async def asyncTearDown(self):
        if self.handler is not None:
            task = self.handler._processor_task
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

    async def _drain(self, handler: bh.BuffsHandler, expected_finals: int):
        await wait_until(
            lambda: len(self.notifier.calls) >= expected_finals
            and not handler._orders
        )

    async def test_ordinary_token_does_not_request_voices_for_generic(self):
        api = FakeApi(self.clock)
        api.voices["G"] = 0
        self.handler = make_handler([("G", "")], api, self.clock, self.notifier)
        order = bh.BuffOrder(1, [LUCK], FakeMessage("/баф у"))

        await self.handler._process_order(order)

        self.assertEqual(order.applied, [LUCK])
        self.assertEqual(order.failures, [])
        self.assertEqual(api.info_calls, [])
        self.assertIn("удачи", self.notifier.texts[-1])

    async def test_limited_generic_requires_more_than_five_voices(self):
        api = FakeApi(self.clock)
        api.voices["L"] = 5
        self.handler = make_handler([("L", "L")], api, self.clock, self.notifier)
        order = bh.BuffOrder(1, [LUCK], FakeMessage("/баф у"))

        await self.handler._process_order(order)

        self.assertEqual(order.applied, [])
        self.assertEqual(order.failures, [(LUCK, (bh.REASON_NO_GENERIC,))])
        self.assertEqual(api.info_calls, ["L"])
        self.assertEqual(api.calls, [])

    async def test_winter_ordinary_token_does_not_request_voices(self):
        api = FakeApi(self.clock)
        api.voices["G"] = 0
        self.handler = make_handler([("G", "")], api, self.clock, self.notifier)
        order = bh.BuffOrder(1, [WINTER], FakeMessage("/баф я"))

        await self.handler._process_order(order)

        self.assertEqual(order.applied, [WINTER])
        self.assertEqual(order.failures, [])
        self.assertEqual(api.info_calls, [])
        self.assertEqual(api.applied[0][1:], ("G", 1, WINTER))
        self.assertIn("зимы", self.notifier.texts[-1])

    async def test_winter_limited_token_requires_more_than_five_voices(self):
        api = FakeApi(self.clock)
        api.voices["L"] = 5
        self.handler = make_handler([("L", "L")], api, self.clock, self.notifier)
        order = bh.BuffOrder(1, [WINTER], FakeMessage("/баф я"))

        await self.handler._process_order(order)

        self.assertEqual(order.applied, [])
        self.assertEqual(order.failures, [(WINTER, (bh.REASON_NO_GENERIC,))])
        self.assertEqual(api.info_calls, ["L"])
        self.assertEqual(api.calls, [])

    async def test_insufficient_ordinary_buffer_does_not_wait_before_limited(self):
        api = FakeApi(self.clock)
        api.voices["L"] = 9
        api.fail_always[("U", WINTER)] = bh.WdInsufficientVoicesError(
            "INSUFFICIENT_VOICES", "нужен Голос Древних"
        )
        self.handler = make_handler(
            [("U", ""), ("L", "L")], api, self.clock, self.notifier
        )
        order = bh.BuffOrder(1, [WINTER], FakeMessage("/баф я"))

        await self.handler._process_order(order)

        self.assertEqual(order.applied, [WINTER])
        self.assertEqual([call[1] for call in api.calls], ["U", "L"])
        self.assertEqual([call[0] for call in api.calls], [0.0, 0.0])

    async def test_long_wait_before_limited_buffer_is_its_own_cooldown(self):
        api = FakeApi(self.clock)
        api.voices["L"] = 9
        api.fail_always[("U", WINTER)] = bh.WdInsufficientVoicesError(
            "INSUFFICIENT_VOICES", "нужен Голос Древних"
        )
        self.handler = make_handler(
            [("U", ""), ("L", "L")], api, self.clock, self.notifier
        )
        for token in self.handler._tokens:
            if token.token == "L":
                token.last_used = 0.0
        order = bh.BuffOrder(1, [WINTER], FakeMessage("/баф я"))

        await self.handler._process_order(order)

        self.assertEqual(order.applied, [WINTER])
        self.assertEqual([call[1] for call in api.calls], ["U", "L"])
        self.assertEqual([call[0] for call in api.calls], [0.0, 60.0])

    async def test_winter_limited_token_with_six_voices_applies(self):
        api = FakeApi(self.clock)
        api.voices["L"] = 6
        self.handler = make_handler([("L", "L")], api, self.clock, self.notifier)
        order = bh.BuffOrder(1, [WINTER], FakeMessage("/баф я"))

        await self.handler._process_order(order)

        self.assertEqual(order.applied, [WINTER])
        self.assertEqual(order.failures, [])
        self.assertEqual(api.applied[0][1:], ("L", 1, WINTER))

    async def test_limited_token_with_six_voices_applies_generic(self):
        api = FakeApi(self.clock)
        api.voices["L"] = 6
        self.handler = make_handler([("L", "L")], api, self.clock, self.notifier)
        order = bh.BuffOrder(1, [LUCK], FakeMessage("/баф у"))

        await self.handler._process_order(order)

        self.assertEqual(order.applied, [LUCK])
        self.assertEqual(api.info_calls, ["L"])
        self.assertEqual(len(api.applied), 1)

    async def test_limited_race_does_not_need_voice_check(self):
        api = FakeApi(self.clock)
        api.voices["E"] = 0
        self.handler = make_handler([("E", "Lэ")], api, self.clock, self.notifier)
        order = bh.BuffOrder(1, [ELF], FakeMessage("/баф э"))

        await self.handler._process_order(order)

        self.assertEqual(order.applied, [ELF])
        self.assertEqual(api.info_calls, [])
        self.assertEqual(api.applied[0][1], "E")

    async def test_limited_race_token_with_six_voices_does_both_parts(self):
        api = FakeApi(self.clock)
        api.voices["E"] = 6
        self.handler = make_handler([("E", "Lэ")], api, self.clock, self.notifier)
        order = bh.BuffOrder(1, [ELF, LUCK], FakeMessage("/баф эу"))

        await self.handler._process_order(order)

        self.assertEqual(order.applied, [ELF, LUCK])
        self.assertEqual(order.failures, [])
        self.assertEqual(api.calls[0][1:], ("E", 1, ELF))
        self.assertEqual(api.calls[1][1:], ("E", 1, LUCK))

    async def test_missing_race_buffer_is_reported_and_other_effects_apply(self):
        api = FakeApi(self.clock)
        self.handler = make_handler([("G", "")], api, self.clock, self.notifier)
        order = bh.BuffOrder(1, [LUCK, ELF, DEFENSE], FakeMessage("/баф узэ"))

        await self.handler._process_order(order)

        self.assertEqual(order.applied, [LUCK, DEFENSE])
        self.assertEqual(order.failures, [(ELF, (bh.REASON_NO_RACE,))])
        self.assertEqual(
            sorted(effect for _, _, _, effect in api.applied),
            sorted([LUCK, DEFENSE]),
        )
        self.assertIn("эльфа — нет бафера с нужной расой", self.notifier.texts[-1])

    async def test_race_buffer_cooldown_is_awaited(self):
        api = FakeApi(self.clock)
        self.handler = make_handler([("E", "э")], api, self.clock, self.notifier)

        first = bh.BuffOrder(1, [LUCK], FakeMessage("/баф у"))
        second = bh.BuffOrder(2, [ELF], FakeMessage("/баф э"))
        await self.handler._process_order(first)
        await self.handler._process_order(second)

        self.assertEqual(first.applied, [LUCK])
        self.assertEqual(second.applied, [ELF])
        self.assertEqual([call[0] for call in api.applied], [0.0, 60.0])

    async def test_race_is_not_lost_in_p1_p2_queue(self):
        api = FakeApi(self.clock)
        self.handler = make_handler(
            [("G", ""), ("E", "э")], api, self.clock, self.notifier
        )

        msg1 = FakeMessage("/баф уз", from_id=1)
        msg2 = FakeMessage("/баф эуаз", from_id=2)

        await self.handler.handle(msg1)
        await self.handler.handle(msg2)
        await self._drain(self.handler, 4)

        finals = [text for text in self.notifier.texts if text.startswith("Благословения")]
        self.assertEqual(len(finals), 2)
        self.assertEqual(finals[0], "Благословения применены: удачи, защиты")
        self.assertEqual(
            finals[1],
            "Благословения применены: эльфа, удачи, атаки, защиты",
        )

    async def test_p2_arrives_while_p1_is_being_processed(self):
        api = FakeApi(self.clock)
        api.block_first_call = True
        self.handler = make_handler(
            [("G", ""), ("E", "э")], api, self.clock, self.notifier
        )

        msg1 = FakeMessage("/баф уз", from_id=1)
        msg2 = FakeMessage("/баф э", from_id=2)

        await self.handler.handle(msg1)
        await wait_until(api.first_call_started.is_set)
        await self.handler.handle(msg2)
        api.release_first_call.set()
        await self._drain(self.handler, 4)

        self.assertEqual(len(api.applied), 3)
        self.assertTrue(any(effect == ELF for _, _, _, effect in api.applied))
        self.assertIn("эльфа", self.notifier.texts[3])

    async def test_race_order_arriving_during_cooldown_wait_preserves_race_buffer(self):
        api = FakeApi(self.clock)
        self.clock.pause_next_sleep = True
        self.handler = make_handler(
            [("G", ""), ("E", "э")], api, self.clock, self.notifier
        )

        # G освободится через 60 секунд, E — уже через 30. Пока P1 ждёт
        # ближайший кд (E), приходит P2 с расовым заказом на эльфа.
        for token in self.handler._tokens:
            if token.token == "G":
                token.last_used = 0.0
            elif token.token == "E":
                token.last_used = -30.0

        await self.handler.handle(FakeMessage("/баф у", from_id=1))
        await wait_until(self.clock.sleep_started.is_set)
        await self.handler.handle(FakeMessage("/баф э", from_id=2))
        self.clock.release_sleep.set()
        await self._drain(self.handler, 4)

        luck_tokens = [
            token for _, token, _, effect in api.applied if effect == LUCK
        ]
        self.assertEqual(luck_tokens, ["G"])
        elf_calls = [
            call for call in api.applied if call[3] == ELF
        ]
        self.assertEqual(len(elf_calls), 1)
        self.assertEqual(elf_calls[0][1], "E")

    async def test_sole_race_buffer_is_reserved_for_queued_race_effect(self):
        api = FakeApi(self.clock)
        self.handler = make_handler(
            [("G", ""), ("E", "э")], api, self.clock, self.notifier
        )
        p1 = bh.BuffOrder(1, [LUCK], FakeMessage("/баф у", from_id=1))
        p2 = bh.BuffOrder(2, [ELF], FakeMessage("/баф э", from_id=2))

        async with self.handler._queue_lock:
            self.handler._orders.extend([p1, p2])
            self.handler._queue_event.set()
        self.handler._ensure_processor_running()
        await self._drain(self.handler, 2)

        luck_tokens = [
            token for _, token, _, effect in api.applied if effect == LUCK
        ]
        self.assertEqual(luck_tokens, ["G"])

    async def test_second_order_keeps_race_when_generic_buffer_is_busy(self):
        api = FakeApi(self.clock)
        self.handler = make_handler(
            [("G", ""), ("E", "э")], api, self.clock, self.notifier
        )

        await self.handler.handle(FakeMessage("/баф у", from_id=1))
        await self.handler.handle(FakeMessage("/баф э", from_id=2))
        await self._drain(self.handler, 4)

        self.assertEqual(len(api.applied), 2)
        self.assertEqual(
            [effect for _, _, _, effect in api.applied], [LUCK, ELF]
        )
        self.assertEqual(api.applied[1][1], "E")

    async def test_server_cooldown_longer_than_local_is_retried(self):
        api = FakeApi(self.clock, token_cooldowns={"E": 900.0})
        self.handler = make_handler([("E", "э")], api, self.clock, self.notifier)

        first = bh.BuffOrder(1, [LUCK], FakeMessage("/баф у"))
        second = bh.BuffOrder(2, [ELF], FakeMessage("/баф э"))
        await self.handler._process_order(first)
        await self.handler._process_order(second)

        self.assertEqual(first.applied, [LUCK])
        self.assertEqual(second.applied, [ELF])
        elf_calls = [
            call for call in api.calls if call[3] == ELF
        ]
        self.assertEqual(
            [call[0] for call in elf_calls],
            [float(second) for second in range(60, 901, 60)],
        )

    async def test_server_cooldown_eventually_gives_up(self):
        api = FakeApi(self.clock, token_cooldowns={"E": 3000.0})
        self.handler = make_handler([("E", "э")], api, self.clock, self.notifier)

        first = bh.BuffOrder(1, [LUCK], FakeMessage("/баф у"))
        second = bh.BuffOrder(2, [ELF], FakeMessage("/баф э"))
        await self.handler._process_order(first)
        await self.handler._process_order(second)

        self.assertEqual(second.applied, [])
        self.assertEqual(second.failures, [(ELF, (bh.REASON_COOLDOWN,))])
        self.assertIn("не дождались кулдауна бафера", self.notifier.texts[-1])

    async def test_conditions_not_met_does_not_stop_other_effects(self):
        api = FakeApi(self.clock)
        api.fail_always[("G", LUCK)] = bh.WdConditionsNotMetError(
            "CONDITIONS_NOT_MET", "нельзя"
        )
        self.handler = make_handler([("G", "")], api, self.clock, self.notifier)
        order = bh.BuffOrder(1, [LUCK, DEFENSE], FakeMessage("/баф уз"))

        await self.handler._process_order(order)

        self.assertEqual(order.applied, [DEFENSE])
        self.assertEqual(order.failures, [(LUCK, (bh.REASON_CONDITIONS,))])
        self.assertIn("удачи — не выполнены условия", self.notifier.texts[-1])

    async def test_conditions_not_met_tries_another_buffer(self):
        api = FakeApi(self.clock)
        api.fail_always[("A", LUCK)] = bh.WdConditionsNotMetError(
            "CONDITIONS_NOT_MET", "нельзя"
        )
        self.handler = make_handler(
            [("A", ""), ("B", "")], api, self.clock, self.notifier
        )
        order = bh.BuffOrder(1, [LUCK], FakeMessage("/баф у"))

        await self.handler._process_order(order)

        self.assertEqual(order.applied, [LUCK])
        self.assertEqual(order.failures, [])
        self.assertEqual(api.applied[0][1], "B")

    async def test_conditions_on_generic_do_not_block_human_buff(self):
        api = FakeApi(self.clock)
        api.fail_always[("H", LUCK)] = bh.WdConditionsNotMetError(
            "CONDITIONS_NOT_MET", "удача уже действует"
        )
        api.fail_always[("H", ATTACK)] = bh.WdConditionsNotMetError(
            "CONDITIONS_NOT_MET", "атака уже действует"
        )
        self.handler = make_handler([("H", "ч")], api, self.clock, self.notifier)
        order = bh.BuffOrder(1, [HUMAN, LUCK, ATTACK], FakeMessage("/баф чуа"))

        await self.handler._process_order(order)

        self.assertEqual(order.applied, [HUMAN])
        self.assertEqual(
            order.failures,
            [
                (LUCK, (bh.REASON_CONDITIONS,)),
                (ATTACK, (bh.REASON_CONDITIONS,)),
            ],
        )
        final = self.notifier.texts[-1]
        self.assertIn("Благословения применены: человека", final)
        self.assertIn("удачи, атаки — не выполнены условия", final)

    async def test_generic_conditions_before_race_do_not_block_human_buff(self):
        api = FakeApi(self.clock)
        api.fail_always[("H", LUCK)] = bh.WdConditionsNotMetError(
            "CONDITIONS_NOT_MET", "удача уже действует"
        )
        api.fail_always[("H", ATTACK)] = bh.WdConditionsNotMetError(
            "CONDITIONS_NOT_MET", "атака уже действует"
        )
        self.handler = make_handler([("H", "ч")], api, self.clock, self.notifier)
        order = bh.BuffOrder(1, [LUCK, ATTACK, HUMAN], FakeMessage("/баф уач"))

        await self.handler._process_order(order)

        self.assertEqual(order.applied, [HUMAN])
        self.assertEqual(
            order.failures,
            [
                (LUCK, (bh.REASON_CONDITIONS,)),
                (ATTACK, (bh.REASON_CONDITIONS,)),
            ],
        )
        self.assertEqual(api.applied[0][1:], ("H", 1, HUMAN))

    async def test_insufficient_voices_on_one_buffer_does_not_block_another(self):
        api = FakeApi(self.clock)
        api.voices["H_LOW"] = 0
        api.voices["H_OK"] = 100
        api.fail_always[("H_LOW", HUMAN)] = bh.WdInsufficientVoicesError(
            "INSUFFICIENT_VOICES", "Недостаточно Голосов Древних"
        )
        self.handler = make_handler(
            [("H_LOW", "ч"), ("H_OK", "ч")], api, self.clock, self.notifier
        )
        order = bh.BuffOrder(1, [HUMAN], FakeMessage("/баф ч"))

        await self.handler._process_order(order)

        self.assertEqual(order.applied, [HUMAN])
        self.assertEqual(order.failures, [])
        self.assertEqual(
            [call[1] for call in api.calls],
            ["H_LOW", "H_OK"],
        )

    async def test_mixed_buffer_failures_are_all_reported(self):
        api = FakeApi(self.clock)
        api.voices["H_GOOD"] = 100
        api.voices["H_EMPTY"] = 0
        api.fail_always[("H_GOOD", HUMAN)] = bh.WdConditionsNotMetError(
            "CONDITIONS_NOT_MET", "эффект уже действует"
        )
        api.fail_always[("H_EMPTY", HUMAN)] = bh.WdInsufficientVoicesError(
            "INSUFFICIENT_VOICES", "Недостаточно Голосов Древних"
        )
        self.handler = make_handler(
            [("H_GOOD", "ч"), ("H_EMPTY", "ч")], api, self.clock, self.notifier
        )
        order = bh.BuffOrder(1, [HUMAN], FakeMessage("/баф ч"))

        with self.assertLogs(bh.logger, level="INFO") as captured:
            await self.handler._process_order(order)

        self.assertEqual(order.applied, [])
        self.assertEqual(
            order.failures,
            [(HUMAN, (bh.REASON_CONDITIONS, bh.REASON_VOICES))],
        )
        final = self.notifier.texts[-1]
        self.assertIn("не выполнены условия", final)
        self.assertIn("у бафера недостаточно голосов", final)
        # Хороший бафер с голосами не был причиной "нет голосов"; он вернул
        # условия. Показываем обе причины, а не только последнюю.
        self.assertIn("эффект уже действует", "\n".join(captured.output))
        self.assertIn("Недостаточно Голосов Древних", "\n".join(captured.output))
        self.assertIn("GetCharacterInfo.voices=0", "\n".join(captured.output))

    async def test_target_not_found_stops_remaining_effects(self):
        api = FakeApi(self.clock)
        api.fail_always[("G", LUCK)] = bh.WdTargetNotFoundError(
            "TARGET_NOT_FOUND", "нет игрока"
        )
        self.handler = make_handler([("G", "")], api, self.clock, self.notifier)
        order = bh.BuffOrder(1, [LUCK, DEFENSE], FakeMessage("/баф уз"))

        await self.handler._process_order(order)

        self.assertEqual(order.applied, [])
        self.assertEqual(order.failures, [(LUCK, (bh.REASON_TARGET,))])
        self.assertTrue(order.target_not_found)
        self.assertEqual(api.calls, [(0.0, "G", 1, LUCK)])
        self.assertIn("цель не найдена в игре", self.notifier.texts[-1])

    async def test_different_race_buffers_wait_without_stealing_each_other(self):
        api = FakeApi(self.clock)
        self.handler = make_handler(
            [("E", "э"), ("H", "ч")], api, self.clock, self.notifier
        )
        order = bh.BuffOrder(1, [ELF, HUMAN, ELF], FakeMessage("/баф эчэ"))

        await self.handler._process_order(order)

        self.assertEqual(order.applied, [ELF, HUMAN, ELF])
        self.assertEqual(order.failures, [])
        self.assertEqual(
            [(token, effect) for _, token, _, effect in api.applied],
            [("E", ELF), ("H", HUMAN), ("E", ELF)],
        )

    def test_winter_mapping(self):
        self.assertEqual(bh.BUFF_LETTER_MAP["я"], "BlessOfEvent")
        self.assertIn("BlessOfEvent", bh.GENERIC_EFFECTS)

    def test_parse_buffer_filter(self):
        self.assertEqual(bh.parse_buffer_filter("Lэч"), (True, frozenset({"э", "ч"})))
        self.assertEqual(bh.parse_buffer_filter("чо"), (False, frozenset({"ч", "о"})))
        self.assertEqual(bh.parse_buffer_filter("lэ"), (True, frozenset({"э"})))
        self.assertEqual(bh.parse_buffer_filter("Лэ"), (True, frozenset({"э"})))
        self.assertEqual(bh.parse_buffer_filter("эуаз"), (False, frozenset({"э"})))
        # Регистр букв в секретах не должен терять бафера нужной расы.
        self.assertEqual(bh.parse_buffer_filter("LЧ"), (True, frozenset({"ч"})))
        self.assertEqual(bh.parse_buffer_filter("ЧО"), (False, frozenset({"ч", "о"})))

    async def test_invalid_letters_are_rejected(self):
        api = FakeApi(self.clock)
        self.handler = make_handler([("G", "")], api, self.clock, self.notifier)

        await self.handler.handle(FakeMessage("/баф ух"))
        await self.handler.handle(FakeMessage("/баф "))

        self.assertTrue(
            any("Недопустимые буквы" in text for text in self.notifier.texts)
        )
        self.assertTrue(
            any("Укажите буквы эффектов" in text for text in self.notifier.texts)
        )
        self.assertEqual(self.handler._orders, type(self.handler._orders)())


if __name__ == "__main__":
    unittest.main()
