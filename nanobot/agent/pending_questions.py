"""Correlate cross-channel questions with later inbound replies."""

from __future__ import annotations

import asyncio
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import Any

from loguru import logger

from nanobot.bus.events import InboundMessage, OutboundMessage
from nanobot.bus.queue import MessageBus


_QUESTION_ID_RE = re.compile(r"\bQ-[A-Z0-9]{4,8}\b", re.IGNORECASE)


@dataclass
class PendingQuestion:
    question_id: str
    source_channel: str
    source_chat_id: str
    target_channel: str
    target_chat_id: str
    question: str
    created_at: float
    expires_at: float
    future: asyncio.Future[dict[str, Any]] = field(repr=False)
    required_people: list[str] = field(default_factory=list)
    min_answers: int = 1
    identities: dict[str, list[str]] = field(default_factory=dict)
    ack_content: str = ""
    answers: dict[str, dict[str, Any]] = field(default_factory=dict)


class PendingQuestionManager:
    """In-memory pending question registry for ask-and-wait workflows."""

    def __init__(self, bus: MessageBus):
        self._bus = bus
        self._pending: dict[str, PendingQuestion] = {}
        self._lock = asyncio.Lock()

    @staticmethod
    def extract_question_id(content: str) -> str | None:
        match = _QUESTION_ID_RE.search(content or "")
        if match is None:
            return None
        return match.group(0).upper()

    @staticmethod
    def strip_question_id(content: str, question_id: str) -> str:
        text = (content or "").strip()
        if not text:
            return ""
        cleaned = re.sub(
            rf"^\s*(?:\[)?{re.escape(question_id)}(?:\])?\s*[:\-–—]?\s*",
            "",
            text,
            count=1,
            flags=re.IGNORECASE,
        ).strip()
        return cleaned or text

    @staticmethod
    def _person_key(name: str) -> str:
        return " ".join(str(name or "").strip().lower().split())

    @classmethod
    def _normalize_required_people(cls, people: list[str] | None) -> list[str]:
        seen: set[str] = set()
        result: list[str] = []
        for item in people or []:
            name = " ".join(str(item or "").strip().split())
            key = cls._person_key(name)
            if not key or key in seen:
                continue
            seen.add(key)
            result.append(name)
        return result

    @classmethod
    def _normalize_identities(cls, identities: dict[str, list[str]] | None) -> dict[str, list[str]]:
        normalized: dict[str, list[str]] = {}
        for name, values in (identities or {}).items():
            person = " ".join(str(name or "").strip().split())
            if not person:
                continue
            clean = [str(value).strip() for value in values if str(value).strip()]
            if clean:
                normalized[person] = clean
        return normalized

    @staticmethod
    def _message_identity_values(msg: InboundMessage) -> set[str]:
        metadata = msg.metadata or {}
        values = {
            str(msg.sender_id or "").strip(),
            str(msg.chat_id or "").strip(),
            str(metadata.get("whatsapp_participant_id") or "").strip(),
            str(metadata.get("whatsapp_participant_phone_id") or "").strip(),
        }
        return {value for value in values if value}

    @classmethod
    def _resolve_person(
        cls,
        msg: InboundMessage,
        identities: dict[str, list[str]],
    ) -> str:
        msg_values = cls._message_identity_values(msg)
        for name, candidates in identities.items():
            if msg_values & {str(value).strip() for value in candidates if str(value).strip()}:
                return name
        participant = (msg.metadata or {}).get("whatsapp_participant_phone_id") or (
            msg.metadata or {}
        ).get("whatsapp_participant_id")
        return str(participant or msg.sender_id or "unknown")

    @classmethod
    def _result_payload(cls, pending: PendingQuestion, status: str) -> dict[str, Any]:
        ordered_answers = [
            pending.answers[key]
            for key in pending.answers
        ]
        first_answer = ordered_answers[0]["answer"] if ordered_answers else ""
        return {
            "question_id": pending.question_id,
            "question": pending.question,
            "answer": first_answer,
            "answers": ordered_answers,
            "required_people": pending.required_people,
            "missing_people": cls._missing_people(pending),
            "status": status,
        }

    @classmethod
    def _missing_people(cls, pending: PendingQuestion) -> list[str]:
        answered = {cls._person_key(answer["person"]) for answer in pending.answers.values()}
        return [
            person for person in pending.required_people
            if cls._person_key(person) not in answered
        ]

    @classmethod
    def _is_complete(cls, pending: PendingQuestion) -> bool:
        if pending.required_people and cls._missing_people(pending):
            return False
        return len(pending.answers) >= pending.min_answers

    def _new_question_id(self, reserved: set[str] | None = None) -> str:
        reserved = reserved or set()
        for _ in range(20):
            qid = f"Q-{secrets.token_hex(2).upper()}"
            if qid not in self._pending and qid not in reserved:
                return qid
        return f"Q-{secrets.token_hex(4).upper()}"

    async def ask_many(
        self,
        *,
        source_channel: str,
        source_chat_id: str,
        target_channel: str,
        target_chat_id: str,
        questions: list[str],
        timeout_s: int,
        required_people: list[str] | None = None,
        min_answers: int | None = None,
        identities: dict[str, list[str]] | None = None,
        ack_content: str | None = None,
    ) -> list[dict[str, Any]]:
        if not questions:
            return []

        timeout_s = max(1, min(int(timeout_s), 3600))
        now = time.time()
        required = self._normalize_required_people(required_people)
        normalized_identities = self._normalize_identities(identities)
        minimum = max(1, min(int(min_answers or (len(required) if required else 1)), 50))
        pending: list[PendingQuestion] = []
        async with self._lock:
            self._expire_locked(now)
            loop = asyncio.get_running_loop()
            reserved_ids: set[str] = set()
            for question in questions:
                qid = self._new_question_id(reserved_ids)
                reserved_ids.add(qid)
                pending.append(
                    PendingQuestion(
                        question_id=qid,
                        source_channel=source_channel,
                        source_chat_id=source_chat_id,
                        target_channel=target_channel,
                        target_chat_id=target_chat_id,
                        question=question,
                        created_at=now,
                        expires_at=now + timeout_s,
                        required_people=required,
                        min_answers=minimum,
                        identities=normalized_identities,
                        ack_content=(ack_content or "").strip(),
                        future=loop.create_future(),
                    )
                )
            for item in pending:
                self._pending[item.question_id] = item

        for item in pending:
            await self._bus.publish_outbound(
                OutboundMessage(
                    channel=item.target_channel,
                    chat_id=item.target_chat_id,
                    content=(
                        f"[{item.question_id}] {item.question}\n"
                        + (
                            f"Waiting for: {', '.join(item.required_people)}.\n"
                            if item.required_people
                            else ""
                        )
                        + f"Reply with {item.question_id} followed by your answer."
                    ),
                    metadata={"_pending_question_id": item.question_id},
                )
            )

        results: list[dict[str, Any]] = []
        for item in pending:
            try:
                answer = await asyncio.wait_for(
                    asyncio.shield(item.future),
                    timeout=max(0.1, item.expires_at - time.time()),
                )
                results.append(answer)
            except asyncio.TimeoutError:
                async with self._lock:
                    self._pending.pop(item.question_id, None)
                results.append(
                    {
                        "question_id": item.question_id,
                        "question": item.question,
                        "answers": [
                            item.answers[key]
                            for key in item.answers
                        ],
                        "required_people": item.required_people,
                        "missing_people": self._missing_people(item),
                        "status": "timeout",
                    }
                )
        return results

    async def try_capture(self, msg: InboundMessage) -> bool:
        qid = self.extract_question_id(msg.content)
        if qid is None:
            return False

        async with self._lock:
            self._expire_locked(time.time())
            pending = self._pending.get(qid)
            if pending is None:
                return False
            if msg.channel != pending.target_channel or msg.chat_id != pending.target_chat_id:
                return False

        answer_text = self.strip_question_id(msg.content, qid)
        person = self._resolve_person(msg, pending.identities)
        person_key = self._person_key(person)
        required_keys = {self._person_key(name) for name in pending.required_people}
        if required_keys and person_key not in required_keys:
            logger.info(
                "Captured non-required pending question reply id={} person={} waiting_for={}",
                qid,
                person,
                pending.required_people,
            )
            return True

        pending.answers[person_key] = {
            "person": person,
            "answer": answer_text,
            "source": {
                "channel": msg.channel,
                "chat_id": msg.chat_id,
                "sender_id": msg.sender_id,
                "metadata": msg.metadata or {},
            },
        }
        complete = self._is_complete(pending)
        if complete:
            async with self._lock:
                self._pending.pop(qid, None)
            result = self._result_payload(pending, "answered")
            if not pending.future.done():
                pending.future.set_result(result)
            if pending.ack_content:
                try:
                    ack_text = pending.ack_content.format(
                        question_id=pending.question_id,
                        people=", ".join(answer["person"] for answer in result["answers"]),
                    )
                except Exception:
                    logger.warning(
                        "Invalid pending question ack template id={} content={}",
                        pending.question_id,
                        pending.ack_content,
                    )
                    ack_text = pending.ack_content
                await self._bus.publish_outbound(
                    OutboundMessage(
                        channel=pending.target_channel,
                        chat_id=pending.target_chat_id,
                        content=ack_text,
                        metadata={"_pending_question_ack": pending.question_id},
                    )
                )
        logger.info(
            "Captured pending question answer id={} complete={} person={} target={}:{} source={}:{}",
            qid,
            complete,
            person,
            pending.target_channel,
            pending.target_chat_id,
            pending.source_channel,
            pending.source_chat_id,
        )
        return True

    def _expire_locked(self, now: float) -> None:
        expired = [
            qid for qid, item in self._pending.items()
            if item.expires_at <= now
        ]
        for qid in expired:
            item = self._pending.pop(qid, None)
            if item is not None and not item.future.done():
                item.future.set_result(
                    {
                        "question_id": item.question_id,
                        "question": item.question,
                        "status": "timeout",
                    }
                )
