from __future__ import annotations

from tksim.bus.local import LocalBus


def _send(bus: LocalBus, conversation_id: str, sender: str, recipient: str, text: str):
    return bus.send(conversation_id=conversation_id, sender=sender, recipient=recipient, text=text, envelope=None)


def test_open_and_closed_counters_follow_start_close_and_reopen() -> None:
    bus = LocalBus(dialog_limit=2)
    first = bus.start(forwarder_id="Эксп1", carrier_id="ТК1", cargo_id="C-1", title="a")
    second = bus.start(forwarder_id="Эксп1", carrier_id="ТК2", cargo_id="C-2", title="b")
    assert (bus.open_count("Эксп1"), bus.open_count("ТК1"), bus.open_count("ТК2")) == (2, 1, 1)
    assert bus.start(forwarder_id="Эксп1", carrier_id="ТК3", cargo_id="C-3", title="c") is None
    assert bus.start(forwarder_id="Эксп1", carrier_id="ТК1", cargo_id="C-1", title="a") is first

    bus.close(first.conversation_id)
    bus.close(first.conversation_id)
    assert (bus.open_count("Эксп1"), bus.open_count("ТК1"), bus.closed_count) == (1, 0, 1)
    assert bus.find("Эксп1", "ТК1", "C-1") is first

    reopened = bus.start(forwarder_id="Эксп1", carrier_id="ТК1", cargo_id="C-1", title="a")
    assert reopened is first and first.open
    assert (bus.open_count("Эксп1"), bus.closed_count) == (2, 0)
    assert bus.conversations_for_cargo("C-2") == [second]


def test_messages_are_indexed_by_conversation_and_pending_keeps_order() -> None:
    bus = LocalBus()
    first = bus.start(forwarder_id="Эксп1", carrier_id="ТК1", cargo_id="C-1", title="a")
    second = bus.start(forwarder_id="Эксп1", carrier_id="ТК1", cargo_id="C-2", title="b")
    one = _send(bus, first.conversation_id, "Эксп1", "ТК1", "1")
    two = _send(bus, second.conversation_id, "Эксп1", "ТК1", "2")
    three = _send(bus, first.conversation_id, "Эксп1", "ТК1", "3")
    assert [m.text for m in bus.messages_in(first.conversation_id)] == ["1", "3"]
    assert [m.seq for m in (one, two, three)] == [0, 1, 2]
    assert [m.message_id for m in bus.pending("ТК1")] == [one.message_id, two.message_id, three.message_id]

    bus.ack(two.message_id)
    assert [m.message_id for m in bus.pending("ТК1")] == [one.message_id, three.message_id]
    bus.redeliver(two.message_id)
    assert [m.message_id for m in bus.pending("ТК1")] == [one.message_id, three.message_id, two.message_id]
    assert bus.pending("Эксп1") == []
