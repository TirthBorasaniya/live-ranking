"""Teaches the networks of ``towers.learn``. Runs as a program, with the folder that holds its input."""

import json
import sys
from pathlib import Path
from typing import Any

import numpy as np
import torch
from torch import Tensor, nn

THREADS = 4
CASES_AT_ONCE = 2048
# Posts of the hour that every batch adds to those that its cases like.
OTHERS_AT_ONCE = 8192
AUTHOR, LANGUAGE, MEDIA, NUMBERS = 32, 8, 8, 32


class Towers(nn.Module):
    """The same as ``towers.Towers``, which does the work once this has learned. A test compares both."""

    def __init__(self, sizes: list[int], text: int, numbers: int, width: int, layer: int) -> None:
        super().__init__()
        self.authors = nn.Embedding(sizes[0], AUTHOR)
        self.languages = nn.Embedding(sizes[1], LANGUAGE)
        self.media = nn.Embedding(sizes[2], MEDIA)
        for table in (self.authors, self.languages, self.media):
            nn.init.normal_(table.weight, std=0.05)
        self.post = _two_layers(text + AUTHOR + LANGUAGE + MEDIA, layer, width)
        self.numbers = _two_layers(numbers, NUMBERS, width + 1)
        self.reader = _two_layers(width + 1, layer, width, silent=True)
        # A reader starts as the average of the liked posts, of which older ones count a little less.
        self.same = nn.Parameter(torch.tensor(1.0))
        self.fading = nn.Parameter(torch.tensor(-3.0))

    def about(self, text: Tensor, author: Tensor, language: Tensor, media: Tensor) -> Tensor:
        parts = [text, self.authors(author), self.languages(language), self.media(media)]
        return _through(self.post, torch.cat(parts, 1))

    def posts(self, about: Tensor, numbers: Tensor) -> Tensor:
        moving = _through(self.numbers, numbers)
        return torch.cat([moving[:, :-1] + about, moving[:, -1:]], 1)

    def readers(self, about: Tensor, age: Tensor, reader: Tensor, count: int) -> Tensor:
        weight = torch.exp(-torch.exp(self.fading) * age)
        total = torch.zeros(count).index_add(0, reader, weight)
        mean = torch.zeros(count, about.shape[1]).index_add(0, reader, about * weight[:, None])
        mean = mean / total.clamp(min=1e-6)[:, None]
        likes = torch.log1p(torch.bincount(reader, minlength=count).float())[:, None]
        vectors = mean * self.same + _through(self.reader, torch.cat([mean, likes], 1))
        return torch.cat([vectors, torch.ones(count, 1)], 1)


def _two_layers(before: int, hidden: int, after: int, *, silent: bool = False) -> nn.ModuleList:
    last = nn.Linear(hidden, after)
    if silent:
        nn.init.zeros_(last.weight)
        nn.init.zeros_(last.bias)
    return nn.ModuleList([nn.Linear(before, hidden), last])


def _through(layers: nn.ModuleList, signal: Tensor) -> Tensor:
    found: Tensor = layers[1](torch.relu(layers[0](signal)))
    return found


def learn(rows: dict[str, Tensor], settings: dict[str, Any], seed: int = 1) -> Towers:
    """Teach the networks to tell what a reader liked next from other posts of the same hour."""
    torch.manual_seed(seed)
    towers = Towers(
        rows["sizes"].tolist(),
        rows["text"].shape[1],
        rows["numbers"].shape[1],
        settings["width"],
        settings["layer"],
    )
    hours = [_Hour(rows, number) for number in range(len(rows["cases_of_hour"]))]
    learner = torch.optim.AdamW(towers.parameters(), settings["speed"], weight_decay=1e-4)
    slower = torch.optim.lr_scheduler.CosineAnnealingLR(
        learner, settings["passes"] * sum(hour.batches for hour in hours)
    )
    for _ in range(settings["passes"]):
        parts = [(hour, part) for hour in hours for part in torch.randperm(hour.cases).chunk(hour.batches)]
        for number in torch.randperm(len(parts)).tolist():
            hour, cases = parts[number]
            loss = hour.loss(towers, cases, settings["without_author"])
            learner.zero_grad(set_to_none=True)
            loss.backward()
            learner.step()
            slower.step()
    return towers.eval()


