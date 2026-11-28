"""
Temporal feature extractor for code files using Git history.

Extracts 5 temporal features from git history (no external API costs):

1. file_age: Days since first commit (normalized to 365 days)
2. change_frequency: Commits in last 90 days (normalized to 30)
3. author_diversity: Unique authors (normalized to 10)
4. days_since_change: Days since last modification (normalized to 90)
5. stability_score: Inverse of change frequency (stable files score higher)

These features help identify:
- Hot spots (frequently changed files)
- Stale code (old, unchanged files)
- Ownership patterns (single vs shared ownership)
"""

import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np

from delta_cube.utils.logger import get_logger

logger = get_logger(__name__)

# Feature dimension
TEMPORAL_DIMS = 5


def extract_temporal_features(file_path: str) -> np.ndarray:
    """
    Extract temporal features from git history.

    Args:
        file_path: Absolute path to the code file.

    Returns:
        NumPy array of 5 normalized temporal features.
    """
    features = {
        "file_age": 0.0,
        "change_frequency": 0.0,
        "author_diversity": 0.0,
        "days_since_change": 0.0,
        "stability_score": 1.0,  # Default to stable if no git history
    }

    path = Path(file_path)
    if not path.exists():
        return np.array(list(features.values()), dtype=np.float64)

    # Find git repository root
    repo_root = _find_git_root(path)
    if not repo_root:
        logger.debug(f"No git repository found for {file_path}")
        return np.array(list(features.values()), dtype=np.float64)

    # Get relative path from repo root
    try:
        relative_path = path.relative_to(repo_root)
    except ValueError:
        return np.array(list(features.values()), dtype=np.float64)

    # Extract git history
    history = _get_git_history(repo_root, str(relative_path))

    if not history["commits"]:
        return np.array(list(features.values()), dtype=np.float64)

    now = datetime.now()

    # 1. File age (days since first commit, normalized to 365 days)
    if history["first_commit_date"]:
        age_days = (now - history["first_commit_date"]).days
        features["file_age"] = min(age_days / 365.0, 1.0)

    # 2. Change frequency (commits in last 90 days, normalized to 30)
    recent_commits = sum(
        1 for date in history["commit_dates"]
        if (now - date).days <= 90
    )
    features["change_frequency"] = min(recent_commits / 30.0, 1.0)

    # 3. Author diversity (unique authors, normalized to 10)
    features["author_diversity"] = min(len(history["authors"]) / 10.0, 1.0)

    # 4. Days since last change (normalized to 90 days - older = lower score)
    if history["last_commit_date"]:
        days_since = (now - history["last_commit_date"]).days
        # Invert so recent changes score higher
        features["days_since_change"] = max(0, 1.0 - (days_since / 90.0))

    # 5. Stability score (inverse of change frequency)
    # Files that change rarely are more stable
    features["stability_score"] = 1.0 - features["change_frequency"]

    return np.array(list(features.values()), dtype=np.float64)


def _find_git_root(path: Path) -> Path | None:
    """Find the git repository root for a given path."""
    current = path if path.is_dir() else path.parent

    while current != current.parent:
        if (current / ".git").exists():
            return current
        current = current.parent

    return None


#: How long a loaded history is trusted before HEAD is asked again. A commit
#: made between two tool calls must be seen; one made during a single index
#: pass need not be, and asking every call would bring the process spawns back.
_HISTORY_TTL_S = 5.0

#: The one-pass read walks the whole history, so it is bounded; past this the
#: per-file reads below take over (each is bounded by its own timeout).
_BULK_TIMEOUT_S = 120

class _RepoHistory:
    """Every commit of one repository, read with a single ``git log``.

    ``touch[name]`` lists the commits (newest first, as indexes into `commits`)
    that touched `name`; ``renamed_to[name]`` lists ``(commit, old_name)`` for
    the commits that created `name` by renaming `old_name`. That is enough to
    follow a file across renames the way ``git log --follow`` does, without a
    process per file.
    """

    def __init__(self, head: str):
        self.head = head
        self.commits: list[tuple[datetime | None, str]] = []
        self.touch: dict[str, list[int]] = {}
        self.renamed_to: dict[str, list[tuple[int, str]]] = {}
        self.memo: dict[str, dict[str, Any]] = {}

    def history_for(self, relative_path: str) -> dict[str, Any] | None:
        """The history of one path, or None when the log never mentions it."""
        if relative_path in self.memo:
            return self.memo[relative_path]
        if relative_path not in self.touch:
            return None
        seen: list[int] = []
        name, floor = relative_path, 0
        for _ in range(64):  # a rename chain, bounded
            renames = [r for r in self.renamed_to.get(name, []) if r[0] >= floor]
            cut, old = min(renames) if renames else (None, None)
            seen.extend(i for i in self.touch.get(name, []) if i >= floor and (cut is None or i <= cut))
            if cut is None:
                break
            name, floor = old, cut + 1
        result = _summarise([self.commits[i] for i in seen])
        self.memo[relative_path] = result
        return result


def _summarise(commits: list[tuple[datetime | None, str]]) -> dict[str, Any]:
    result: dict[str, Any] = {
        "commits": list(range(len(commits))),
        "commit_dates": sorted(d for d, _ in commits if d is not None),
        "authors": {a for _, a in commits},
        "first_commit_date": None,
        "last_commit_date": None,
    }
    if result["commit_dates"]:
        result["first_commit_date"] = result["commit_dates"][0]
        result["last_commit_date"] = result["commit_dates"][-1]
    return result


