"""A tension is a ratio of two distances, so both have to be the same distance.

Until 0.2.0 a contract's ``baseline_distance`` was Euclidean over the raw
position and ``TensionDetector`` measured the current distance as cosine.
``tension_percent = |current - baseline| / baseline`` then compared two scales,
and a callee that had not moved at all could exceed the 15% threshold. Both
sides now go through ``contracts.contract_distance``; these tests pin that.
"""

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

from delta_cube.cube.code_point import LEXICAL_DIMS, SEMANTIC_DIMS, STRUCTURAL_DIMS, CodePoint
from delta_cube.cube.contracts import Contract, ContractDetector, contract_distance
from delta_cube.cube.delta import DeltaTracker, create_delta
from delta_cube.cube.tension import (
    DEFAULT_TENSION_THRESHOLD,
    MIN_SAMPLES_FOR_ADAPTIVE,
    TensionDetector,
)
from delta_cube.db.schema import SCHEMA_SQL

T0 = datetime(2026, 9, 1, tzinfo=timezone.utc)


def _day(n: int) -> datetime:
    return T0 + timedelta(days=n)


def _dict_factory(cursor: sqlite3.Cursor, row: tuple) -> dict:
    return {col[0]: row[i] for i, col in enumerate(cursor.description)}


@pytest.fixture
def conn() -> sqlite3.Connection:
    c = sqlite3.connect(":memory:")
    c.row_factory = _dict_factory
    c.execute("PRAGMA foreign_keys = ON")
    c.executescript(SCHEMA_SQL)
    return c


def _point(cp_id: str, seed: int, *, scale: float = 1.0,
           lexical: np.ndarray | None = None) -> CodePoint:
    rng = np.random.default_rng(seed)
    return CodePoint(
        id=cp_id,
        file_path=f"/repo/{cp_id}.py",
        lexical=rng.random(LEXICAL_DIMS) * scale if lexical is None else lexical,
        structural=rng.random(STRUCTURAL_DIMS) * scale,
        semantic=rng.random(SEMANTIC_DIMS) * scale,
        content_hash=f"h{seed}",
        line_count=10,
        created_at=T0,
        updated_at=T0,
    )


def _store(conn: sqlite3.Connection, cp: CodePoint) -> None:
    conn.execute(
        "INSERT INTO code_points (id, file_path, lexical_features, structural_features, "
        "semantic_features, content_hash, line_count) VALUES (?,?,?,?,?,?,?)",
        (cp.id, cp.file_path, json.dumps(cp.lexical.tolist()),
         json.dumps(cp.structural.tolist()), json.dumps(cp.semantic.tolist()),
         cp.content_hash, cp.line_count),
    )
    conn.commit()


def _vocab(first_half: bool) -> np.ndarray:
    """A lexical vector that lives entirely in one half of the term space, so
    two points built from opposite halves are far apart in cosine — the metric
    is scale-invariant, and a random rescale would not move anything."""
    v = np.zeros(LEXICAL_DIMS)
    half = LEXICAL_DIMS // 2
    if first_half:
        v[:half] = 1.0
    else:
        v[half:] = 1.0
    return v


def _contract(conn: sqlite3.Connection, caller: CodePoint, callee: CodePoint) -> Contract:
    contract = Contract(
        id="c1", caller_id=caller.id, callee_id=callee.id,
        caller_path=caller.file_path, callee_path=callee.file_path,
        contract_type="import",
        baseline_distance=contract_distance(caller, callee),
        created_at=T0,
    )
    ContractDetector(conn).save_contract(contract)
    return contract


def test_the_contract_metric_is_cosine_and_not_the_euclidean_it_used_to_be():
    """Documents the bug rather than the fix: on any pair the two differ, so a
    baseline in one and a current distance in the other was never a ratio."""
    a, b = _point("a", 1), _point("b", 2)
    assert contract_distance(a, b) == pytest.approx(a.distance_to(b, method="cosine"))
    assert contract_distance(a, b) != pytest.approx(a.distance_to(b, method="euclidean"))


def test_a_callee_that_did_not_move_raises_no_tension(conn):
    caller, callee = _point("caller", 1), _point("callee", 2)
    _store(conn, caller)
    _store(conn, callee)
    _contract(conn, caller, callee)

    same = _point("callee", 2)  # identical features, "reindexed" unchanged
    same.updated_at = _day(1)
    delta = create_delta(callee, same)
    assert delta.movement_magnitude == pytest.approx(0.0)

    tensions = TensionDetector(conn, use_adaptive=False).detect_tensions(
        delta, same, {"caller": caller, "callee": callee},
    )
    assert tensions == [], "zero movement must be zero tension on any single scale"


def test_a_callee_that_moved_raises_a_tension_measured_on_the_baseline_scale(conn):
    caller = _point("caller", 1, lexical=_vocab(first_half=True))
    callee = _point("callee", 2, lexical=_vocab(first_half=True))
    _store(conn, caller)
    _store(conn, callee)
    contract = _contract(conn, caller, callee)

    moved = _point("callee", 99, lexical=_vocab(first_half=False))
    moved.updated_at = _day(1)
    delta = create_delta(callee, moved)

    detector = TensionDetector(conn, use_adaptive=False)
    tensions = detector.detect_tensions(delta, moved, {"caller": caller})
    assert len(tensions) == 1
    t = tensions[0]
    assert t.baseline_distance == pytest.approx(contract.baseline_distance)
    assert t.current_distance == pytest.approx(contract_distance(caller, moved))
    assert t.tension_magnitude == pytest.approx(abs(t.current_distance - t.baseline_distance))
    assert t.tension_percent == pytest.approx(t.tension_magnitude / t.baseline_distance)
    assert t.tension_percent >= DEFAULT_TENSION_THRESHOLD


