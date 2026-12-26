# live-ranking

A personalized Bluesky feed and the platform behind it. This version collects the public event stream, removes what
users delete, and serves a first feed: the posts people like most right now, in the reader's languages. It records
what readers are shown, which is what later ranking models will learn from.

## What it does

- **Collects every hour of posts, edits, likes, reposts, deletes and account changes** from Bluesky's
  [Jetstream](https://bsky.network/docs/jetstream/) into Iceberg tables, one partition per hour. Recent hours come
  from the live stream, older ones from the Jetstream archive.
- **Survives crashes and gaps.** An hour is replaced as a whole and counts only once it is in the ledger. Each run
  fills the hours that are missing.
- **Removes deleted data from storage, not only from query results.** The purge rewrites the affected partitions, then
  deletes the files that no table refers to.
- **Serves a feed** through Bluesky's feed protocol. Every list is checked against Bluesky's moderation labels before
  it is published, and all pages of a visit come from the same list.
- **Records what was shown, seen, liked and unwanted,** with codes instead of account ids.
- **Runs on AWS** as scheduled functions, described in Terraform, with alarms, a runbook and a tested teardown.
- **Defines features once** for training and for live use. DuckDB and Flink compute them, and a check compares every
  value.

[docs/design.md](docs/design.md) explains the design, [DECISIONS.md](DECISIONS.md) the choices behind it.

## Quickstart

Needs [uv](https://docs.astral.sh/uv/). `collect` downloads a full hour of the network's posts and likes. `rank` makes
a list of popular posts from it, in the folder `feed` of the data directory.

```bash
uv sync
export LIVE_RANKING_DATA_DIR=~/live-ranking-data
uv run live-ranking collect --max-hours 1
uv run live-ranking purge --all
uv run live-ranking rank
uv run live-ranking status
```

| Command | Purpose |
|---|---|
| `collect` | Store missing hours from the live stream, which looks back 36 hours. Needs no key. |
| `backfill --days 90` | Store older hours from the archive. Needs `JETSTREAM_API_KEY`. `--dry-run` only says how much there is to download. |
| `purge` | Apply deletes to stored hours, drop hours older than 90 days, remove unreferenced files |
| `rank` | Publish a new list of popular posts |
| `verify --hour H` | Compare a stored hour with a second reading, from the other host or the archive |
| `status` | Show what is stored |
| `parity --start H --hours 3` | Compute the features of stored hours with both engines and compare them |
| `publish`, `withdraw` | Announce the feed on Bluesky, or remove it |
| `forget DID` | Remove everything recorded about one reader |

Commands print counts, sizes and times, never account ids or text. They stop writing at `LIVE_RANKING_MAX_GB` (default
5). With `--bucket`, they work on the store on AWS.

[docs/deploy.md](docs/deploy.md) says how to run it on AWS, [docs/runbook.md](docs/runbook.md) what to do when an
alarm arrives.

## Ads module

`ad_bidding` predicts clicks and spends a budget on ads, tested offline on public auction logs. It shares the feature
definitions, the learning code and the web server with the Bluesky ranking. The click model and the way to bid were
chosen on earlier days and tested once on the last ones.

| Command | Purpose |
|---|---|
| `load` | Download the logs (1.3 GB), check them, and compare the ads and clicks with the published counts |
| `leak` | Show that the user tags in the logs give the clicks away |
| `parity --start 2013-06-12` | Compute the features of training days with both engines and compare them |
| `compare` | Compare four kinds of click models on days before the test days, and choose one |
| `strategies` | Compare four ways to bid on the same days, and choose one |
| `speed` | Measure how long a bid takes, from the request to the answer, at rising load |
| `rehearse` | Do the final test on the last training days |
| `test` | The final test on the last days of the logs. It ran once and refuses to run again. |

[docs/ads-protocol.md](docs/ads-protocol.md) says what the test on the last days does. It was fixed before any of them
was read. [docs/ads-test.md](docs/ads-test.md) has all of its results.

[docs/ad-logs.md](docs/ad-logs.md) describes the data, its terms, and why the user tags are not used.

## Results

Each file in `results` names the commit that it was made with. `--write results/NAME.json` in front of a command makes
one, but only from committed code.

**Both feature engines compute the same.** Every value of every request was compared. The Flink job received the events
up to a minute late and in random order.

| Data | Requests | Features | Values compared | Different |
|---|---|---|---|---|
| [Ads, 12 June 2013](results/parity-ads-june.json) | 1.6 million | 21 | 34.6 million | none |
| [Ads, 19 to 26 October 2013](results/parity-ads-october.json) | 2.6 million | 21 | 55.5 million | none |
| [Bluesky, 3 hours of 26 December 2026 (UTC)](results/parity-bluesky.json) | 2.6 million | 15 | 38.6 million | none |

**The ad logs are complete.** The ads and clicks of all 9 campaigns match the
[published counts](results/ad-logs.json).

**The user tags of the ad logs give the clicks away** in 4 of the 5 campaigns of June 2013. They were written after the
clicks, so no feature uses them ([note](docs/ad-logs.md#user-tags-are-not-used)).

**A simple click model is enough.** Four kinds were [compared](results/click-models.json) on 6.4 million ads with 5,094
clicks, on days before the test days. The trees are worse than logistic regression beyond chance. The network is not
better.

| Model | Loss saved compared with the campaign average | A click scores higher than another ad | Clicks found with 1/8 of the money |
|---|---|---|---|
| Campaign average | 0% | 49.7% | 13.6% |
| **Logistic regression (used)** | 7.2% (6.8 to 7.7) | 74.9% | 38.0% |
| Boosted trees | 7.0% (6.5 to 7.4) | 74.8% | 38.2% |
| Neural network | 7.2% (6.8 to 7.7) | 74.8% | 37.9% |

With a level that follows the clicks, the model predicted 2% too few clicks in June and 6% too many in October.
On ads that cost little it predicts 64% too many, and on the most expensive ones 17% too few.

**Paced bids buy more than twice as many clicks as a fixed bid.** Four ways to bid were [compared](results/bids.json) on
the same ads, all with the same budget. It is a share of what the campaigns usually spend in a day.

| Budget | Fixed bid | Linear bid | Paced bid (used) |
|---|---|---|---|
| 1/2 | 2,509 clicks | 3,172 | **3,489** |
| 1/8 | 723 clicks | 1,591 | **1,671** |
| 1/32 | 187 clicks | 720 | **806** |

A linear bid is the chance of a click times a factor. A paced bid changes this factor with the money that is left. With
1/8 of the usual cost, it buys 131% more clicks than the fixed bid (116% to 148%) and 5% more than the linear one (3% to
7%). Correcting bids for the error of the model on cheap ads did not buy more.

**The test on the last days confirms this choice.** It ran [once](results/ad-test.json), on 4.1 million ads with 2,993
clicks, and nothing was changed afterwards.

| Budget | Fixed bid | Linear bid | Paced bid (used) |
|---|---|---|---|
| 1/2 | 1,478 clicks | 2,005 | **2,077** |
| 1/8 | 459 clicks | 919 | **990** |
| 1/32 | 151 clicks | 450 | **468** |

With 1/8 of the usual cost, the linear bid buys 100% more clicks than the fixed bid (83% to 120%), and the paced bid 8%
more than the linear one (4% to 11%). The model predicted 0.4% too many clicks in June and 6.7% in October. The goal was
10%.

Not everything is settled. In October, with two or three days to learn from, the paced bid buys 18% more than the fixed
one, against 195% in June. With the smallest budget, the gain from the pace could be chance. And by the rules of a
[published benchmark](https://arxiv.org/abs/1407.7073), our fixed bid buys 15% to 37% fewer clicks than it reports.
[What stays open](docs/ads-test.md#what-stays-open) says more.

**A bid takes a fraction of a millisecond.** [Measured](results/bid-speed.json) from the request to the answer, over
HTTP on one idle Mac with 10 cores, while wins and clicks came in. The goal is 5 ms for 99% of the requests.

| Requests per second | Half within | 99% within | 99.9% within |
|---|---|---|---|
| 1,000 | 0.12 ms | 0.30 ms | 52 ms |
| 14,000 | 0.25 ms | 2.4 ms | 3.8 ms |

14,000 requests per second was the highest rate that met the goal. The last column of the first row comes from a pause
of 69 ms. Without the network, 99% of the bids take 0.02 ms. On a busy machine requests wait longer. If the sender of
the requests falls behind itself, the command reports nothing.

## Data and privacy

The stream is public, but a stored copy is still personal data. What people read is not public at all.

- Storage is private: a local directory only its owner can read, or an S3 bucket without public access. The repository
  contains no collected data.
- Deleted posts and undone likes are removed from stored files, as are the records of deleted or taken-down accounts.
- Reading history is kept for 90 days under codes that only the holder of a key can link to accounts. It is removed
  when a reader deletes the account or asks for it. The feed links to a notice that says so.
- Only aggregate results are published.

## Development

The Flink job needs Java 17 and Maven. Without it, its tests are skipped. The models need the optional packages, and on
a Mac also `brew install libomp`.

```bash
uv sync --extra models
mvn -f streaming package
uv run pytest
uv run ruff check && uv run mypy
terraform -chdir=infra init -backend=false && terraform -chdir=infra test
```

The rules for deletes and the ranking are tested against a plain replay of random histories. The crash tests kill a
real process at each step of a write and of a purge. The answers of the feed are checked against Bluesky's own
definitions. Three test files start a simulated AWS on a local port. One of them builds the whole infrastructure in it,
runs the functions, and tears it down again. They are skipped where local ports are not allowed. The budget is the only
resource that the simulation cannot build.

Both feature engines are tested on generated events, the SQL also against the rules written down one event at a time.
The Flink job gets its events out of order, and is killed and continued.

## Limitations

- The ranking is the same for everyone who reads the same languages. Its half-life has not been tuned.
- The list is based on complete hours, so it is up to about 75 minutes behind the network.
- The features are not used for ranking yet, and nothing sends live events to the Flink job.
- The ad logs only have ads that were bought at the time. What a higher bid would have won besides them is unknown, and
  other bidders do not react.
- The bid service keeps its state in memory. When it stops, it forgets what was spent.
- The archive client is tested against a simulated host, and by hand against the real one.
- The archive keeps only the newest version of an edited post. If the edit came before the download, the post is
  missing from `posts` and only its edit is stored.
- Records deleted before an hour was collected are missing from it. The Jetstream hosts drop them after some hours.
