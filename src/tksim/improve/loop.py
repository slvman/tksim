"""Цикл: прогон, архив, комментарии, правка схемы ТК1, следующий прогон.

Стоп — прибыль ТК1 не выросла ``patience`` прогонов подряд. Рост — строго больше
предыдущего прогона. Нет правки модели — числа не подставляются, прибыль прогона
запоминается, и следующий непроросший прогон увеличивает ту же серию.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from tksim.agents.daily import (
    DAILY_COMPANY,
    DailyAgentError,
    _response_format,
    company_numbers,
    parse_patch,
    transitions,
)
from tksim.archive import (
    append_archive_comment,
    close_store,
    copy_settings,
    restrict_to_company,
    save_archive,
    save_rates_snapshot,
)
from tksim.improve.client import PROPOSAL_SYSTEM_PROMPT
from tksim.improve.comments import (
    effect_comment,
    proposal_comment,
    rub,
    run_result_comment,
    settings_comment,
    stop_comment,
)
from tksim.improve.prompt import PROPOSAL_FORMAT, build_improve_prompt, build_proposal_prompt
from tksim.improve.sim import MonthRunner, RunRequest, RunResult, add_months, scenario_with_settings
from tksim.scenario import load_scenario
from tksim.store.sqlite import Store
from tksim.web.algorithm import load_store, write_store
from tksim.world.clock import MSK, ensure_msk

LOOP_FORMAT = 1


class ImproveError(Exception):
    """Цикл не стартовал или не может продолжаться без выдуманных чисел."""


class ImproveClient(Protocol):
    def complete(
        self,
        prompt: str,
        response_format: dict[str, Any] | None = None,
        system: str | None = None,
    ) -> str:
        """Сырой JSON ответа. Ошибка — исключение, числа не меняются."""


class Runner(Protocol):
    def run(self, request: RunRequest) -> tuple[RunResult, Store]:
        """Прогон в свою базу. Дневной агент выключен."""


@dataclass(frozen=True, slots=True)
class LoopResult:
    directory: Path
    status: str
    runs: int
    best_run: int
    best_profit_rub: int
    streak: int
    comments: list[dict[str, Any]]

    def summary_line(self) -> str:
        if self.status == "patience":
            why = f"прибыль ТК1 не росла {self.streak} прогона подряд"
        elif self.status == "model":
            why = "модель не дала правку"
        else:
            why = f"достигнут предел {self.runs} прогонов"
        return (
            f"Стоп: {why}. Прогонов {self.runs}. "
            f"Лучший — {self.best_run}, прибыль {rub(self.best_profit_rub)}. "
            f"Каталог {self.directory}"
        )


def default_loop_root() -> Path:
    from tksim.resources import runtime_dir

    return runtime_dir() / "improve"


def new_loop_id(now: datetime | None = None) -> str:
    """Имя каталога: секунда старта, процесс и случайный хвост.

    Два запуска в одну секунду не делят каталог. Занятие каталога — ``reserve_loop_dir``.
    """
    moment = datetime.now(MSK) if now is None else ensure_msk(now)
    return f"{moment.strftime('loop-%Y%m%d-%H%M%S')}-{os.getpid():x}{secrets.token_hex(2)}"


def reserve_loop_dir(home: Path, loop_id: str | None, now: datetime | None = None) -> tuple[Path, str]:
    """Создать пустой каталог цикла до копирования настроек.

    Заданное имя, которое уже есть, не переиспользуется: второй процесс не пишет
    в настройки и базу первого.
    """
    home.mkdir(parents=True, exist_ok=True)
    if loop_id is not None:
        directory = home / loop_id
        try:
            directory.mkdir()
        except FileExistsError as exc:
            raise ImproveError(f"каталог цикла уже есть: {loop_id}") from exc
        return directory, loop_id
    for _ in range(8):
        name = new_loop_id(now)
        directory = home / name
        try:
            directory.mkdir()
        except FileExistsError:
            continue
        return directory, name
    raise ImproveError("не удалось занять каталог цикла")


def run_loop(
    home: Path,
    settings_src: Path,
    *,
    seed: int = 4,
    months: int = 1,
    patience: int = 3,
    max_runs: int | None = None,
    horizon: datetime | None = None,
    loop_id: str | None = None,
    runner: Runner | None = None,
    client: ImproveClient | None = None,
    emit: Callable[[str], None] | None = None,
) -> LoopResult:
    """Скопировать настройки в свой каталог и крутить прогоны, пока прибыль растёт.

    ``settings_src`` только читается. Живая база дашборда не открывается.
    """
    if patience < 1:
        raise ImproveError("patience: нужно число больше 0")
    if months < 1 and horizon is None:
        raise ImproveError("месяц: нужно число больше 0")
    if client is None:
        from tksim.improve.client import OpenAIClient

        client = OpenAIClient()
    worker = MonthRunner() if runner is None else runner
    directory, loop_name = reserve_loop_dir(home, loop_id)
    settings_dir = directory / "settings"
    copy_settings(settings_src, settings_dir)
    journal = directory / "comments.jsonl"
    start = ensure_msk(load_scenario().clock_start)
    target = start if horizon is None else ensure_msk(horizon)
    if horizon is None:
        target = add_months(start, months)
    comments: list[dict[str, Any]] = []
    runs: list[dict[str, Any]] = []
    previous_profit: int | None = None
    previous_numbers: dict[str, float] | None = None
    streak = 0
    best_profit = 0
    best_run = 0
    status = "patience"
    index = 0

    while True:
        index += 1
        scenario = scenario_with_settings(settings_dir)
        try:
            company = scenario.find_company(DAILY_COMPANY)
        except KeyError as exc:
            raise ImproveError("В сценарии нет ТК1") from exc
        if company.kind != "carrier":
            raise ImproveError("ТК1 не транспортная компания")
        numbers = {number.key: number.value for number in company_numbers(company)}
        labels = {number.key: number.label for number in company_numbers(company)}
        archive_id = f"{loop_name}-{index:03d}"
        archive_dir = directory / "archives" / f"{index:03d}"
        archive_dir.mkdir(parents=True, exist_ok=True)
        _say(emit, f"Прогон {index}: симуляция {start.isoformat()} — {target.isoformat()}, зерно {seed}.")
        try:
            result, store = worker.run(
                RunRequest(
                    seed=seed,
                    settings_dir=settings_dir,
                    log_path=archive_dir / "log.sqlite",
                    horizon=target,
                    run_id=archive_id,
                    on_day=None if emit is None else (lambda moment: _say(emit, f"  {moment:%d.%m.%Y}")),
                )
            )
        except Exception:
            shutil.rmtree(archive_dir, ignore_errors=True)
            raise
        money = result.companies.get(DAILY_COMPANY)
        if money is None:
            close_store(store)
            raise ImproveError("В итоге прогона нет ТК1")
        profit = int(money["profit_rub"])
        try:
            try:
                save_archive(
                    archive_dir,
                    archive_id=archive_id,
                    reason="improve",
                    seed=seed,
                    sim_start=result.sim_start,
                    sim_end=result.sim_end,
                    scenario_hash=result.scenario_hash,
                    rates_label=result.rates_label,
                    store=store,
                    settings_dir=settings_dir,
                    companies={DAILY_COMPANY: money},
                    source={"kind": "improve", "loop_id": loop_name, "run_index": index, "view": DAILY_COMPANY},
                )
            finally:
                close_store(store)
            restrict_to_company(
                archive_dir,
                DAILY_COMPANY,
                other_companies=result.other_companies,
                visible_cargo_ids=result.visible_cargo_ids,
                visible_truck_ids=result.visible_truck_ids,
            )
            save_rates_snapshot(archive_dir, result.rates_path)
        except Exception:
            shutil.rmtree(archive_dir, ignore_errors=True)
            raise
        result_row = run_result_comment(
            run=index,
            seed=seed,
            sim_start=result.sim_start,
            sim_end=result.sim_end,
            profit_rub=profit,
            revenue_rub=int(money["revenue_rub"]),
            cost_rub=int(money["cost_rub"]),
            deals=int(result.actions.get("deals", 0)),
            loaded_km=int(result.actions.get("loaded_km", 0)),
            empty_km=int(result.actions.get("empty_km", 0)),
        )
        _keep(journal, archive_dir, comments, result_row, emit)
        improved: bool | None = None
        if previous_profit is not None and previous_numbers is not None:
            improved = profit > previous_profit
            streak = 0 if improved else streak + 1
            effect = effect_comment(
                run=index,
                before=previous_numbers,
                after=numbers,
                labels=labels,
                before_profit=previous_profit,
                after_profit=profit,
                streak=streak,
            )
            _keep(journal, archive_dir, comments, effect, emit)
        if best_run == 0 or profit > best_profit:
            best_profit = profit
            best_run = index
            _snapshot_best(settings_dir, directory / "best", index, profit)
        runs.append(
            {
                "run": index,
                "archive_id": archive_id,
                "profit_rub": profit,
                "improved": improved,
                "settings_vs_previous": None
                if previous_numbers is None
                else transitions(previous_numbers, numbers, labels),
            }
        )
        _write_state(
            directory,
            loop_id=loop_name,
            seed=seed,
            months=months,
            patience=patience,
            status="running",
            streak=streak,
            best_run=best_run,
            best_profit=best_profit,
            runs=runs,
        )
        if streak >= patience:
            status = "patience"
            _keep(
                journal,
                archive_dir,
                comments,
                stop_comment(
                    run=index,
                    text=(
                        f"Стоп: прибыль ТК1 не выросла {patience} прогона подряд.\n\n"
                        f"Лучший — прогон {best_run}, прибыль {rub(best_profit)}. "
                        "Его настройки — в каталоге best/."
                    ),
                ),
                emit,
            )
            break
        if max_runs is not None and index >= max_runs:
            status = "max_runs"
            _keep(
                journal,
                archive_dir,
                comments,
                stop_comment(
                    run=index,
                    text=(
                        f"Стоп: достигнут предел {max_runs} прогонов.\n\n"
                        f"Лучший — прогон {best_run}, прибыль {rub(best_profit)}."
                    ),
                ),
                emit,
            )
            break
        history = [dict(row) for row in runs]
        prompt = build_improve_prompt(
            company,
            actions=result.actions,
            history=history,
            sim_start=result.sim_start,
            sim_end=result.sim_end,
        )
        try:
            raw = client.complete(prompt, _response_format(company_numbers(company)))
        except DailyAgentError as exc:
            _hold_profit(
                journal,
                archive_dir,
                comments,
                emit,
                index,
                numbers,
                labels,
                str(exc),
                directory,
                loop_id=loop_name,
                seed=seed,
                months=months,
                patience=patience,
                streak=streak,
                best_run=best_run,
                best_profit=best_profit,
                runs=runs,
            )
            previous_profit = profit
            previous_numbers = numbers
            continue
        parsed = parse_patch(_json_text(raw), company)
        if isinstance(parsed, str):
            _hold_profit(
                journal,
                archive_dir,
                comments,
                emit,
                index,
                numbers,
                labels,
                parsed,
                directory,
                loop_id=loop_name,
                seed=seed,
                months=months,
                patience=patience,
                streak=streak,
                best_run=best_run,
                best_profit=best_profit,
                runs=runs,
            )
            previous_profit = profit
            previous_numbers = numbers
            continue
        _keep(
            journal,
            archive_dir,
            comments,
            settings_comment(
                run=index,
                before=numbers,
                after=parsed.values,
                labels=labels,
                reasoning=parsed.reasoning,
                applied=True,
            ),
            emit,
        )
        if transitions(numbers, parsed.values, labels) != "числа прежние":
            _store_scheme(settings_dir / "carrier_algorithms.json", parsed.algorithm)
        _ask_proposals(client, company, result.actions, index, journal, archive_dir, comments, emit)
        previous_profit = profit
        previous_numbers = numbers
        _write_state(
            directory,
            loop_id=loop_name,
            seed=seed,
            months=months,
            patience=patience,
            status="running",
            streak=streak,
            best_run=best_run,
            best_profit=best_profit,
            runs=runs,
        )

    _write_state(
        directory,
        loop_id=loop_name,
        seed=seed,
        months=months,
        patience=patience,
        status=status,
        streak=streak,
        best_run=best_run,
        best_profit=best_profit,
        runs=runs,
    )
    return LoopResult(
        directory=directory,
        status=status,
        runs=index,
        best_run=best_run,
        best_profit_rub=best_profit,
        streak=streak,
        comments=comments,
    )


def _ask_proposals(
    client: ImproveClient,
    company: Any,
    actions: dict[str, Any],
    run: int,
    journal: Path,
    archive: Path,
    comments: list[dict[str, Any]],
    emit: Callable[[str], None] | None,
) -> None:
    """Второй запрос: список параметров в настройки. В схему не пишется и цикл не останавливает."""
    try:
        raw = client.complete(
            build_proposal_prompt(company, actions=actions),
            PROPOSAL_FORMAT,
            system=PROPOSAL_SYSTEM_PROMPT,
        )
    except DailyAgentError as exc:
        _keep(journal, archive, comments, proposal_comment(run=run, proposals=[], reasoning=str(exc), applied=False), emit)
        return
    parsed = _parse_proposals(_json_text(raw))
    if isinstance(parsed, str):
        _keep(journal, archive, comments, proposal_comment(run=run, proposals=[], reasoning=parsed, applied=False), emit)
        return
    proposals, reasoning = parsed
    _keep(
        journal,
        archive,
        comments,
        proposal_comment(run=run, proposals=proposals, reasoning=reasoning, applied=True),
        emit,
    )


def _parse_proposals(text: str) -> tuple[list[dict[str, str]], str] | str:
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return "неверная форма ответа"
    if not isinstance(data, dict) or set(data) != {"proposals", "reasoning"}:
        return "неверная форма ответа"
    reasoning = data["reasoning"]
    rows = data["proposals"]
    if not isinstance(reasoning, str) or not reasoning.strip() or not isinstance(rows, list):
        return "неверная форма ответа"
    proposals: list[dict[str, str]] = []
    for item in rows:
        if not isinstance(item, dict) or set(item) != {"name", "why"}:
            return "неверная форма ответа"
        name = item["name"]
        why = item["why"]
        if not isinstance(name, str) or not name.strip() or not isinstance(why, str) or not why.strip():
            return "неверная форма ответа"
        proposals.append({"name": name.strip(), "why": why.strip()})
    return proposals, reasoning.strip()


def _hold_profit(
    journal: Path,
    archive: Path,
    comments: list[dict[str, Any]],
    emit: Callable[[str], None] | None,
    run: int,
    numbers: dict[str, float],
    labels: dict[str, str],
    reason: str,
    directory: Path,
    *,
    loop_id: str,
    seed: int,
    months: int,
    patience: int,
    streak: int,
    best_run: int,
    best_profit: int,
    runs: list[dict[str, Any]],
) -> None:
    """Правки нет. Прибыль прогона остаётся базой: следующий непроросший месяц растит серию."""
    _keep(
        journal,
        archive,
        comments,
        settings_comment(
            run=run,
            before=numbers,
            after=numbers,
            labels=labels,
            reasoning=reason,
            applied=False,
        ),
        emit,
    )
    _write_state(
        directory,
        loop_id=loop_id,
        seed=seed,
        months=months,
        patience=patience,
        status="running",
        streak=streak,
        best_run=best_run,
        best_profit=best_profit,
        runs=runs,
    )


def _store_scheme(path: Path, algorithm: Any) -> None:
    store = load_store(path)
    store.companies[DAILY_COMPANY] = algorithm
    try:
        write_store(path, store)
    except OSError as exc:
        raise ImproveError("не удалось записать схему ТК1") from exc


def _snapshot_best(settings_dir: Path, dest: Path, run: int, profit: int) -> None:
    if dest.exists():
        for child in dest.iterdir():
            if child.is_file():
                child.unlink()
    copy_settings(settings_dir, dest)
    _write_json(dest / "note.json", {"run": run, "profit_rub": profit, "company_id": DAILY_COMPANY})


def _keep(
    journal: Path,
    archive: Path,
    comments: list[dict[str, Any]],
    comment: dict[str, Any],
    emit: Callable[[str], None] | None,
) -> None:
    comments.append(comment)
    journal.parent.mkdir(parents=True, exist_ok=True)
    with journal.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(comment, ensure_ascii=False) + "\n")
    append_archive_comment(archive, comment)
    _say(emit, str(comment["text"]))


def _write_state(
    directory: Path,
    *,
    loop_id: str,
    seed: int,
    months: int,
    patience: int,
    status: str,
    streak: int,
    best_run: int,
    best_profit: int,
    runs: list[dict[str, Any]],
) -> None:
    _write_json(
        directory / "loop.json",
        {
            "format": LOOP_FORMAT,
            "loop_id": loop_id,
            "company_id": DAILY_COMPANY,
            "seed": seed,
            "months": months,
            "patience": patience,
            "status": status,
            "streak": streak,
            "best_run": best_run,
            "best_profit_rub": best_profit,
            "runs": runs,
        },
    )


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)


def _json_text(raw: str) -> str:
    text = raw.strip()
    if text.startswith("```"):
        rest = text.split("\n", 1)
        text = rest[1] if len(rest) == 2 else text
        if text.rstrip().endswith("```"):
            text = text.rstrip()[: text.rstrip().rfind("```")]
    return text.strip()


def _say(emit: Callable[[str], None] | None, text: str) -> None:
    if emit is not None:
        emit(text)

