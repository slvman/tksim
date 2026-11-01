"""Один локальный прогон: LocalBus, снимок ставок или демо, журнал для экрана."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path

from tksim.labels import label
from tksim.rates.snapshot import open_default_provider
from tksim.scenario import load_scenario
from tksim.sim.runner import WorldSim
from tksim.web.feed import cargo_card, dialog_detail, dialogs_seq, list_dialogs
from tksim.web.snapshot import build_snapshot
from tksim.world.engine import WorldEngine

class LiveSession:
    def __init__(self, db_path: Path, *, seed: int) -> None:
        self.db_path = Path(db_path)
        self.seed = seed
        self._lock = threading.Lock()
        self.subscribers: list[asyncio.Queue] = []
        self._boot()

    def _boot(self) -> None:
        scenario = load_scenario()
        self.engine = WorldEngine(scenario, seed=self.seed, db_path=self.db_path, bus_mode="local")
        provider = open_default_provider()
        self.sim = WorldSim(self.engine, provider, seed=self.seed)
        self.tick_seconds = scenario.tick_seconds
        self.journal: list[dict] = []
        self._seq = 0
        self._cargo_state: dict[str, str] = {}
        self._offer_state: dict[str, str] = {}
        self._deals: set[str] = set()
        self._truck_state: dict[str, str] = {}
        self._bus_seen: set[str] = set()
        self._remember()

    def close(self) -> None:
        with self._lock:
            self.engine.close()

    def tick(self, real_seconds: float) -> None:
        with self._lock:
            self.sim.tick(real_seconds)
            self._capture()

    def step(self) -> bool:
        with self._lock:
            was_paused = self.engine.clock.paused
            self.engine.pause()
            moved = self.sim.step()
            self._capture()
            if not was_paused:
                self._append("clock", [], "Пауза", {"paused": True})
            return moved

    def reset(self) -> None:
        with self._lock:
            self.engine.close()
            for suffix in ("", "-wal", "-shm", "-journal"):
                Path(f"{self.db_path}{suffix}").unlink(missing_ok=True)
            self._boot()
            self._append("clock", [], "Сброс прогона", {"seed": self.seed})

    def snapshot(self) -> dict:
        with self._lock:
            payload = build_snapshot(self.sim)
            payload["journal_seq"] = self._seq
            payload["dialogs_seq"] = dialogs_seq(self.sim)
            return payload

    def dialogs(self, *, company: str | None, cargo: str | None) -> list[dict]:
        with self._lock:
            return list_dialogs(self.sim, company=company, cargo=cargo)

    def dialog(self, conversation_id: str) -> dict | None:
        with self._lock:
            return dialog_detail(self.sim, conversation_id)

    def cargo(self, cargo_id: str) -> dict | None:
        with self._lock:
            events = [item for item in self.journal if item["detail"].get("cargo_id") == cargo_id]
            return cargo_card(self.sim, cargo_id, events)

    def events(self, *, company: str | None, kind: str | None, limit: int) -> list[dict]:
        with self._lock:
            rows = self.journal
            if company:
                rows = [item for item in rows if not item["companies"] or company in item["companies"]]
            if kind:
                rows = [item for item in rows if item["type"] == kind]
            return list(reversed(rows[-limit:]))

    def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=1)
        with self._lock:
            self.subscribers.append(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        with self._lock:
            if queue in self.subscribers:
                self.subscribers.remove(queue)

    def publish(self, payload: dict) -> None:
        with self._lock:
            queues = list(self.subscribers)
        for queue in queues:
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(payload)
            except asyncio.QueueFull:
                continue

    def set_speed(self, accel: int) -> None:
        with self._lock:
            self.engine.set_accel(accel)
            self._append("clock", [], f"Скорость ×{accel}", {"accel": accel})

    def pause(self) -> None:
        with self._lock:
            self.engine.pause()
            self._append("clock", [], "Пауза", {"paused": True})

    def resume(self) -> None:
        with self._lock:
            self.engine.resume()
            self._append("clock", [], "Пуск", {"paused": False})

    def _remember(self) -> None:
        self._cargo_state = {cargo.cargo_id: cargo.state for cargo in self.sim.cargos.values()}
        self._offer_state = {offer.offer_id: offer.state for offer in self.sim.offers.values()}
        self._deals = set(self.sim.deals)
        self._truck_state = {truck.truck_id: truck.state for truck in self.engine.trucks.values()}
        self._bus_seen = set(self.sim.bus.messages)

    def _capture(self) -> None:
        for cargo in self.sim.cargos.values():
            previous = self._cargo_state.get(cargo.cargo_id)
            if previous == cargo.state:
                continue
            title = f"Груз {cargo.cargo_id} {cargo.origin}→{cargo.dest}: {label(cargo.state)}"
            companies = list(cargo.visibility)
            if cargo.owner_company_id and cargo.owner_company_id not in companies:
                companies.append(cargo.owner_company_id)
            self._append(
                "cargo",
                companies,
                title,
                {
                    "cargo_id": cargo.cargo_id,
                    "state": cargo.state,
                    "previous": previous,
                    "origin": cargo.origin,
                    "dest": cargo.dest,
                    "price_rub": cargo.price_rub,
                    "shared": cargo.shared,
                    "owner": cargo.owner_company_id,
                },
            )
            self._cargo_state[cargo.cargo_id] = cargo.state
        for raise_ in self.sim.price_raises:
            cargo = self.sim.cargos.get(raise_.cargo_id)
            if cargo is None:
                continue
            companies = list(cargo.visibility)
            if cargo.owner_company_id and cargo.owner_company_id not in companies:
                companies.append(cargo.owner_company_id)
            self._append(
                "cargo",
                companies,
                f"Груз {cargo.cargo_id} {cargo.origin}→{cargo.dest}: ставка {round(raise_.previous_rub)} → {round(raise_.price_rub)} ₽",
                {
                    "cargo_id": cargo.cargo_id,
                    "origin": cargo.origin,
                    "dest": cargo.dest,
                    "previous_price_rub": raise_.previous_rub,
                    "price_rub": raise_.price_rub,
                },
                sim_at=raise_.sim_at,
            )
        self.sim.price_raises.clear()
        for offer in self.sim.offers.values():
            if self._offer_state.get(offer.offer_id) == offer.state:
                continue
            self._append(
                "offer",
                [offer.forwarder_id, offer.carrier_id],
                f"Предложение {offer.offer_id}: {label(offer.state)}",
                {
                    "offer_id": offer.offer_id,
                    "state": offer.state,
                    "reason": offer.reason,
                    "cargo_id": offer.cargo_id,
                    "rate_rub": offer.rate_rub,
                    "truck_id": offer.truck_id,
                    "forwarder_id": offer.forwarder_id,
                    "carrier_id": offer.carrier_id,
                },
            )
            self._offer_state[offer.offer_id] = offer.state
        for cargo_id, deal in self.sim.deals.items():
            if cargo_id in self._deals:
                continue
            self._append(
                "deal",
                [deal.customer_id, deal.carrier_id],
                f"Сделка {deal.deal_id} {label(deal.kind)}",
                {
                    "deal_id": deal.deal_id,
                    "kind": deal.kind,
                    "cargo_id": deal.cargo_id,
                    "truck_id": deal.truck_id,
                    "customer_id": deal.customer_id,
                    "carrier_id": deal.carrier_id,
                    "price_rub": deal.customer_price_rub,
                },
            )
            self._deals.add(cargo_id)
        for truck in self.engine.trucks.values():
            if self._truck_state.get(truck.truck_id) == truck.state:
                continue
            self._append(
                "truck",
                [truck.company_id],
                f"{truck.truck_id} {label(truck.state)} {truck.city}",
                {
                    "truck_id": truck.truck_id,
                    "state": truck.state,
                    "city": truck.city,
                    "cargo_id": truck.cargo_id,
                    "company_id": truck.company_id,
                },
            )
            self._truck_state[truck.truck_id] = truck.state
        for message in self.sim.bus.messages.values():
            if message.message_id in self._bus_seen:
                continue
            self._bus_seen.add(message.message_id)
            envelope = message.envelope or {}
            if envelope.get("type") != "status":
                continue
            phase = envelope.get("status")
            deal_id = envelope.get("deal_id")
            cargo_id = None
            offer_id = envelope.get("offer_id")
            if offer_id:
                offer = self.sim.offers.get(str(offer_id))
                if offer is not None:
                    cargo_id = offer.cargo_id
            title = f"A2A {label(phase)} · {deal_id}"
            self._append(
                "status",
                [message.sender, message.recipient],
                title,
                {
                    "cargo_id": cargo_id,
                    "deal_id": deal_id,
                    "status": phase,
                    "offer_id": offer_id,
                    "conversation_id": message.conversation_id,
                    "sender": message.sender,
                    "recipient": message.recipient,
                },
                sim_at=message.sim_at,
            )

    def _append(self, kind: str, companies: list[str], title: str, detail: dict, sim_at=None) -> None:
        self._seq += 1
        moment = self.engine.clock.now if sim_at is None else sim_at
        self.journal.append(
            {
                "id": self._seq,
                "sim_at": moment.isoformat(),
                "type": kind,
                "companies": companies,
                "title": title,
                "detail": detail,
            }
        )
        if len(self.journal) > 2000:
            self.journal = self.journal[-2000:]