def test_a_saved_tension_reads_back_with_the_same_percent(conn):
    caller = _point("caller", 1, lexical=_vocab(first_half=True))
    callee = _point("callee", 2, lexical=_vocab(first_half=True))
    _store(conn, caller)
    _store(conn, callee)
    _contract(conn, caller, callee)
    moved = _point("callee", 99, lexical=_vocab(first_half=False))
    moved.updated_at = _day(1)
    delta = create_delta(callee, moved)
    DeltaTracker(conn).save_delta(delta)

    detector = TensionDetector(conn, use_adaptive=False)
    (found,) = detector.detect_tensions(delta, moved, {"caller": caller})
    assert detector.save_tensions([found]) == 1
    (read,) = detector.get_tensions(status="detected")
    assert read.tension_percent == pytest.approx(found.tension_percent)
    assert read.severity == found.severity


def test_the_adaptive_threshold_falls_back_below_the_sample_floor(conn):
    callee = _point("callee", 2)
    _store(conn, callee)
    detector = TensionDetector(conn)
    tracker = DeltaTracker(conn)
    for n in range(MIN_SAMPLES_FOR_ADAPTIVE - 1):
        nxt = _point("callee", 10 + n)
        nxt.updated_at = _day(1 + n)
        tracker.save_delta(create_delta(callee, nxt))
    assert detector.get_adaptive_threshold("callee") == DEFAULT_TENSION_THRESHOLD


def test_the_adaptive_threshold_is_mean_plus_two_sigma_clamped(conn):
    """The one idea in this module that is domain-free: a per-file threshold
    from that file's own history, clamped so a file that always churns cannot
    raise it past 0.50 and a still file cannot lower it under 0.05."""
    import statistics

    callee = _point("callee", 2)
    _store(conn, callee)
    detector = TensionDetector(conn)
    tracker = DeltaTracker(conn)
    magnitudes = []
    prev = callee
    for n in range(5):
        nxt = _point("callee", 20 + n, scale=0.02)
        nxt.updated_at = _day(1 + n)
        delta = create_delta(prev, nxt)
        tracker.save_delta(delta)
        magnitudes.append(delta.movement_magnitude)
        prev = nxt
    expected = statistics.mean(magnitudes) + 2 * statistics.stdev(magnitudes)
    expected = max(0.05, min(0.50, expected))
    assert detector.get_adaptive_threshold("callee") == pytest.approx(expected)
    assert 0.05 <= detector.get_adaptive_threshold("callee") <= 0.50


def test_a_callee_that_moved_closer_is_not_reported_as_having_moved_away(conn):
    """`tension_magnitude` is absolute, so it says how far and not which way.

    Reading the current distance back as `baseline + magnitude` reported every
    change as a separation, including the ones that pulled two files together
    — wrong by twice the magnitude, and in the direction that turns a good
    refactor into the worst tension on the board.
    """
    # Caller and callee start in opposite halves of the term space: far apart.
    caller = _point("caller", 1, lexical=_vocab(first_half=True))
    callee = _point("callee", 2, lexical=_vocab(first_half=False))
    _store(conn, caller)
    _store(conn, callee)
    contract = _contract(conn, caller, callee)

    # The callee is rewritten in the caller's vocabulary: it moved CLOSER.
    moved = _point("callee", 99, lexical=_vocab(first_half=True))
    moved.updated_at = _day(1)
    delta = create_delta(callee, moved)
    DeltaTracker(conn).save_delta(delta)

    detector = TensionDetector(conn, use_adaptive=False)
    (found,) = detector.detect_tensions(delta, moved, {"caller": caller})
    assert found.current_distance < contract.baseline_distance, "it moved closer"

    assert detector.save_tensions([found]) == 1
    (read,) = detector.get_tensions(status="detected")
    assert read.current_distance == pytest.approx(found.current_distance)
    reconstructed = read.baseline_distance + read.tension_magnitude
    assert read.current_distance != pytest.approx(reconstructed), (
        "the old reconstruction would have put it here, on the wrong side"
    )


def test_a_tension_stored_before_the_column_existed_reports_no_current_distance(conn):
    """None, not a number nobody measured. The severity still reads, because
    it comes from the magnitude and the baseline, which were always stored."""
    caller = _point("caller", 1, lexical=_vocab(first_half=True))
    callee = _point("callee", 2, lexical=_vocab(first_half=True))
    _store(conn, caller)
    _store(conn, callee)
    _contract(conn, caller, callee)
    moved = _point("callee", 99, lexical=_vocab(first_half=False))
    moved.updated_at = _day(1)
    delta = create_delta(callee, moved)
    DeltaTracker(conn).save_delta(delta)

    detector = TensionDetector(conn, use_adaptive=False)
    (found,) = detector.detect_tensions(delta, moved, {"caller": caller})
    detector.save_tensions([found])
    conn.execute("UPDATE tensions SET current_distance = NULL")
    conn.commit()

    (read,) = detector.get_tensions(status="detected")
    assert read.current_distance is None
    assert read.to_dict()["current_distance"] is None
    assert read.severity in {"low", "medium", "high"}
