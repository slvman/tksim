"""Груз симуляции. channel=exchange сюда не ставится.

channel, source, vat_basis, demo зарезервированы под биржу (фаза 4): симуляция их не читает.
Отдельного окна погрузки нет: груз можно погрузить в любой момент рабочего дня до снятия.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from tksim.cargo.ladder import Ladder


@dataclass
class Cargo:
    cargo_id: str
    owner_company_id: str | None
    visibility: tuple[str, ...]
    shared: bool
    channel: str
    origin: str
    dest: str
    origin_city_id: int
    dest_city_id: int
    weight_t: float
    body_type: str
    created_at: datetime
    price_rub: float | None
    source: str
    vat_basis: str
    demo: bool
    ladder: Ladder | None
    volume_m3: int = 82
    state: str = "new"
    close_reason: str | None = None
    claims: list[Claim] = field(default_factory=list)
    # Момент последней смены состояния или ставки. Пусто — груз ещё не менялся после появления.
    updated_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class Claim:
    company_id: str
    ready_at: datetime
    claimed_at: datetime


def claim_winner(claims: list[Claim]) -> Claim | None:
    """Ближайшая погрузка. При равенстве остаётся тот, кто заявил раньше по списку."""
    if not claims:
        return None
    best = claims[0]
    for claim in claims[1:]:
        if (claim.ready_at, claim.claimed_at) < (best.ready_at, best.claimed_at):
            best = claim
    return best
