"""A result may only be written if the commit it names can produce it again."""

import json
from pathlib import Path

import pytest

from live_ranking import results


@pytest.fixture
def answers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """What git says about a repository in ``tmp_path``."""
    found = {"--show-toplevel": str(tmp_path.resolve()), "status": "", "HEAD": "c0ffee"}

    def git(_root: Path, *arguments: str) -> str:
        return next(answer for word, answer in found.items() if word in arguments)

    monkeypatch.setattr(results, "_git", git)
    return found


def test_a_result_names_the_commit_that_it_was_started_with(tmp_path: Path, answers: dict[str, str]) -> None:
    file = tmp_path / "results/a.json"
    origin = results.origin(file)
    answers["HEAD"] = "later"
    results.write(file, origin, {"clicks": 3})
    written = json.loads(file.read_text())
    assert written["result"] == {"clicks": 3}
    assert written["made_with"]["commit"] == "c0ffee"


def test_uncommitted_code_makes_no_result(tmp_path: Path, answers: dict[str, str]) -> None:
    answers["status"] = "M src/model.py"
    with pytest.raises(results.NotReproducible, match=r"commit these changes first: M src/model\.py"):
        results.origin(tmp_path / "results/a.json")


@pytest.mark.parametrize("place", ["a.json", "docs/a.json", "part/results/a.json"])
def test_results_lie_in_one_folder(tmp_path: Path, answers: dict[str, str], place: str) -> None:
    with pytest.raises(results.NotReproducible, match="is not in the folder results"):
        results.origin(tmp_path / place)


def test_a_folder_without_git_is_refused(tmp_path: Path) -> None:
    with pytest.raises(results.NotReproducible, match="not a git repository"):
        results.origin(tmp_path / "results/a.json")
