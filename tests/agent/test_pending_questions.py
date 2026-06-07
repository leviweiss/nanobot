import asyncio
import json

import pytest

from nanobot.agent.pending_questions import PendingQuestionManager
from nanobot.agent.tools.ask_channel import AskChannelTool
from nanobot.agent.tools.context import RequestContext
from nanobot.bus.events import InboundMessage, OutboundMessage
from nanobot.bus.queue import MessageBus


@pytest.mark.asyncio
async def test_pending_question_captures_matching_qid_reply() -> None:
    bus = MessageBus()
    manager = PendingQuestionManager(bus)

    task = asyncio.create_task(
        manager.ask_many(
            source_channel="websocket",
            source_chat_id="codex",
            target_channel="whatsapp",
            target_chat_id="group@g.us",
            questions=["Favorite color?"],
            timeout_s=5,
        )
    )
    outbound = await bus.consume_outbound()
    qid = PendingQuestionManager.extract_question_id(outbound.content)
    assert qid is not None

    captured = await manager.try_capture(
        InboundMessage(
            channel="whatsapp",
            chat_id="group@g.us",
            sender_id="levi",
            content=f"{qid} Orange",
        )
    )

    assert captured is True
    result = await task
    assert result[0]["status"] == "answered"
    assert result[0]["answer"] == "Orange"


@pytest.mark.asyncio
async def test_pending_question_ignores_wrong_chat() -> None:
    bus = MessageBus()
    manager = PendingQuestionManager(bus)

    task = asyncio.create_task(
        manager.ask_many(
            source_channel="websocket",
            source_chat_id="codex",
            target_channel="whatsapp",
            target_chat_id="group@g.us",
            questions=["Favorite color?"],
            timeout_s=1,
        )
    )
    outbound = await bus.consume_outbound()
    qid = PendingQuestionManager.extract_question_id(outbound.content)
    assert qid is not None

    captured = await manager.try_capture(
        InboundMessage(
            channel="whatsapp",
            chat_id="other@g.us",
            sender_id="levi",
            content=f"{qid} Orange",
        )
    )

    assert captured is False
    task.cancel()


@pytest.mark.asyncio
async def test_ask_channel_tool_sends_multiple_questions_and_waits_for_ids() -> None:
    bus = MessageBus()
    manager = PendingQuestionManager(bus)
    tool = AskChannelTool(manager)
    tool.set_context(RequestContext(channel="websocket", chat_id="codex"))

    task = asyncio.create_task(
        tool.execute(
            target_channel="whatsapp",
            target_chat_id="group@g.us",
            questions=["Favorite color?", "Favorite city?"],
            timeout_s=5,
        )
    )

    first: OutboundMessage = await bus.consume_outbound()
    second: OutboundMessage = await bus.consume_outbound()
    first_id = PendingQuestionManager.extract_question_id(first.content)
    second_id = PendingQuestionManager.extract_question_id(second.content)
    assert first_id is not None
    assert second_id is not None
    assert first_id != second_id

    await manager.try_capture(
        InboundMessage("whatsapp", "levi", "group@g.us", f"{second_id} Tel Aviv")
    )
    await manager.try_capture(
        InboundMessage("whatsapp", "levi", "group@g.us", f"{first_id} Orange")
    )

    results = json.loads(await task)
    assert [item["answer"] for item in results] == ["Orange", "Tel Aviv"]


@pytest.mark.asyncio
async def test_pending_question_waits_for_required_people_and_acks() -> None:
    bus = MessageBus()
    manager = PendingQuestionManager(bus)
    identities = {
        "Levi": ["levi-id"],
        "Tomer": ["tomer-id", "972526810764"],
    }

    task = asyncio.create_task(
        manager.ask_many(
            source_channel="websocket",
            source_chat_id="codex",
            target_channel="whatsapp",
            target_chat_id="group@g.us",
            questions=["Which direction should Codex take?"],
            timeout_s=5,
            required_people=["Levi", "Tomer"],
            identities=identities,
            ack_content="Thanks {people}, continuing.",
        )
    )
    outbound = await bus.consume_outbound()
    qid = PendingQuestionManager.extract_question_id(outbound.content)
    assert qid is not None
    assert "Waiting for: Levi, Tomer." in outbound.content

    captured = await manager.try_capture(
        InboundMessage(
            "whatsapp",
            "group@g.us",
            "group@g.us",
            f"{qid} ship it",
            metadata={"whatsapp_participant_id": "levi-id"},
        )
    )
    assert captured is True
    assert task.done() is False

    captured = await manager.try_capture(
        InboundMessage(
            "whatsapp",
            "group@g.us",
            "group@g.us",
            f"{qid} sounds good",
            metadata={"whatsapp_participant_phone_id": "972526810764"},
        )
    )
    assert captured is True

    result = await task
    assert result[0]["status"] == "answered"
    assert result[0]["missing_people"] == []
    assert [answer["person"] for answer in result[0]["answers"]] == ["Levi", "Tomer"]
    assert [answer["answer"] for answer in result[0]["answers"]] == ["ship it", "sounds good"]

    ack = await bus.consume_outbound()
    assert ack.content == "Thanks Levi, Tomer, continuing."


@pytest.mark.asyncio
async def test_pending_question_consumes_non_required_person_without_completing() -> None:
    bus = MessageBus()
    manager = PendingQuestionManager(bus)

    task = asyncio.create_task(
        manager.ask_many(
            source_channel="websocket",
            source_chat_id="codex",
            target_channel="whatsapp",
            target_chat_id="group@g.us",
            questions=["Need Tomer only"],
            timeout_s=1,
            required_people=["Tomer"],
            identities={"Tomer": ["tomer-id"]},
        )
    )
    outbound = await bus.consume_outbound()
    qid = PendingQuestionManager.extract_question_id(outbound.content)
    assert qid is not None

    captured = await manager.try_capture(
        InboundMessage(
            "whatsapp",
            "someone",
            "group@g.us",
            f"{qid} not tomer",
            metadata={"whatsapp_participant_id": "other-id"},
        )
    )

    assert captured is True
    assert task.done() is False
    result = await task
    assert result[0]["status"] == "timeout"
    assert result[0]["missing_people"] == ["Tomer"]
