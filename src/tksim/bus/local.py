"""Локальная шина. Доставка в том же тике. У компании не больше лимита открытых диалогов."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


@dataclass
class Conversation:
    conversation_id: str
    cargo_id: str
    forwarder_id: str
    carrier_id: str
    title: str
    open: bool = True


@dataclass
class BusMessage:
    message_id: str
    conversation_id: str
    sender: str
    recipient: str
    text: str
    envelope: dict[str, Any] | None
    redelivered: bool = False
    acked: bool = False
    sim_at: datetime | None = None
    seq: int = 0


@dataclass
class LocalBus:
    dialog_limit: int = 10
    can_open: Callable[[], bool] | None = None
    conversations: dict[str, Conversation] = field(default_factory=dict)
    messages: dict[str, BusMessage] = field(default_factory=dict)
    _seq: int = 0
    _open_counts: dict[str, int] = field(default_factory=dict)
    _closed: int = 0
    _by_triple: dict[tuple[str, str, str], Conversation] = field(default_factory=dict)
    _by_cargo: dict[str, list[Conversation]] = field(default_factory=dict)
    _in_conversation: dict[str, list[BusMessage]] = field(default_factory=dict)
    _unacked: dict[str, dict[str, BusMessage]] = field(default_factory=dict)

    def open_count(self, company_id: str) -> int:
        return self._open_counts.get(company_id, 0)

    @property
    def closed_count(self) -> int:
        return self._closed

    def find(self, forwarder_id: str, carrier_id: str, cargo_id: str) -> Conversation | None:
        return self._by_triple.get((forwarder_id, carrier_id, cargo_id))

    def conversations_for_cargo(self, cargo_id: str) -> list[Conversation]:
        return self._by_cargo.get(cargo_id, [])

    def messages_in(self, conversation_id: str) -> list[BusMessage]:
        """Сообщения диалога в порядке отправки."""
        return self._in_conversation.get(conversation_id, [])

    def _set_open(self, conversation: Conversation, value: bool) -> None:
        if conversation.open == value:
            return
        conversation.open = value
        step = 1 if value else -1
        for company_id in {conversation.forwarder_id, conversation.carrier_id}:
            self._open_counts[company_id] = self._open_counts.get(company_id, 0) + step
        self._closed -= step

    def start(
        self,
        *,
        forwarder_id: str,
        carrier_id: str,
        cargo_id: str,
        title: str,
    ) -> Conversation | None:
        existing = self.find(forwarder_id, carrier_id, cargo_id)
        if existing is not None and existing.open:
            return existing
        if self.can_open is not None and not self.can_open():
            return None
        if self.open_count(forwarder_id) >= self.dialog_limit or self.open_count(carrier_id) >= self.dialog_limit:
            return None
        if existing is not None:
            self._set_open(existing, True)
            return existing
        self._seq += 1
        conversation = Conversation(
            conversation_id=f"local-{self._seq}",
            cargo_id=cargo_id,
            forwarder_id=forwarder_id,
            carrier_id=carrier_id,
            title=title,
        )
        self.conversations[conversation.conversation_id] = conversation
        self._by_triple[(forwarder_id, carrier_id, cargo_id)] = conversation
        self._by_cargo.setdefault(cargo_id, []).append(conversation)
        for company_id in {forwarder_id, carrier_id}:
            self._open_counts[company_id] = self._open_counts.get(company_id, 0) + 1
        return conversation

    def send(
        self,
        *,
        conversation_id: str,
        sender: str,
        recipient: str,
        text: str,
        envelope: dict[str, Any] | None,
        message_id: str | None = None,
    ) -> BusMessage:
        conversation = self.conversations[conversation_id]
        if not conversation.open:
            raise ValueError("conversation is closed")
        if message_id is None:
            self._seq += 1
            message_id = f"m-{self._seq}"
        previous = self.messages.get(message_id)
        if previous is not None:
            return BusMessage(
                message_id=previous.message_id,
                conversation_id=previous.conversation_id,
                sender=previous.sender,
                recipient=previous.recipient,
                text=previous.text,
                envelope=previous.envelope,
                redelivered=True,
                acked=previous.acked,
                sim_at=previous.sim_at,
            )
        message = BusMessage(
            message_id=message_id,
            conversation_id=conversation_id,
            sender=sender,
            recipient=recipient,
            text=text,
            envelope=envelope,
            seq=len(self.messages),
        )
        self.messages[message_id] = message
        self._in_conversation.setdefault(conversation_id, []).append(message)
        self._unacked.setdefault(recipient, {})[message_id] = message
        return message

    def pending(self, company_id: str) -> list[BusMessage]:
        return list(self._unacked.get(company_id, {}).values())

    def ack(self, message_id: str) -> None:
        message = self.messages.get(message_id)
        if message is not None:
            message.acked = True
            self._unacked.get(message.recipient, {}).pop(message_id, None)

    def redeliver(self, message_id: str) -> None:
        """Сообщение снова считается недоставленным: получатель увидит его в `pending`."""
        message = self.messages.get(message_id)
        if message is not None:
            message.acked = False
            self._unacked.setdefault(message.recipient, {})[message_id] = message

    def close(self, conversation_id: str) -> None:
        conversation = self.conversations.get(conversation_id)
        if conversation is not None:
            self._set_open(conversation, False)

    def check_agents(self, company_ids: list[str]) -> dict[str, str]:
        return {company_id: "online" for company_id in company_ids}
