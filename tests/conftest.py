from __future__ import annotations

import json
import signal
from dataclasses import replace
from pathlib import Path

import pytest

from tksim.algorithm import DEFAULT_ALGORITHM, Algorithm, default_document
from tksim.scenario import Scenario, load_scenario
from tksim.world.engine import WorldEngine

# Один тест не должен держать CI десятки минут; интеграционные прогоны тоже исполняются.
# Потолок цены — верхняя средняя ATI, часто около +14 % к средней, а не +40 %.
# Груз дольше остаётся в поиске, день симуляции тяжелее: запас к прежним 150 с.
_TEST_DEADLINE_S = 480


@pytest.fixture(autouse=True)
def isolated_user_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Тесты не читают и не переписывают локальные оверлеи пользователя и не вызывают платную модель."""
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("XAI_API_KEY", raising=False)
    monkeypatch.delenv("TKSIM_HOME", raising=False)
    settings = tmp_path / "system_settings.json"
    companies = tmp_path / "company_settings.json"
    algorithms = tmp_path / "carrier_algorithms.json"
    # И псевдонимы сессии, и исходные функции: восстановление прогона импортирует пути
    # из модулей настроек, а не из session.
    monkeypatch.setattr("tksim.web.settings.system_settings_path", lambda: settings)
    monkeypatch.setattr("tksim.web.company_settings.company_settings_path", lambda: companies)
    monkeypatch.setattr("tksim.web.algorithm.algorithm_path", lambda: algorithms)
    monkeypatch.setattr("tksim.web.session.system_settings_path", lambda: settings)
    monkeypatch.setattr("tksim.web.session.default_company_settings_path", lambda: companies)
    monkeypatch.setattr("tksim.web.session.default_algorithm_path", lambda: algorithms)
    archive = tmp_path / "saved_runs.sqlite"
    monkeypatch.setattr("tksim.web.archive.saved_runs_path", lambda: archive)
    monkeypatch.setattr("tksim.web.session.saved_runs_path", lambda: archive)
    monkeypatch.setattr("tksim.web.__main__.saved_runs_path", lambda: archive)


@pytest.fixture
def position_value_off(isolated_user_settings: None, tmp_path: Path) -> Path:
    """Тест прежней механики: в схеме ТК «по умолчанию» учёт ценности города выключен явно.

    Новое правило проверяют свои тесты (``test_exit_outlook.py``). Здесь оно меняло бы ход недели,
    на котором тест смотрит совсем другое: строки журнала, порядок реплик.
    """
    document = default_document()
    document["params"]["position_value_share_pct"] = 0.0
    path = tmp_path / "carrier_algorithms.json"
    path.write_text(json.dumps({"default": document, "companies": {}}, ensure_ascii=False), encoding="utf-8")
    return path


@pytest.fixture
def wait_cost_off(isolated_user_settings: None, tmp_path: Path) -> Path:
    """Тест прежней механики: в схеме ТК «по умолчанию» поправка на скопление машин выключена явно.

    Поправку проверяет ``test_wait_cost.py``. Здесь она сдвигала бы порог и с ним порядок реплик,
    на котором тест смотрит другое: состояния брони в журнале и карточке груза.
    """
    document = default_document()
    document["params"]["wait_day_cost"] = 0.0
    path = tmp_path / "carrier_algorithms.json"
    path.write_text(json.dumps({"default": document, "companies": {}}, ensure_ascii=False), encoding="utf-8")
    return path


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item: pytest.Item):
    def _alarm(signum: int, frame: object) -> None:
        raise TimeoutError(f"{item.nodeid} дольше {_TEST_DEADLINE_S} с")

    previous = signal.signal(signal.SIGALRM, _alarm)
    signal.alarm(_TEST_DEADLINE_S)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


# Логические тесты держат цену груза около 10 000 ₽ на Москве—Казани (830 км в обе стороны).
# Боевые 75/77/79 ₽/км туда не подставляются: иначе порог уезжает к ~68 000 ₽.
LOGIC_RUB_PER_KM = 10_000 / 830
# Прежняя доля 0,80 от этой ₽/км, уже абсолютными рублями: экономика тестов не прыгает на боевые 60.
LOGIC_EMPTY_RUB_PER_KM = 0.8 * LOGIC_RUB_PER_KM


# Числа схемы ТК в боевых рублях (тысячи ₽ в сутки) и ожидаемая ставка ТК вместо средней ATI:
# в условной экономике тестов логики выключены. Значение — «выключено» для этого числа.
BATTLE_NUMBERS: dict[str, float | bool] = {
    "route_day_min": 0.0,
    "wait_day_cost": 0.0,
    "position_expected_rate": False,
}


def logic_flow(flow: Algorithm, keep: tuple[str, ...] = ()) -> Algorithm:
    """Схема ТК для тестов логики: норма круга, стоимость суток ожидания и ожидаемая ставка выключены явно.

    Норма и стоимость ожидания заданы в боевых рублях, а круг в условной экономике приносит
    одну-две тысячи: с нормой не прошёл бы ни один, а ожидание перевесило бы ценность города.
    Ценность города тесты логики считают по самой средней ATI: с ожидаемой ставкой все их числа
    сдвинулись бы на долю, которая к проверяемому правилу не относится. Норму проверяет
    ``test_route_score.py``, поправку на скопление машин — ``test_wait_cost.py``, ожидаемую
    ставку — ``test_expected_rate.py``: там число задаёт сам тест, и его имя стоит в ``keep``.
    """
    off = {name: value for name, value in BATTLE_NUMBERS.items() if name not in keep}
    return replace(flow, params=replace(flow.params, **off))


# Встроенная схема ТК в условной экономике: её и держит ТК, которой тест схему не менял.
LOGIC_ALGORITHM = logic_flow(DEFAULT_ALGORITHM)


def with_second_leg_lift(engine: WorldEngine, carrier_id: str, pct: float = 20.0) -> None:
    """У одной ТК включена «Прибавка второго плеча» — дополнительное ограничение, по умолчанию 0."""
    engine.scenario = replace(
        engine.scenario,
        companies=tuple(
            replace(company, second_leg_profit_lift_pct=pct) if company.company_id == carrier_id else company
            for company in engine.scenario.companies
        ),
    )


def home_start(scenario: Scenario) -> Scenario:
    """Машины в доме ТК; у ТК в тестах логики одна ₽/км, Москва—Казань стоит 10 000 ₽.

    Порожний километр — те же 80 % логической ставки, уже абсолютными ₽/км у каждой ТК.
    Норма круга и стоимость суток ожидания — тоже боевые рубли, в условной экономике они выключены;
    ценность города там считается по самой средней ATI.
    """
    companies = tuple(
        replace(
            company,
            cost_rub_per_km=LOGIC_RUB_PER_KM,
            empty_cost_rub_per_km=LOGIC_EMPTY_RUB_PER_KM,
            algorithm=logic_flow(company.flow),
        )
        if company.kind == "carrier"
        else company
        for company in scenario.companies
    )
    return replace(
        scenario,
        policy=replace(scenario.policy, start_trucks="home"),
        companies=companies,
    )


@pytest.fixture(scope="session")
def scenario() -> Scenario:
    return home_start(load_scenario())


@pytest.fixture
def engine(scenario: Scenario, tmp_path: Path) -> WorldEngine:
    world = WorldEngine(scenario, seed=7, db_path=tmp_path / "sim.sqlite")
    yield world
    world.close()
