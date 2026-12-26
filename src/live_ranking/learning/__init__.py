"""Models that predict how likely an event is, from what is known before it.

They learn from tables with a text column for each fact and, for trees, a column for each number.
``logistic``, ``trees`` and ``network`` hold one kind of model each. All of them answer with log-odds.
``calibration`` corrects the level of the predictions as outcomes become known, and ``measures`` compares
models.

This needs the optional packages: "uv sync --extra models".
"""
