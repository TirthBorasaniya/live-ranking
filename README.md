# live-ranking

A personalized Bluesky feed and the platform behind it. This version contains the first part: the collector that
stores the public event stream, and the storage layer that removes what users delete.

## What it does

- **Collects every hour of posts, edits, likes, reposts, deletes and account changes** from Bluesky's
  [Jetstream](https://bsky.network/docs/jetstream/) into Iceberg tables, one partition per hour. Recent hours come
  from the live stream, older ones from the Jetstream archive.
- **Survives crashes and gaps.** An hour is replaced as a whole and counts only once it is in the ledger. Each run
  fills the hours that are missing.
- **Removes deleted data from storage, not only from query results.** The purge rewrites the affected partitions, then
  deletes the files that no table refers to.

[docs/design.md](docs/design.md) explains the design, [DECISIONS.md](DECISIONS.md) the choices behind it.

## Quickstart

Needs [uv](https://docs.astral.sh/uv/). `collect` downloads a full hour of the network's posts and likes and prints
how much it stored.

```bash
uv sync
export LIVE_RANKING_DATA_DIR=~/live-ranking-data
uv run live-ranking collect --max-hours 1
uv run live-ranking purge --all
uv run live-ranking status
```

| Command | Purpose |
|---|---|
| `collect` | Store missing hours from the live stream, which looks back 36 hours. Needs no key. |
| `backfill --days 90` | Store older hours from the archive. Needs `JETSTREAM_API_KEY`. |
| `purge` | Apply deletes to stored hours, drop hours older than 90 days, remove unreferenced files |
| `verify --hour H` | Compare a stored hour with a second reading, from the other host or the archive |
| `status` | Show what is stored |

Commands print counts, sizes and times, never account ids or text. They stop writing at `LIVE_RANKING_MAX_GB`
(default 5).

## Data and privacy

The stream is public, but a stored copy is still personal data.

- Storage is private: a local directory only its owner can read. The repository contains no collected data.
- Deleted posts and undone likes are removed from stored files, as are the records of deleted or taken-down accounts.
- Only aggregate results are published.

## Development

```bash
uv run pytest
uv run ruff check && uv run mypy
```

The rules for deletes are tested against a plain replay of random histories. The crash tests kill a real process at
each step of a write and of a purge. The archive reader is tested on files written by the reference implementation.

## Limitations

- Storage runs on a local disk. The S3 path is not tested yet.
- The archive client is tested against a simulated host.
- The stream shows likes but not what people were shown.
- Records deleted before an hour was collected are missing from it. The Jetstream hosts drop them after some hours.