#: repo root -> (history or None when it could not be read, when HEAD was last checked)
_histories: dict[str, tuple[_RepoHistory | None, float]] = {}


def _parse_date(date_str: str) -> datetime | None:
    try:
        return datetime.fromisoformat(date_str.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _git_head(repo_root: Path) -> str | None:
    try:
        out = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() or None if out.returncode == 0 else None


def _load_repo_history(repo_root: Path, head: str) -> _RepoHistory | None:
    """One ``git log --name-status -M`` over the whole history, or None if it fails."""
    try:
        out = subprocess.run(
            ["git", "-c", "core.quotepath=false", "-C", str(repo_root), "log",
             "--format=%x01%aI|%an", "--name-status", "-M"],
            capture_output=True, text=True, timeout=_BULK_TIMEOUT_S, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None

    history = _RepoHistory(head)
    current = -1
    for line in out.stdout.split("\n"):
        if line.startswith("\x01"):
            date_str, _, author = line[1:].partition("|")
            history.commits.append((_parse_date(date_str), author))
            current += 1
        elif line and current >= 0:
            fields = line.split("\t")
            if len(fields) >= 3 and fields[0][:1] in ("R", "C"):
                old, new = fields[1], fields[2]
                if fields[0][0] == "R":
                    history.renamed_to.setdefault(new, []).append((current, old))
                names = [new] + ([old] if fields[0][0] == "R" else [])
            else:
                names = fields[1:2]
            for name in names:
                touched = history.touch.setdefault(name, [])
                if not touched or touched[-1] != current:
                    touched.append(current)
    return history


def _repo_history(repo_root: Path) -> _RepoHistory | None:
    """The cached one-pass history of `repo_root`, reloaded when HEAD moved."""
    key = str(repo_root)
    cached, checked_at = _histories.get(key, (None, float("-inf")))
    if time.monotonic() - checked_at < _HISTORY_TTL_S:
        return cached
    head = _git_head(repo_root)
    if head is None:
        loaded = None
    elif cached is not None and cached.head == head:
        loaded = cached
    else:
        loaded = _load_repo_history(repo_root, head)
    _histories[key] = (loaded, time.monotonic())
    return loaded


def _get_git_history(repo_root: Path, relative_path: str) -> dict[str, Any]:
    """
    Get git history for a file.

    Served from one ``git log`` per repository (see `_RepoHistory`) rather than
    one ``git log --follow`` process per file: on a 2,900-file index that was
    ~5,000 process spawns, most of the time of an index. A path the single log
    never names (untracked, or a name git quoted) still gets its own read.

    Returns:
        Dictionary with commits, dates, and authors.
    """
    repo = _repo_history(repo_root)
    if repo is not None:
        found = repo.history_for(relative_path)
        if found is not None:
            return found
    result = _git_history_one_file(repo_root, relative_path)
    if repo is not None:
        repo.memo[relative_path] = result
    return result


def _git_history_one_file(repo_root: Path, relative_path: str) -> dict[str, Any]:
    """``git log --follow`` for one path: the fallback for what the bulk read missed."""
    result = {
        "commits": [],
        "commit_dates": [],
        "authors": set(),
        "first_commit_date": None,
        "last_commit_date": None,
    }
    try:
        output = subprocess.run(
            ["git", "-C", str(repo_root), "log", "--follow", "--format=%H|%aI|%an",
             "--", relative_path],
            capture_output=True, text=True, timeout=10,
        )
        if output.returncode != 0:
            return result
        commits = []
        for line in output.stdout.strip().split("\n"):
            parts = line.split("|")
            if len(parts) >= 3:
                result["commits"].append(parts[0])
                commits.append((_parse_date(parts[1]), parts[2]))
        summary = _summarise(commits)
        summary["commits"] = result["commits"]
        return summary
    except subprocess.TimeoutExpired:
        logger.warning(f"Git history timeout for {relative_path}")
    except Exception as e:
        logger.debug(f"Error getting git history for {relative_path}: {e}")
    return result


def get_feature_names() -> list[str]:
    """Return names of temporal features in order."""
    return [
        "file_age",
        "change_frequency",
        "author_diversity",
        "days_since_change",
        "stability_score",
    ]


def get_hot_files(features_by_path: dict[str, np.ndarray], threshold: float = 0.5) -> list[str]:
    """
    Get files with high change frequency (hot spots).

    Args:
        features_by_path: Dictionary mapping file paths to temporal features.
        threshold: Minimum change_frequency to be considered "hot".

    Returns:
        List of file paths sorted by change frequency.
    """
    hot_files = []

    for path, features in features_by_path.items():
        change_freq = features[1]  # change_frequency index
        if change_freq >= threshold:
            hot_files.append((path, change_freq))

    hot_files.sort(key=lambda x: x[1], reverse=True)
    return [path for path, _ in hot_files]


def get_stale_files(features_by_path: dict[str, np.ndarray], threshold: float = 0.2) -> list[str]:
    """
    Get files that haven't been changed recently (stale code).

    Args:
        features_by_path: Dictionary mapping file paths to temporal features.
        threshold: Maximum days_since_change to NOT be considered stale.

    Returns:
        List of stale file paths sorted by staleness.
    """
    stale_files = []

    for path, features in features_by_path.items():
        days_score = features[3]  # days_since_change index (inverted, so low = stale)
        if days_score <= threshold:
            stale_files.append((path, days_score))

    stale_files.sort(key=lambda x: x[1])
    return [path for path, _ in stale_files]
