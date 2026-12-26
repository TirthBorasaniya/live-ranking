"""Teaches the networks of ``network.fit``. Runs as a program, with the folder that holds its input."""

import json
import sys
from itertools import pairwise
from pathlib import Path
from typing import Any

import numpy as np
import torch
from torch import Tensor, nn

THREADS = 4
ROWS_AT_ONCE = 8192


class Combine(nn.Module):
    def __init__(self, values: int, facts: int, settings: dict[str, Any], usual: float) -> None:
        super().__init__()
        self.start = nn.Parameter(torch.tensor(usual))
        self.weights = nn.Embedding(values, 1)
        self.vectors = nn.Embedding(values, settings["width"])
        nn.init.zeros_(self.weights.weight)
        nn.init.normal_(self.vectors.weight, std=0.01 if settings["pairs"] else 0.05)
        self.pairs = settings["pairs"]
        sizes = [facts * settings["width"], *settings["layers"], 1]
        steps = [nn.Linear(one, other) for one, other in pairwise(sizes)]
        self.layers = nn.ModuleList(steps if settings["layers"] else [])
        self.dropout = nn.Dropout(settings["dropout"])
        if settings["layers"]:
            # The network starts as a logistic regression, and the layers have to earn their influence.
            nn.init.zeros_(steps[-1].weight)
            nn.init.zeros_(steps[-1].bias)

    def forward(self, places: Tensor) -> Tensor:
        total: Tensor = self.start + self.weights(places)[..., 0].sum(1)
        vectors = self.vectors(places)
        if self.pairs:
            total = total + ((vectors.sum(1) ** 2) - (vectors**2).sum(1)).sum(1) / 2
        if len(self.layers):
            signal = vectors.flatten(1)
            for layer in self.layers[:-1]:
                signal = self.dropout(torch.relu(layer(signal)))
            total = total + self.layers[-1](signal)[:, 0]
        return total


def learn(rows: dict[str, Any], settings: dict[str, Any], seed: int) -> Combine:
    """Teach one network. The steps get smaller with every pass, so that the last ones do not add noise."""
    torch.manual_seed(seed)
    places = torch.from_numpy(rows["places"].astype(np.int64))
    happened, weight = (torch.from_numpy(rows[name].astype(np.float32)) for name in ("happened", "weight"))
    events, count = float((weight * happened).sum()), len(places)
    usual = float(np.log(events / (float(weight.sum()) - events)))
    network = Combine(int(rows["values"]), places.shape[1], settings, usual)
    steps = max(1, count // ROWS_AT_ONCE)
    learner = torch.optim.Adam(network.parameters(), settings["speed"])
    slower = torch.optim.lr_scheduler.CosineAnnealingLR(learner, settings["passes"] * steps)
    surprise = nn.BCEWithLogitsLoss(reduction="none")
    for _ in range(settings["passes"]):
        for chosen in torch.randperm(count).chunk(steps):
            loss = (weight[chosen] * surprise(network(places[chosen]), happened[chosen])).mean()
            size = settings["shrinkage"] * (network.weights.weight**2).sum()
            size = size + settings["vector_shrinkage"] * (network.vectors.weight**2).sum()
            learner.zero_grad(set_to_none=True)
            (loss + size / (2 * count)).backward()
            learner.step()
            slower.step()
    return network.eval()


def arrays(network: Combine) -> dict[str, Any]:
    return {name: tensor.numpy() for name, tensor in network.state_dict().items()}


def main(folder: Path) -> None:
    torch.set_num_threads(THREADS)
    torch.use_deterministic_algorithms(True)
    settings = json.loads((folder / "settings.json").read_text())
    with np.load(folder / "rows.npz") as stored:
        rows = dict(stored)
    for number in range(settings["copies"]):
        np.savez(folder / f"copy{number}.npz", **arrays(learn(rows, settings, seed=number + 1)))


if __name__ == "__main__":
    main(Path(sys.argv[1]))
