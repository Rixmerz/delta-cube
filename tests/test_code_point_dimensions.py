"""A point of the wrong length is a point from another build, not a short one.

`_normalize_vectors` used to zero-pad the shorter vector so the two could be
compared. The padding reads as "this file has none of those features" when the
truth is that nobody measured them, and the dimension count has moved in this
repo's own history — the schema comments described 50 lexical and 8 structural
floats while the code wrote 65 and 16. Every distance across that boundary came
back plausible and wrong, with nothing raised and nothing logged.

Same defect as the contract metric, one layer down: two things that are not
comparable, compared anyway, producing a number a caller acts on.
"""

from datetime import datetime, timezone

import numpy as np
import pytest

from delta_cube.cube.code_point import (
    LEXICAL_DIMS,
    SEMANTIC_DIMS,
    STRUCTURAL_DIMS,
    TOTAL_DIMS,
    CodePoint,
    DimensionMismatch,
)


def _point(cp_id: str, *, lexical_dims: int = LEXICAL_DIMS) -> CodePoint:
    rng = np.random.default_rng(len(cp_id))
    now = datetime(2026, 9, 20, tzinfo=timezone.utc)
    return CodePoint(
        id=cp_id,
        file_path=f"/repo/{cp_id}.py",
        lexical=rng.random(lexical_dims),
        structural=rng.random(STRUCTURAL_DIMS),
        semantic=rng.random(SEMANTIC_DIMS),
        content_hash="h",
        line_count=10,
        created_at=now,
        updated_at=now,
    )


def test_two_points_from_this_build_compare_normally():
    a, b = _point("a"), _point("b")
    assert a.position.shape == (TOTAL_DIMS,)
    assert 0.0 <= a.distance_to(b) <= 2.0
    assert a.euclidean_distance_to(b) >= 0.0


@pytest.mark.parametrize("method", ["cosine", "euclidean"])
def test_a_point_from_an_older_build_is_refused_not_padded(method):
    current = _point("current")
    legacy = _point("legacy", lexical_dims=50)  # the count the schema once described
    with pytest.raises(DimensionMismatch):
        current.distance_to(legacy, method=method)


def test_the_refusal_names_both_sizes_and_the_remedy():
    """A refusal a reader cannot act on gets worked around."""
    current = _point("current")
    legacy = _point("legacy", lexical_dims=50)
    with pytest.raises(DimensionMismatch) as excinfo:
        current.similarity_to(legacy)
    message = str(excinfo.value)
    assert str(TOTAL_DIMS) in message
    assert "cube_index_directory" in message


def test_the_axis_comparison_follows_the_same_rule():
    """`_cosine_distance` carried its own copy of the padding, so fixing one
    place would have left half the call sites quietly padding."""
    current = _point("current")
    legacy = _point("legacy", lexical_dims=50)
    with pytest.raises(DimensionMismatch):
        current.distance_in_axis(legacy, "lexical")
    # An axis both builds agree on still answers.
    assert current.distance_in_axis(legacy, "semantic") >= 0.0
