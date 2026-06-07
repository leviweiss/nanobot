"""Ask another channel a question and wait for a correlated reply."""

from __future__ import annotations

import json
from typing import Any

from nanobot.agent.pending_questions import PendingQuestionManager
from nanobot.agent.tools.base import Tool, tool_parameters
from nanobot.agent.tools.context import ContextAware, RequestContext, ToolContext
from nanobot.agent.tools.schema import (
    ArraySchema,
    IntegerSchema,
    StringSchema,
    tool_parameters_schema,
)


@tool_parameters(
    tool_parameters_schema(
        target_channel=StringSchema(
            "Target channel to ask, for example whatsapp.",
            enum=("whatsapp", "websocket", "telegram", "slack", "discord", "signal", "sms"),
        ),
        target_chat_id=StringSchema("Target chat/group/user id in the target channel."),
        question=StringSchema(
            "Single question to ask. Use either question or questions.",
            nullable=True,
        ),
        questions=ArraySchema(
            StringSchema("Question text"),
            description="Multiple questions to ask at once. Each receives its own Q-id.",
            nullable=True,
            min_items=1,
            max_items=10,
        ),
        timeout_s=IntegerSchema(
            description="Seconds to wait for answers before returning timeout results.",
            minimum=1,
            maximum=3600,
            nullable=True,
        ),
        required_people=ArraySchema(
            StringSchema("Human display name, for example Levi or Tomer"),
            description="Named people who must answer before the tool returns.",
            nullable=True,
            min_items=1,
            max_items=10,
        ),
        min_answers=IntegerSchema(
            description="Minimum number of distinct people to answer. Defaults to required_people count or 1.",
            minimum=1,
            maximum=50,
            nullable=True,
        ),
        ack_content=StringSchema(
            "Optional WhatsApp acknowledgement to send after the required answers are captured. "
            "May include {question_id} and {people}.",
            nullable=True,
        ),
        required=["target_channel", "target_chat_id"],
    )
)
class AskChannelTool(Tool, ContextAware):
    """Ask a channel and wait for replies tagged with generated question IDs."""

    def __init__(
        self,
        manager: PendingQuestionManager | None = None,
        human_identities: dict[str, list[str]] | None = None,
    ):
        self._manager = manager
        self._human_identities = human_identities or {}
        self._ctx = RequestContext(channel="", chat_id="")

    @classmethod
    def enabled(cls, ctx: ToolContext) -> bool:
        return getattr(ctx, "pending_questions", None) is not None

    @classmethod
    def create(cls, ctx: ToolContext) -> Tool:
        return cls(
            getattr(ctx, "pending_questions", None),
            getattr(ctx, "human_identities", None) or {},
        )

    def set_context(self, ctx: RequestContext) -> None:
        self._ctx = ctx

    @property
    def name(self) -> str:
        return "ask_channel_and_wait"

    @property
    def description(self) -> str:
        return (
            "Ask one or more questions in another chat channel and wait for replies. "
            "The tool sends each question with a generated Q-id and captures only replies "
            "that include that Q-id, so multiple outstanding questions can be matched safely. "
            "Use required_people when specific mapped humans such as Levi or Tomer must answer; "
            "the tool will wait until all required people answer or timeout. "
            "Use ack_content to acknowledge back to WhatsApp after answers are captured. "
            "Use this when the user asks you to ask WhatsApp/another channel and report the answer "
            "back to the current conversation, or when a Codex worker returns HUMAN_INPUT_NEEDED."
        )

    async def execute(
        self,
        target_channel: str,
        target_chat_id: str,
        question: str | None = None,
        questions: list[str] | None = None,
        timeout_s: int | None = None,
        required_people: list[str] | None = None,
        min_answers: int | None = None,
        ack_content: str | None = None,
        **kwargs: Any,
    ) -> str:
        if self._manager is None:
            return "Error: ask_channel_and_wait is not configured"

        normalized: list[str] = []
        if question and question.strip():
            normalized.append(question.strip())
        if questions:
            normalized.extend(q.strip() for q in questions if isinstance(q, str) and q.strip())
        if not normalized:
            return "Error: provide question or questions"

        results = await self._manager.ask_many(
            source_channel=self._ctx.channel,
            source_chat_id=self._ctx.chat_id,
            target_channel=target_channel,
            target_chat_id=target_chat_id,
            questions=normalized,
            timeout_s=timeout_s or 600,
            required_people=required_people,
            min_answers=min_answers,
            identities=self._human_identities,
            ack_content=ack_content,
        )
        return json.dumps(results, ensure_ascii=False)
