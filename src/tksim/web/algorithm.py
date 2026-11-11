"""Варианты алгоритма ТК: оверлей JSON поверх сценария и правка живого прогона.

Файл ``carrier_algorithms.json`` лежит рядом со сценарием и в git не входит. В нём вариант
«по умолчанию» (если его сохраняли) и свои варианты тех ТК, которые правили. ТК без своего
варианта идёт по варианту по умолчанию, а когда и его нет — по встроенной схеме из
``tksim.algorithm``. Вариант, сохранённый до входа «Экспедитор запросил ставку», при чтении
получает его встроенную цепочку.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast

from tksim.algorithm import (
    DEFAULT_ALGORITHM,
    TUNING_KEYS,
    Algorithm,
    AlgorithmError,
    catalog,
    parse_algorithm,
    upgrade_document,
)
from tksim.scenario import CarrierTuning, Company, Scenario, with_company_algorithm
from tksim.web.settings import SettingsError


@dataclass
class AlgorithmStore:
    default: Algorithm | None = None
    companies: dict[str, Algorithm] = field(default_factory=dict)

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
        for company_id, payload in companies.items():
            store.companies[str(company_id)] = parse_algorithm(upgrade_document(payload))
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
    """Старт и сброс прогона: каждая ТК получает свою схему и стартовые пять чисел порога из неё."""
    store = load_store(path)
    for company_id in store.companies:
        _carrier(scenario, company_id)
    for company in scenario.companies:
        if company.kind != "carrier":
            continue
        algorithm = store.effective(company.company_id)
        scenario = with_company_algorithm(
            scenario,
            company.company_id,
            None if algorithm is DEFAULT_ALGORITHM else algorithm,
            tuning=CarrierTuning(**algorithm.params.tuning()),
        )
    return scenario


def apply_algorithm(scenario: Scenario, company_id: str, algorithm: Algorithm) -> Scenario:
    """Живой прогон: новая схема действует на следующие решения этой ТК.

    Пять чисел порога в прогоне может менять дневной агент. Поэтому в прогон уходят
    только те из них, которые эта правка действительно изменила; остальные остаются
    такими, какими их оставил агент. Со сброса прогона стартуют числа схемы.
    """
    company = _carrier(scenario, company_id)
    before = company.flow.params.tuning()
    after = algorithm.params.tuning()
    changed = {key: after[key] for key in TUNING_KEYS if after[key] != before[key]}
    tuning = replace(company.tuning, **changed) if changed else None
    return with_company_algorithm(
        scenario,
        company_id,
        None if algorithm is DEFAULT_ALGORITHM else algorithm,
        tuning=tuning,
    )


def algorithm_payload(scenario: Scenario, store: AlgorithmStore, company_id: str) -> dict[str, Any]:
    company = _carrier(scenario, company_id)
    policy = company.policy
    return {
        "id": company.company_id,
        "name": company.name,
        "color": company.color,
        "own": company_id in store.companies,
        "algorithm": store.effective(company_id).to_dict(),
        "default": store.shared().to_dict(),
        "default_saved": store.default is not None,
        "builtin": DEFAULT_ALGORITHM.to_dict(),
        # Что сейчас в прогоне: у ТК с дневным агентом эти пять чисел могут отличаться от схемы.
        "live_tuning": company.tuning.as_dict(),
        "policy": {
            "carrier_offer_window_min": policy.carrier_offer_window_min,
            "carrier_offer_window_max": policy.carrier_offer_window_max,
            "carrier_stall_max_min": policy.carrier_stall_max_min,
        },
        "carriers": [
            {
                "id": item.company_id,
                "name": item.name,
                "color": item.color,
                "own": item.company_id in store.companies,
            }
            for item in scenario.companies
            if item.kind == "carrier"
        ],
        "catalog": catalog(),
    }
