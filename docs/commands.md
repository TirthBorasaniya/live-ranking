# Commands

Every command prints one JSON object and logs to the error output. `--help` explains the options.

## live-ranking

Data goes to the folder in `LIVE_RANKING_DATA_DIR`, or to the store on AWS with `--bucket`. The commands print counts,
sizes and times, never account ids or text. They stop writing at `LIVE_RANKING_MAX_GB` (default 5).

| Command | Purpose |
|---|---|
| `collect` | Store missing hours from the live stream, which looks back 36 hours. Needs no key. |
| `backfill --days 90` | Store older hours from the archive. Needs `JETSTREAM_API_KEY`. `--dry-run` only says how much there is to download. |
| `purge` | Apply deletes to stored hours, drop hours older than 90 days, remove unreferenced files |
| `rank` | Publish a new list of popular posts |
| `serve --publisher DID --contact HANDLE` | Answer requests for the feeds on this computer. `--ranker URL` adds the personal one. Needs a random text in `LIVE_RANKING_READER_KEY`. |
| `verify --hour H` | Compare a stored hour with a second reading, from the other host or the archive |
| `status` | Show what is stored |
| `parity --start H --hours 3` | Compute the features of stored hours with both engines and compare them |
| `publish`, `withdraw` | Announce the feed on Bluesky, or remove it |
| `preferences` | Say whether readers like their own list more than the popular one. Needs 200 readers who favour one of them. |
| `forget DID` | Remove everything recorded about one reader |

## ad-bidding

These need the optional packages: `uv sync --extra models`. The logs are in the folder in `AD_BIDDING_DATA`, or in
`--data-dir`.

| Command | Purpose |
|---|---|
| `fetch` | Download the logs (1.3 GB) and check them |
| `load` | Do that, store them as Parquet files, and compare the ads and clicks with the published counts |
| `leak` | Show that the user tags in the logs give the clicks away |
| `parity --start 2013-06-12` | Compute the features of training days with both engines and compare them |
| `compare` | Compare four kinds of click models on days before the test days, and choose one |
| `strategies` | Compare four ways to bid on the same days, and choose one |
| `speed` | Measure how long a bid takes, from the request to the answer, at rising load |
| `rehearse` | Do the final test on the last training days |
| `test` | The final test on the last days of the logs. It ran once and refuses to run again. |

## bluesky-ranker

These compare ways to order Bluesky posts for one reader, by the [protocol](ranker-protocol.md). They need the optional
packages and the hours from 7 to 10 December 2026 in `LIVE_RANKING_DATA_DIR` (`live-ranking backfill --hour ...`). What
they learn stays in the folder `ranker` next to these hours. The last seven are about the live ranking.

| Command | Purpose |
|---|---|
| `describe` | Download the text model (531 MB) and describe the posts of the open days by it |
| `shared-likes` | Choose how to follow people who liked the same posts, and measure what a longer memory brings |
| `known-authors` | Choose how to show new posts of authors whom the reader liked |
| `towers` | Teach the two towers and choose their settings |
| `ranker` | Teach the ranker, choose its model, and compare all methods |
| `without-towers` | Test whether the ranker needs the two towers |
| `freshness` | Compare counters from the Flink job with hourly ones. Needs Java. |
| `rehearse` | Do the final test on the settings day. Needs Java. |
| `test` | The final test on 11 December 2026. It ran once and refuses to run again. |
| `live` | Compare the answers of the live ranking with the SQL, for moments of the settings day |
| `live-speed` | Measure the memory, speed and restart of the live ranking with a full day in memory |
| `live-stream` | Follow the live stream for some minutes, read them again, and compare the live state with the SQL. Needs no stored hours. |
| `teach` | Let a model learn from the live ranker's own answers, and keep it if it beats shared likes on the next day |
| `live-feed` | Measure the personal feed from the request to the answer, while the live stream comes in and the ranker stops |
| `serve` | Follow the live stream and rank for the feed service on this computer. Without a copy of the state it begins a day back, which means 10 GB. `--look-back 1` begins an hour back. |
| `show HANDLE` | Read the last day of the stream (10 GB) into memory, and show the list for one account on a local page, next to the popular posts. Ends after two hours and stores nothing. |

## Results files

`--write results/NAME.json` keeps the result of an `ad-bidding` or `bluesky-ranker` command, or of
`live-ranking parity`. This only works from committed code, and the file names the commit.