class _Hour:
    """The cases and the posts of one hour."""

    def __init__(self, rows: dict[str, Tensor], number: int) -> None:
        def part(name: str, sizes: Tensor) -> Tensor:
            ends = sizes.cumsum(0)
            return rows[name][ends[number] - sizes[number] : ends[number]]

        def of_cases(counts: Tensor) -> Tensor:
            """Add up what the cases of each hour have."""
            hour = torch.arange(len(rows["cases_of_hour"])).repeat_interleave(rows["cases_of_hour"])
            return torch.zeros(len(rows["cases_of_hour"]), dtype=torch.int64).index_add(0, hour, counts)

        self.rows = rows
        self.post, self.numbers, self.share = (
            part(name, rows["posts_of_hour"]) for name in ("post", "numbers", "share")
        )
        self.answers, self.likes = (part(name, rows["cases_of_hour"]) for name in ("answers", "likes"))
        self.answer = part("answer", of_cases(rows["answers"]))
        self.liked, self.age = (part(name, of_cases(rows["likes"])) for name in ("liked_post", "liked_age"))
        self.first_answer = self.answers.cumsum(0) - self.answers
        self.first_like = self.likes.cumsum(0) - self.likes
        self.cases, self.pool = len(self.answers), int(rows["pool"][number])
        self.batches = len(torch.arange(self.cases).chunk(max(1, self.cases // CASES_AT_ONCE)))

    def loss(self, towers: Towers, cases: Tensor, without_author: float) -> Tensor:
        """Return how surprising a right answer of each case is among the other posts of the batch."""
        counts = self.answers[cases]
        chosen = self.answer[self.first_answer[cases] + (torch.rand(len(cases)) * counts).long()]
        others = torch.randint(len(self.post), (OTHERS_AT_ONCE,))
        offered = torch.unique(torch.cat([chosen, others]))
        reader, place = _ranges(self.first_like[cases], self.likes[cases])
        liked = self.liked[place]
        # Every post is described once, however often it comes up.
        used, where = torch.unique(torch.cat([self.post[offered], liked]), return_inverse=True)
        author = self.rows["author"][used] * (torch.rand(len(used)) >= without_author)
        text = self.rows["text"][used].float() / self.rows["scale"]
        about = towers.about(text, author, self.rows["language"][used], self.rows["media"][used].long())
        posts = towers.posts(about[where[: len(offered)]], self.numbers[offered])
        readers = towers.readers(about[where[len(offered) :]], self.age[place], reader, len(cases))
        # A post comes up with the chance of its share among the answers, or as one of the others.
        often = len(cases) * self.share[offered] + OTHERS_AT_ONCE / self.pool
        scores = readers @ posts.T - torch.log(-torch.expm1(-often)).float()
        right = torch.searchsorted(offered, chosen)
        # Other right answers of a case are no wrong ones, and what the reader liked before is not offered.
        row, answer = _ranges(self.first_answer[cases], counts)
        hidden = torch.zeros_like(scores, dtype=torch.bool)
        _mark(hidden, row, self.answer[answer], offered)
        order = torch.argsort(self.post[offered])
        _mark(hidden, reader, liked, self.post[offered][order], order)
        hidden[torch.arange(len(cases)), right] = False
        return nn.functional.cross_entropy(scores.masked_fill(hidden, -torch.inf), right)


def _ranges(first: Tensor, count: Tensor) -> tuple[Tensor, Tensor]:
    """Return for each number in some ranges in which range it is, and the number."""
    row = torch.arange(len(count)).repeat_interleave(count)
    return row, torch.arange(len(row)) - (count.cumsum(0) - count)[row] + first[row]


def _mark(marks: Tensor, row: Tensor, value: Tensor, columns: Tensor, order: Tensor | None = None) -> None:
    """Mark the column of each value in its row. ``columns`` are the values of the columns, in order."""
    place = torch.searchsorted(columns, value).clamp(max=len(columns) - 1)
    found = columns[place] == value
    place = place if order is None else order[place]
    marks[row[found], place[found]] = True


def main(folder: Path) -> None:
    torch.set_num_threads(THREADS)
    torch.use_deterministic_algorithms(True)
    settings = json.loads((folder / "settings.json").read_text())
    with np.load(folder / "rows.npz") as stored:
        rows = {name: torch.from_numpy(values) for name, values in stored.items()}
    towers = learn(rows, settings)
    np.savez(folder / "towers.npz", **{name: each.numpy() for name, each in towers.state_dict().items()})


if __name__ == "__main__":
    main(Path(sys.argv[1]))
