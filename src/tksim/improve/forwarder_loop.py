"""Цикл: прогон, архив, комментарии, правка схемы Эксп1, следующий прогон.

Стоп — признанная прибыль Эксп1 не выросла ``patience`` прогонов подряд. Рост — строго
больше предыдущего прогона. Нет правки модели — числа не подставляются, прибыль прогона
запоминается, и следующий непроросший прогон увеличивает ту же серию.
Каталог цикла — ``improve-forwarder/``, не ``improve/`` цикла ТК1.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from tksim.agents.daily import DailyAgentError, transitions
from tksim.archive import (
    close_store,
    copy_settings,
    restrict_to_company,
    save_archive,
    save_rates_snapshot,
)
from tksim.improve.comments import (
    effect_comment,
    proposal_comment,
    rub,
    run_result_comment,
    settings_comment,
    stop_comment,
)
from tksim.improve.forwarder_prompt import (
    PROPOSAL_FORMAT,
    PROPOSAL_SYSTEM,
    SCHEME_SYSTEM,
    ParsedScheme,
    build_improve_prompt,
    build_proposal_prompt,
    company_numbers,
    labels_map,
    parse_patch,
    response_format,
    values_map,
)
from tksim.improve.loop import (
    ImproveClient,
    ImproveError,
    Runner,
    _json_text,
    _keep,
    _parse_proposals,
    _say,
    _write_json,
    reserve_loop_dir,
)
from tksim.improve.sim import MonthRunner, RunRequest, add_months, scenario_with_settings
from tksim.scenario import load_scenario
from tksim.web.forwarder_algorithm import load_store, write_store
from tksim.world.clock import ensure_msk

COMPANY_ID = "Эксп1"
LOOP_FORMAT = 1
PROFIT_LABEL = "Признанная прибыль"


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
            why = f"признанная прибыль {COMPANY_ID} не росла {self.streak} прогона подряд"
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

    return runtime_dir() / "improve-forwarder"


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
    """Скопировать настройки в свой каталог и крутить прогоны, пока прибыль Эксп1 растёт.

    ``settings_src`` только читается. Каталог ``improve/`` цикла ТК1 и живая база дашборда
    не открываются.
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
            company = scenario.find_company(COMPANY_ID)
        except KeyError as exc:
            raise ImproveError("В сценарии нет Эксп1") from exc
        if company.kind != "forwarder":
            raise ImproveError("Эксп1 не экспедитор")
        numbers = values_map(company)
        labels = labels_map(company)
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
                    company_id=COMPANY_ID,
                )
            )
        except Exception:
            shutil.rmtree(archive_dir, ignore_errors=True)
            raise
        money = result.companies.get(COMPANY_ID)
        if money is None:
            close_store(store)
            raise ImproveError("В итоге прогона нет Эксп1")
        profit = int(money["profit_rub"])
        try:
            try:
                save_archive(
                    archive_dir,
                    archive_id=archive_id,
                    reason="improve-forwarder",
                    seed=seed,
                    sim_start=result.sim_start,
                    sim_end=result.sim_end,
                    scenario_hash=result.scenario_hash,
                    rates_label=result.rates_label,
                    store=store,
                    settings_dir=settings_dir,
                    companies={COMPANY_ID: money},
                    source={
                        "kind": "improve-forwarder",
                        "loop_id": loop_name,
                        "run_index": index,
                        "view": COMPANY_ID,
                    },
                )
            finally:
                close_store(store)
            restrict_to_company(
                archive_dir,
                COMPANY_ID,
                other_companies=result.other_companies,
                visible_cargo_ids=result.visible_cargo_ids,
                visible_truck_ids=result.visible_truck_ids,
                side="forwarder",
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
            company=COMPANY_ID,
            profit_label=PROFIT_LABEL,
            mileage=False,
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
                company=COMPANY_ID,
                profit_label=PROFIT_LABEL,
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
                        f"Стоп: признанная прибыль {COMPANY_ID} не выросла {patience} прогона подряд.\n\n"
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
            raw = client.complete(prompt, response_format(company_numbers(company)), system=SCHEME_SYSTEM)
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
                company=COMPANY_ID,
            ),
            emit,
        )
        if transitions(numbers, parsed.values, labels) != "числа прежние":
            _store_scheme(settings_dir / "forwarder_algorithms.json", parsed)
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
            system=PROPOSAL_SYSTEM,
        )
    except DailyAgentError as exc:
        _keep(
            journal,
            archive,
            comments,
            proposal_comment(run=run, proposals=[], reasoning=str(exc), applied=False, company=COMPANY_ID),
            emit,
        )
        return
    parsed = _parse_proposals(_json_text(raw))
    if isinstance(parsed, str):
        _keep(
            journal,
            archive,
            comments,
            proposal_comment(run=run, proposals=[], reasoning=parsed, applied=False, company=COMPANY_ID),
            emit,
        )
        return
    proposals, reasoning = parsed
    _keep(
        journal,
        archive,
        comments,
        proposal_comment(run=run, proposals=proposals, reasoning=reasoning, applied=True, company=COMPANY_ID),
        emit,
    )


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
            company=COMPANY_ID,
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


def _store_scheme(path: Path, parsed: ParsedScheme) -> None:
    """Свой вариант Эксп1. Вариант по умолчанию и схемы других экспедиторов не трогаются."""
    store = load_store(path)
    store.companies[COMPANY_ID] = parsed.algorithm
    try:
        write_store(path, store)
    except OSError as exc:
        raise ImproveError("не удалось записать схему Эксп1") from exc


def _snapshot_best(settings_dir: Path, dest: Path, run: int, profit: int) -> None:
    if dest.exists():
        for child in dest.iterdir():
            if child.is_file():
                child.unlink()
    copy_settings(settings_dir, dest)
    _write_json(dest / "note.json", {"run": run, "profit_rub": profit, "company_id": COMPANY_ID})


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
            "company_id": COMPANY_ID,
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

