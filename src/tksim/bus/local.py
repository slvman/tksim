"""Локальная шина. Доставка в том же тике. У компании не больше лимита открытых диалогов."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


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
    envelope: dict | None
    redelivered: bool = False
    acked: bool = False
    sim_at: datetime | None = None


@dataclass
class LocalBus:
    dialog_limit: int = 10
    conversations: dict[str, Conversation] = field(default_factory=dict)
    messages: dict[str, BusMessage] = field(default_factory=dict)
    _seq: int = 0

    def open_count(self, company_id: str) -> int:
        return sum(
            1
            for item in self.conversations.values()
            if item.open and company_id in {item.forwarder_id, item.carrier_id}
        )

    def find(self, forwarder_id: str, carrier_id: str, cargo_id: str) -> Conversation | None:
        for item in self.conversations.values():
            if item.forwarder_id == forwarder_id and item.carrier_id == carrier_id and item.cargo_id == cargo_id:
                return item
        return None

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
        if self.open_count(forwarder_id) >= self.dialog_limit or self.open_count(carrier_id) >= self.dialog_limit:
            return None
        if existing is not None:
            existing.open = True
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
        return conversation

    def send(
        self,
        *,
        conversation_id: str,
        sender: str,
        recipient: str,
        text: str,
        envelope: dict | None,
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
        )
        self.messages[message_id] = message
        return message

    def pending(self, company_id: str) -> list[BusMessage]:
        return [
            message
            for message in self.messages.values()
            if message.recipient == company_id and not message.acked
        ]

    def ack(self, message_id: str) -> None:
        message = self.messages.get(message_id)
        if message is not None:
            message.acked = True

    def close(self, conversation_id: str) -> None:
        conversation = self.conversations.get(conversation_id)
        if conversation is not None:
            conversation.open = False

    def check_agents(self, company_ids: list[str]) -> dict[str, str]:
        return {company_id: "online" for company_id in company_ids}
