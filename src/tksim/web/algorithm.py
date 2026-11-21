"""Варианты алгоритма ТК: оверлей JSON поверх сценария и правка живого прогона.

Файл ``carrier_algorithms.json`` лежит рядом со сценарием и в git не входит. В нём вариант
«по умолчанию» (если его сохраняли) и свои варианты тех ТК, которые правили. ТК без своего
варианта идёт по варианту по умолчанию, а когда и его нет — по встроенной схеме из
``tksim.algorithm``. Вариант, сохранённый до входа «Экспедитор запросил ставку», при чтении
получает его встроенную цепочку.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from tksim.algorithm import (
    DEFAULT_ALGORITHM,
    Algorithm,
    AlgorithmError,
    catalog,
    parse_algorithm,
    upgrade_document,
    upgrade_notes,
)
from tksim.forwarder_algorithm import ForwarderAlgorithm
from tksim.scenario import Company, Scenario, with_company_algorithm
from tksim.web.settings import SettingsError


class AlgorithmConflict(SettingsError):
    """Схему успели изменить, пока её правили в редакторе: дневной агент или другая вкладка."""


def revision(algorithm: Algorithm | ForwarderAlgorithm) -> str:
    """Отметка версии схемы: редактор шлёт её при сохранении, чтобы не затереть чужую правку."""
    text = json.dumps(algorithm.to_dict(), ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


@dataclass
class AlgorithmStore:
    default: Algorithm | None = None
    companies: dict[str, Algorithm] = field(default_factory=dict)
    # Что чтение файла прежней версии изменило в стратегии: строки для журнала прогона.
    notes: list[str] = field(default_factory=list)

    def effective(self, company_id: str) -> Algorithm:
        own = self.companies.get(company_id)
        if own is not None:
            return own
        return DEFAULT_ALGORITHM if self.default is None else self.default

    def shared(self) -> Algorithm:
        return DEFAULT_ALGORITHM if self.default is None else self.default


def algorithm_path() -> Path:
    from tksim.resources import runtime_dir

    return runtime_dir() / "carrier_algorithms.json"


def parse_document(payload: Any) -> Algorithm:
    try:
        return parse_algorithm(payload)
    except AlgorithmError as exc:
        raise SettingsError(str(exc)) from exc


def load_store(path: Path) -> AlgorithmStore:
    if not path.is_file():
        return AlgorithmStore()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SettingsError("Файл алгоритмов ТК повреждён") from exc
    if not isinstance(raw, dict):
        raise SettingsError("Файл алгоритмов ТК повреждён")
    data = cast(dict[str, Any], raw)
    companies = data.get("companies", {})
    if not isinstance(companies, dict):
        raise SettingsError("Файл алгоритмов ТК повреждён")
    store = AlgorithmStore()
    try:
        if data.get("default") is not None:
            store.default = parse_algorithm(upgrade_document(data["default"]))
            store.notes += [f"Схема ТК «по умолчанию»: {note}" for note in upgrade_notes(data["default"])]
        for company_id, payload in companies.items():
            store.companies[str(company_id)] = parse_algorithm(upgrade_document(payload))
            store.notes += [f"Схема {company_id}: {note}" for note in upgrade_notes(payload)]
    except AlgorithmError as exc:
        raise SettingsError(f"Файл алгоритмов ТК повреждён: {exc}") from exc
    return store


def write_store(path: Path, store: AlgorithmStore) -> None:
    payload: dict[str, Any] = {
        "default": None if store.default is None else store.default.to_dict(),
        "companies": {company_id: store.companies[company_id].to_dict() for company_id in sorted(store.companies)},
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)


def _carrier(scenario: Scenario, company_id: str) -> Company:
    try:
        company = scenario.find_company(company_id)
    except KeyError as exc:
        raise SettingsError("Нет такой компании") from exc
    if company.kind != "carrier":
        raise SettingsError("Алгоритм ответа на ставку есть только у ТК")
    return company


def load_algorithm_overlay(scenario: Scenario, path: Path) -> Scenario:
    """Старт и сброс прогона: каждая ТК получает свою схему; пять чисел порога в прогоне — из неё же."""
    store = load_store(path)
    for company_id in store.companies:
        _carrier(scenario, company_id)
    for company in scenario.companies:
        if company.kind == "carrier":
            scenario = with_company_algorithm(scenario, company.company_id, store.effective(company.company_id))
    return scenario


def apply_algorithm(scenario: Scenario, company_id: str, algorithm: Algorithm) -> Scenario:
    """Живой прогон: новая схема и её числа действуют на следующие решения этой ТК."""
    _carrier(scenario, company_id)
    return with_company_algorithm(scenario, company_id, algorithm)


def algorithm_payload(
    scenario: Scenario,
    store: AlgorithmStore,
    company_id: str,
    *,
    daily_agent: str | None = None,
) -> dict[str, Any]:
    """Схема ТК для редактора. ``daily_agent`` — компания, числа схемы которой меняет дневной агент."""
    company = _carrier(scenario, company_id)
    policy = company.policy
    carriers = [
        {
            "id": item.company_id,
            "name": item.name,
            "color": item.color,
            "own": item.company_id in store.companies,
        }
        for item in scenario.companies
        if item.kind == "carrier"
    ]
    return {
        "id": company.company_id,
        "name": company.name,
        "color": company.color,
        # Чья схема: редактор один на ТК и экспедиторов (``tksim.web.forwarder_algorithm``).
        "side": "carrier",
        "own": company_id in store.companies,
        "daily_agent": company_id == daily_agent,
        "revision": revision(store.effective(company_id)),
        "algorithm": store.effective(company_id).to_dict(),
        "default": store.shared().to_dict(),
        "default_saved": store.default is not None,
        "builtin": DEFAULT_ALGORITHM.to_dict(),
        "policy": {
            "carrier_offer_window_min": policy.carrier_offer_window_min,
            "carrier_offer_window_max": policy.carrier_offer_window_max,
            "carrier_stall_max_min": policy.carrier_stall_max_min,
        },
        "carriers": carriers,
        # Компании с такой же схемой: вкладки редактора и «Скопировать с».
        "peers": carriers,
        "catalog": catalog(),
    }
