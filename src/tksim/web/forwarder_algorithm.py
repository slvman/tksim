"""Варианты алгоритма экспедитора: оверлей JSON поверх сценария и правка живого прогона.

Файл ``forwarder_algorithms.json`` лежит рядом с ``carrier_algorithms.json`` и в git не входит.
В нём вариант «по умолчанию» (если его сохраняли) и свои варианты тех экспедиторов, которые
правили. Экспедитор без своего варианта идёт по варианту по умолчанию, а когда и его нет —
по встроенной схеме из ``tksim.forwarder_algorithm``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from tksim.algorithm import AlgorithmError
from tksim.forwarder_algorithm import (
    DEFAULT_ALGORITHM,
    INHERITED,
    ForwarderAlgorithm,
    catalog,
    parse_algorithm,
    upgrade_document,
    upgrade_notes,
)
from tksim.scenario import Company, Scenario, with_forwarder_algorithm
from tksim.web.algorithm import revision
from tksim.web.settings import SettingsError

SIDE = "forwarder"


@dataclass
class ForwarderStore:
    default: ForwarderAlgorithm | None = None
    companies: dict[str, ForwarderAlgorithm] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    def effective(self, company_id: str) -> ForwarderAlgorithm:
        own = self.companies.get(company_id)
        return self.shared() if own is None else own

    def shared(self) -> ForwarderAlgorithm:
        return DEFAULT_ALGORITHM if self.default is None else self.default


def forwarder_algorithm_path(carrier_path: Path) -> Path:
    """Файл схем экспедиторов — рядом с файлом схем ТК."""
    return carrier_path.with_name("forwarder_algorithms.json")


def parse_document(payload: Any) -> ForwarderAlgorithm:
    try:
        return parse_algorithm(payload)
    except AlgorithmError as exc:
        raise SettingsError(str(exc)) from exc


def load_store(path: Path) -> ForwarderStore:
    if not path.is_file():
        return ForwarderStore()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SettingsError("Файл алгоритмов экспедиторов повреждён") from exc
    if not isinstance(raw, dict):
        raise SettingsError("Файл алгоритмов экспедиторов повреждён")
    data = cast(dict[str, Any], raw)
    companies = data.get("companies", {})
    if not isinstance(companies, dict):
        raise SettingsError("Файл алгоритмов экспедиторов повреждён")
    store = ForwarderStore()
    try:
        if data.get("default") is not None:
            store.notes += [f"Схема экспедитора «по умолчанию»: {note}" for note in upgrade_notes(data["default"])]
            store.default = parse_algorithm(upgrade_document(data["default"]))
        for company_id, payload in companies.items():
            store.notes += [f"Схема {company_id}: {note}" for note in upgrade_notes(payload)]
            store.companies[str(company_id)] = parse_algorithm(upgrade_document(payload))
    except AlgorithmError as exc:
        raise SettingsError(f"Файл алгоритмов экспедиторов повреждён: {exc}") from exc
    return store


def write_store(path: Path, store: ForwarderStore) -> None:
    payload: dict[str, Any] = {
        "default": None if store.default is None else store.default.to_dict(),
        "companies": {company_id: store.companies[company_id].to_dict() for company_id in sorted(store.companies)},
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)


def _forwarder(scenario: Scenario, company_id: str) -> Company:
    try:
        company = scenario.find_company(company_id)
    except KeyError as exc:
        raise SettingsError("Нет такой компании") from exc
    if company.kind != "forwarder":
        raise SettingsError("Схема переговоров с ТК есть только у экспедитора")
    return company


def load_overlay(scenario: Scenario, path: Path) -> Scenario:
    """Старт и сброс прогона: каждый экспедитор получает свою схему."""
    store = load_store(path)
    for company_id in store.companies:
        _forwarder(scenario, company_id)
    for company in scenario.companies:
        if company.kind == "forwarder":
            scenario = with_forwarder_algorithm(scenario, company.company_id, store.effective(company.company_id))
    return scenario


def apply_algorithm(scenario: Scenario, company_id: str, algorithm: ForwarderAlgorithm) -> Scenario:
    """Живой прогон: новая схема действует на следующие решения этого экспедитора."""
    _forwarder(scenario, company_id)
    return with_forwarder_algorithm(scenario, company_id, algorithm)


def algorithm_payload(scenario: Scenario, store: ForwarderStore, company_id: str) -> dict[str, Any]:
    """Схема экспедитора для редактора. Формат тот же, что у схемы ТК; ``side`` говорит, чья она."""
    company = _forwarder(scenario, company_id)
    peers = [
        {
            "id": item.company_id,
            "name": item.name,
            "color": item.color,
            "own": item.company_id in store.companies,
        }
        for item in scenario.companies
        if item.kind == "forwarder"
    ]
    return {
        "id": company.company_id,
        "name": company.name,
        "color": company.color,
        "side": SIDE,
        "own": company_id in store.companies,
        "daily_agent": False,
        "revision": revision(store.effective(company_id)),
        "algorithm": store.effective(company_id).to_dict(),
        "default": store.shared().to_dict(),
        "default_saved": store.default is not None,
        "builtin": DEFAULT_ALGORITHM.to_dict(),
        # Числа компании для пустых чисел блоков: «как в настройках компании».
        "policy": {key: getattr(company.policy, key) for key in INHERITED},
        "peers": peers,
        "catalog": catalog(),
    }
