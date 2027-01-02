"""An operator message answers a question only when the run that asked takes it."""

from __future__ import annotations

import asyncio
import json

import pytest
from redcell_core import steer
from redcell_core.bus import chat_channel
from redcell_core.engine.run.control import ControlMixin
from redcell_core.signing import signed

RUN = "run-1"
CHANNEL = chat_channel(RUN)


class _Redis:
    def __init__(self):
        self.values: dict[str, str] = {}
        self.down = False

    def _check(self):
        if self.down:
            raise ConnectionError("redis is down")

    async def get(self, key):
        self._check()
        return self.values.get(key)

    async def set(self, key, value, ex=None):
        self._check()
        self.values[key] = value

    async def eval(self, script, count, *args):
        self._check()
        keys, argv = args[:count], args[count:]
        if script == steer._OFFER_ANSWER:
            if self.values.get(keys[0]) != argv[0]:
                return 0
            del self.values[keys[0]]
            self.values[keys[1]] = "offered"
            return 1
        if script == steer._RETRACT_OFFER:
            if self.values.get(keys[1]) != "offered":
                return 0
            del self.values[keys[1]]
            self.values.setdefault(keys[0], argv[0])
            return 1
        assert script == steer._SETTLE_ANSWER
        if self.values.get(keys[0]) == "offered":
            self.values[keys[0]] = argv[0]
        return self.values.get(keys[0])


class _Asker(ControlMixin):
    run_id = RUN

    def __init__(self):
        self.messages: asyncio.Queue[dict] = asyncio.Queue()
        self.bus = self

    async def subscribe(self, channel):
        while True:
            yield json.dumps(await self.messages.get())

    async def _accept_operator_playbooks(self, names):
        return []

    async def _event(self, *args):
        return None

    def receive(self, message_id, text):
        self.messages.put_nowait(signed(CHANNEL, {"id": message_id, "role": "operator", "text": text}))


@pytest.fixture
def fake(monkeypatch):
    client = _Redis()
    monkeypatch.setattr(steer, "_r", client)
    monkeypatch.setattr(steer, "ANSWER_WAIT", 0.1)
    monkeypatch.setattr(steer, "ANSWER_POLL", 0.01)
    monkeypatch.setattr(steer, "REDIS_RETRY", 0.01)
    return client


async def _offer(message_id: str) -> bool:
    await steer.set_awaiting(RUN, True, question="Which host?")
    return await steer.offer_answer(RUN, await steer.awaiting_token(RUN), message_id)


async def test_a_waiting_run_takes_the_answer(fake, monkeypatch):
    monkeypatch.setattr(steer, "ANSWER_WAIT", 3)
    asker = _Asker()
    waiting = asyncio.create_task(asker._await_answer(3))
    assert await _offer("m1")
    assert await steer.awaiting_token(RUN) is None
    asker.receive("m1", "the first")
    assert await steer.answer_taken(RUN, "m1") is True
    assert await waiting == "the first"
    assert await steer.answer_taken(RUN, "m1") is True


async def test_an_offer_nobody_takes_is_withdrawn(fake):
    assert await _offer("m1")
    assert await steer.answer_taken(RUN, "m1") is False
    assert await steer.take_answer(RUN, "m1") == "withdrawn"
    assert await steer.answer_taken(RUN, "m1") is False


async def test_a_run_that_sees_the_answer_too_late_stops_waiting_and_does_not_use_it(fake):
    assert await _offer("m1")
    assert await steer.answer_taken(RUN, "m1") is False
    asker = _Asker()
    asker.receive("m1", "the first")
    async with asyncio.timeout(3):
        assert await asker._await_answer(60) is None


async def test_a_message_that_was_not_offered_does_not_answer_the_question(fake):
    assert await _offer("m2")
    asker = _Asker()
    asker.receive("m1", "be quiet")
    asker.receive("m2", "the first")
    async with asyncio.timeout(3):
        assert await asker._await_answer(60) == "the first"
    assert await steer.answer_taken(RUN, "m1") is False


async def test_only_one_of_two_messages_is_offered(fake):
    await steer.set_awaiting(RUN, True, question="Which host?")
    token = await steer.awaiting_token(RUN)
    assert await steer.offer_answer(RUN, token, "m1") is True
    assert await steer.offer_answer(RUN, token, "m2") is False
    assert await steer.offer_answer(RUN, None, "m3") is False


async def test_an_outage_does_not_decide_whether_the_answer_was_taken(fake):
    assert await _offer("m1")
    fake.down = True
    asked = asyncio.create_task(steer.answer_taken(RUN, "m1"))
    await asyncio.sleep(0.2)
    assert not asked.done()
    fake.values[f"answer:{RUN}:m1"] = "taken"
    fake.down = False
    assert await asyncio.wait_for(asked, 3) is True


async def test_an_offer_whose_message_was_not_saved_reopens_the_question(monkeypatch):
    redis = _Redis()
    monkeypatch.setattr(steer, "_r", redis)
    redis.values[steer._awaiting_key(RUN)] = "token"
    assert await steer.offer_answer(RUN, "token", "m1")
    assert await steer.retract_offer(RUN, "token", "m1")
    assert redis.values == {steer._awaiting_key(RUN): "token"}


async def test_retracting_an_offer_keeps_a_newer_question(monkeypatch):
    redis = _Redis()
    monkeypatch.setattr(steer, "_r", redis)
    redis.values[steer._awaiting_key(RUN)] = "token"
    assert await steer.offer_answer(RUN, "token", "m1")
    redis.values[steer._awaiting_key(RUN)] = "newer"
    assert await steer.retract_offer(RUN, "token", "m1")
    assert redis.values == {steer._awaiting_key(RUN): "newer"}


async def test_an_answer_the_run_took_is_not_retracted(monkeypatch):
    redis = _Redis()
    monkeypatch.setattr(steer, "_r", redis)
    redis.values[steer._awaiting_key(RUN)] = "token"
    assert await steer.offer_answer(RUN, "token", "m1")
    assert await steer.take_answer(RUN, "m1") == "taken"
    assert not await steer.retract_offer(RUN, "token", "m1")
    assert steer._awaiting_key(RUN) not in redis.values
