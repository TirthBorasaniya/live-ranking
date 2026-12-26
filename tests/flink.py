"""Skips the tests with Flink where the job has not been built."""

import os

import pytest

from live_ranking.features import stream

# On a build server they must run.
needs_job = pytest.mark.skipif(
    not (stream.FOLDER / "streaming.jar").exists() and "CI" not in os.environ,
    reason='needs "mvn -f streaming package"',
)
