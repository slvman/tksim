"""Миграции сохранённых схем сохраняют стадии и намеренно отключённые встречные."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tksim.agents.carrier import CarrierAgent
from tksim.algorithm import VERSION, Algorithm, default_document, parse_algorithm
from tksim.web.algorithm import load_store


def _version_four() -> dict[str, Any]:
    document = default_document()
    gone = {node["id"] for node in document["nodes"] if node["type"] in {"same_tick_round", "close_same_tick"}}
    document["nodes"] = [node for node in document["nodes"] if node["id"] not in gone]
    document["edges"] = [edge for edge in document["edges"] if edge["from"] not in gone and edge["to"] not in gone]
    document["edges"].append({"from": "quote", "port": "no", "to": "quote_no"})
    document["version"] = 4
    return document


def _node(document: dict[str, Any], node_id: str) -> dict[str, Any]:
    return next(node for node in document["nodes"] if node["id"] == node_id)


def _relink(document: dict[str, Any], source: str, port: str, target: str) -> None:
    edge = next(edge for edge in document["edges"] if edge["from"] == source and edge["port"] == port)
    edge["to"] = target


def _load_variants(tmp_path: Path, document: dict[str, Any]) -> tuple[Algorithm, Algorithm]:
    # До обновления оба варианта валидны; проверяем настоящий путь загрузки файла.
    parse_algorithm(document)
    path = tmp_path / "algorithms.json"
    path.write_text(json.dumps({"default": document, "companies": {"ТК1": document}}), encoding="utf-8")
    store = load_store(path)
    assert store.default is not None
    assert store.default.to_dict()["version"] == VERSION
    return store.default, store.companies["ТК1"]


@pytest.mark.parametrize("node_id,decline_id", [("passes", "passes_no"), ("recheck", "recheck_no"), ("after", "after_no")])
@pytest.mark.parametrize("legacy_wait", [False, True])
def test_same_tick_migration_keeps_checks_after_waits_and_proposals(
    tmp_path: Path, node_id: str, decline_id: str, legacy_wait: bool,
) -> None:
    document = _version_four()
    _node(document, node_id)["type"] = "covers_quote"
    if legacy_wait:
        _node(document, "wait").update(type="wait_window", params={})
        # Старый отдельный вход окна переносится на выход ожидания при разборе.
        document["nodes"].append({"id": "closed", "type": "window_closed", "x": 40, "y": 560})
        for edge in document["edges"]:
            if edge["from"] == "wait":
                edge["from"] = "closed"
    for algorithm in _load_variants(tmp_path, document):
        check = algorithm.node(node_id)
        quote = algorithm.node("quote")
        assert check is not None and quote is not None
        assert algorithm.follow(check, "no") == algorithm.node(decline_id)
        inserted = algorithm.follow(quote, "no")
        assert inserted is not None and inserted.type == "same_tick_round"
        assert sum(node.type == "same_tick_round" for node in algorithm.nodes) == 1


@pytest.mark.parametrize("stage", ["window", "legacy_window", "deal"])
def test_same_tick_migration_keeps_a_check_shared_by_arrival_and_another_stage(tmp_path: Path, stage: str) -> None:
    document = _version_four()
    if stage in {"window", "legacy_window"}:
        _relink(document, "start", "next", "instant")
        _relink(document, "instant", "yes", "quote")
        _relink(document, "wait", "next", "quote")
        _relink(document, "quote", "yes", "ready_late")
        if stage == "legacy_window":
            _node(document, "wait").update(type="wait_window", params={})
    else:
        _relink(document, "proposal", "next", "quote")
        _relink(document, "quote", "yes", "quote_no")
    before = parse_algorithm(document)
    for algorithm in _load_variants(tmp_path, document):
        # Одна и та же проверка достижима из обеих стадий: её общую ветку нельзя сужать до ARRIVAL.
        assert algorithm == before


@pytest.mark.parametrize("version", [3, 4])
@pytest.mark.parametrize("reason", ["auto", "low_rate"])
def test_migration_preserves_disabled_counters(tmp_path: Path, version: int, reason: str) -> None:
    document = _version_four()
    document["version"] = version
    _node(document, "quote_no")["params"]["reason"] = reason
    document["edges"] = [edge for edge in document["edges"] if edge["from"] != "quote_no"]
    for algorithm in _load_variants(tmp_path, document):
        decline = algorithm.node("quote_no")
        quote = algorithm.node("quote")
        assert decline is not None and quote is not None
        assert algorithm.follow(decline, "next") is None
        assert not CarrierAgent._names_counter(algorithm, decline, "low_rate")
        # Новая миграция при этом выполняется: отказ остаётся за проверкой круга этого тика.
        inserted = algorithm.follow(quote, "no")
        assert inserted is not None and inserted.type == "same_tick_round"
        assert algorithm.follow(inserted, "no") == decline
