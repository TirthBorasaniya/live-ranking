# live-ranking

[![CI](https://github.com/TirthBorasaniya/live-ranking/actions/workflows/ci.yml/badge.svg)](https://github.com/TirthBorasaniya/live-ranking/actions/workflows/ci.yml)

A ranking platform for a social feed and for ads. It collects the public Bluesky event stream, serves a feed of popular
posts, and computes features the same way for training and for live use. On the same code, an offline ads module
predicts clicks and spends budgets, tested on public auction logs.

**Status: nothing is deployed.** Everything here has run on one computer and in a simulated AWS only. The feeds have no
readers. [What is not deployed or built](#what-is-not-deployed-or-built) has the full list.

| Part | What it does | State |
|---|---|---|
| Collector | Stores the Bluesky stream hour by hour and removes what users delete | works, not deployed |
| Popular feed | Serves the posts that people like most right now, in the reader's languages | works, not deployed |
| Personal feed | Ranks posts for each reader from the live stream, and shows popular ones if anything fails | works on one computer |
| Shared features | Computes each feature with SQL for past requests, and with Flink or in memory from a stream | equal results |
| Order for one reader | Ranks posts by known authors, by what similar people like, and by counters | tested offline, used by the personal feed |
| Click prediction | Predicts clicks on ads and follows changes of the click rate | tested offline |
| Bidding | Turns predictions into bids and spreads a budget over the day | tested offline |
| Bid service | Answers a bid request in 0.30 ms at the 99th percentile | measured on one machine |

## Architecture

```mermaid
flowchart TB
    jetstream["Jetstream<br>posts, likes, deletes"] --> collect["collect<br>one hour at a time"]
    collect --> tables[("Iceberg tables")]
    purge["purge<br>removes deleted data"] --> tables
    toml["features.toml<br>each feature once"] --> sql["DuckDB SQL<br>past requests"]
    toml --> flink["Flink job<br>from a stream"]
    toml --> live["live state<br>last day in memory"]
    jetstream --> live
    logs[("iPinYou ad logs")] --> sql
    tables --> popular["popular posts<br>most liked now"]
    tables --> sql
    popular --> feed["feed service"]
    feed --> history[("reading history")]
    sql --> learning["learning<br>models, calibration"]
    sql --> parity{{"parity<br>equal results"}}
    flink --> parity
    live --> parity
    live --> personal["ranker<br>order for one reader"]
    learning --> personal
    personal --> feed
    learning --> clicks["click model"]
    clicks --> bids["bids<br>budget and pace"]
    bids --> replay["replay at<br>recorded prices"]
    bids --> service["bid service<br>under load"]

    classDef bluesky fill:#dbeafe,stroke:#2563eb,color:#1e3a8a
    classDef shared fill:#dcfce7,stroke:#16a34a,color:#14532d
    classDef ads fill:#ffedd5,stroke:#ea580c,color:#7c2d12
    class jetstream,collect,tables,purge,popular,feed,history,live,personal bluesky
    class toml,sql,flink,parity,learning shared
    class logs,clicks,bids,replay,service ads
    linkStyle default stroke:#6b7280
```

Blue is the Bluesky part, orange the ads module, and green the code that both share. [docs/design.md](docs/design.md)
explains the design, and [DECISIONS.md](DECISIONS.md) the choices behind it, with the alternatives.

## Bluesky collector and feed

- **Collects every hour of posts, edits, likes, reposts, deletes and account changes** from Bluesky's
  [Jetstream](https://bsky.network/docs/jetstream/) into Iceberg tables, one partition per hour. Recent hours come from
  the live stream, older ones from the Jetstream archive.
- **Survives crashes and gaps.** An hour is replaced as a whole and counts only once it is in the ledger. Each run fills
  the hours that are missing.
- **Removes deleted data from storage, not only from query results.** The purge rewrites the affected partitions, then
  deletes the files that no table refers to.
- **Serves a feed** through Bluesky's feed protocol. Every list is checked against Bluesky's moderation labels before it
  is published, and all pages of a visit come from the same list.
- **Records what was shown, seen, liked and unwanted,** with codes instead of account ids. Later ranking models can
  learn from this.
- **Is ready for AWS** as scheduled functions in Terraform, with alarms, a [runbook](docs/runbook.md) and a teardown. A
  test builds everything but the budget in a simulated AWS, runs it, and tears it down.

## Shared features in SQL and Flink

A model needs the same numbers twice: for millions of past requests when it is trained, and for the current one when it
ranks. If two programs compute them, they drift apart. Here, a file defines each feature once:

```toml
[[feature]]
name = "post_likes"
event = "like"
per = ["post"]
windows = { 10m = "1m", 1h = "5m", 24h = "1h" }
combine = "count"
```

Two engines read it, and neither has code for a single feature. DuckDB computes past requests with SQL. A Flink job
keeps the same numbers up to date while events arrive. The `parity` command replays the same events through both and
compares every value of every request. The Flink job got them up to a minute late and in random order. The [live
version](#order-for-one-reader) of the ranking has a third engine, which counts from likes in memory.

| Data | Requests | Features | Values compared | Different |
|---|---|---|---|---|
| [Bluesky, 3 hours of 7 December 2026 (UTC)](results/parity-bluesky.json) | 2.5 million | 16 | 39.8 million | none |
| [Ads, 12 June 2013](results/parity-ads-june.json) | 1.6 million | 21 | 34.6 million | none |
| [Ads, 19 to 26 October 2013](results/parity-ads-october.json) | 2.6 million | 21 | 55.5 million | none |

## Order for one reader

The popular feed shows everyone the same posts. Better orders for a single reader were compared offline, on five days of
December 2026 and by a [protocol](docs/ranker-protocol.md) that was fixed before each step. Models learned on two days,
and the next one chose all settings. The last one, 11 December, was [opened once](results/ranker-test.json). It has
120,225 cases: a reader at one moment, and what this reader liked within the hour after it.

| Method | NDCG at 30 | Recall at 100 | NDCG over the popular posts |
|---|---|---|---|
| Popular posts, as in the feed | 0.019 | 7% |  |
| New posts by authors whom the reader liked | 0.086 | 15% | +357% (+343% to +370%) |
| What people with the same likes liked | 0.098 | 24% | +417% (+404% to +430%) |
| **Ranker: boosted trees over all three** | 0.135 | 29% | +612% (+592% to +631%) |

NDCG is 1 if the liked posts come first. Recall is the share of them among the first 100 places, out of hundreds of
thousands of posts. Ranges are 95% intervals.

Two questions were fixed before that day was opened. Readers with few likes gave fewer than 5 in the last day.

| Question | Answer | More NDCG | Readers with few likes | Readers with many likes |
|---|---|---|---|---|
| Does the ranker beat the best simple method? | **Yes** | +38% (+37% to +39%) | +37% (+34% to +40%) | +38% (+37% to +39%) |
| Does fresh data beat hourly data? | **Yes** | +51% (+48% to +54%) | +25% (+19% to +31%) | +56% (+52% to +59%) |
| Do fresh counters alone? | Yes, a little | +2.3% (+1.7% to +2.9%) | +2.0% (+0.7% to +3.3%) | +2.4% (+1.7% to +3.0%) |

- **The ranker** takes the first 200 posts of each method and orders them by 20 numbers, such as counters, age and the
  places on the three lists. The best simple method is following people with the same likes.
- **Fresh data** means posts, likes and counters up to a minute before the moment. Those of an hourly job are 10 to 70
  minutes behind. The gain comes from new posts: of the liked posts that were at most an hour old, 36% are among the
  first 30 places, instead of 8%. Older ones make room for them. Of those up to six hours old, it is 29% instead of 31%,
  and of those up to a day old, 15% instead of 17%.
- **The neural networks were not worth it.** On the day that chose the settings, two networks that match posts with
  readers had [27% (25% to 28%) less NDCG](results/ranker-models.json) than following people with the same likes. The
  ranker loses only [0.4%](results/ranker-without-towers.json) without them, so they are left out. A neural network in
  the place of the trees was not better either.
- **One day of likes is short.** With three days to look back on, following people with the same likes had [18% more
  NDCG](results/ranker-shared-likes.json), and 81% more for readers with few likes.

These results have limits:

- **Nobody knows which posts these readers were shown.** The measure is what they liked, wherever they saw it, so it
  favours posts that other feeds had shown them. Only readers can tell whether an order is better.
- **With real readers, fresh data may bring less.** Many people read their feed in the order of time. They see new posts
  first and so they like these, which favours a fresh ranker here.
- **More than half of the liked posts are not found.** The three methods together find 44% of them, and the ranker
  cannot show the others.
- **It is one Friday.** Weekends and other weeks may differ. One list of settings was also made longer after a first
  look at the day that chose them. The [protocol](docs/ranker-protocol.md) says why.

**A live version gives the same answers.** One process keeps the last 24 hours in memory: 20.9 million likes, 3.1
million reposts and 3.4 million posts. At 1,000 moments spread over one stored day, this process and the SQL found the
[same posts](results/ranker-live.json), the same 8.4 million numbers about them, and the same order. Its model learned
from its own answers. On the next day, it had [69% (58% to 83%) more NDCG](results/ranker-live-model.json) than
following people with the same likes, when both knew everything up to the moment.

| [Measured](results/ranker-live-speed.json) on a busy laptop | |
|---|---|
| Memory of the process, at its highest | 1.5 GB |
| Time for an answer | 45 ms for half of the readers, 78 ms for 99% |
| Time to take in one second of news | 16 ms, for 332 events |
| Restart from a copy on disk | 6 seconds, and 5 more to take in 55 missed minutes |

## Personal feed

Next to the popular feed, there is one with a list for each reader. The ranker, a process of its own, follows Bluesky's
live stream and keeps the last day in memory. For each visit, the feed service asks it for a list. Bluesky waits five
seconds for an answer, so every step has a [limit](docs/design.md#personal-feed). Whatever is late or fails, the reader
gets the popular posts.

It was [measured](results/ranker-live-feed.json) on one busy laptop, with a full day in memory, while the live stream
came in and Bluesky checked every post. Two readers per second opened the feed:

| The ranker | Visits | Own list | Popular posts | Half within | 95% within | All within |
|---|---|---|---|---|---|---|
| runs | 300 | 299 | 1 | 0.37 s | 0.63 s | 1.06 s |
| is stopped | 60 | 0 | 60 | 0.06 s | 0.06 s | 0.07 s |
| is back after 5 seconds | 60 | 60 | 0 | 0.41 s | 0.61 s | 0.62 s |

One of the readers got popular posts while the ranker ran, because Bluesky's check did not answer in time.

- **The lists are fresh.** After the restart, the newest events that a list took into account were 0.85 s old in the
  middle, and at most 1.39 s for 95% of the lists. Before it, Bluesky's host happened to send nothing for a while. The
  lists went on, with data that were up to 97 seconds old.
- **Nothing gets lost between the stream and the state.** After 5 minutes of the live stream with 117,603 events, the
  state had the [same likes, reposts and posts](results/ranker-live-stream.json) as the SQL had from a second reading,
  with 517 undone likes among them.
- **Posts that a reader has seen do not come again,** and Bluesky's moderation labels are checked for every post when a
  list is made.
- **Readers will decide which list is better.** In half of the visits, their own list and the popular one take turns,
  and a like counts for the list that [brought the post](docs/design.md#personal-feed). There are no readers yet, so
  there is no answer. Tests plant a winner among made-up readers: the comparison finds it, and finds none if there is
  none.
- **One account can look at its own list.** [`bluesky-ranker show`](docs/commands.md#bluesky-ranker) reads the last day
  of the stream into memory and shows the list on a local page, next to the popular posts. It writes no file.

Two things were not real. The day in memory was a stored one, moved to the present, because a day of the stream is a
download of about 10 GB. And a program sent the requests, so a stand-in for the public directory of accounts confirmed
their signatures.

## Click prediction

The [iPinYou logs](docs/ad-logs.md) have 19.5 million ads of nine campaigns from 2013, with prices and clicks. Four
kinds of models were [compared](results/click-models.json) on days before the test. The simplest one that was not
clearly beaten is used. Then the last days were opened once, by a [protocol](docs/ads-protocol.md) that was fixed
before, and nothing was changed afterwards:

| Model | Loss saved compared with the campaign average | A click scores higher than another ad |
|---|---|---|
| **Logistic regression (used)** | 5.9% (5.4% to 6.4%) | 71.9% |
| Boosted trees | 5.9% (5.5% to 6.4%) | 72.0% |
| Neural network (PyTorch) | 6.1% (5.6% to 6.6%) | 71.1% |

The [test](results/ad-test.json) had 4.1 million ads with 2,993 clicks. Ranges are 95% intervals.

- **Calibration follows the clicks.** Click rates move from day to day, so predictions are raised or lowered as outcomes
  come in. The model predicted 0.4% too many clicks in June and 6.7% too many in October. Without the correction, it
  would have been 2% too many and 32% too many.
- **The user tags are left out.** They were written after the clicks and give them away in four of five campaigns of
  June 2013 ([proof](docs/ad-logs.md#user-tags-are-not-used)). Results that use them look better than a live system
  could be.

## Bidding

Every campaign gets a budget per day, a share of what it usually spent. Bids are replayed against the recorded prices: a
bid wins if it is higher than the price, and pays the price. A linear bid is the chance of a click times a factor. A
paced bid moves this factor with the money that is left. These are the clicks on the test days:

| Budget | Fixed bid | Linear bid | Paced bid (used) | Paced over fixed bid |
|---|---|---|---|---|
| 1/2 | 1,478 | 2,005 | **2,077** | +41% (+35% to +46%) |
| 1/8 | 459 | 919 | **990** | +116% (+97% to +136%) |
| 1/32 | 151 | 450 | **468** | +210% (+168% to +264%) |

With 1/8 of the usual cost, the pace alone adds 8% (4% to 11%). The way to bid was [chosen](results/bids.json) on
earlier days.

Some of it stays open. In October, the paced bid beats the fixed one by only 18% (5% to 33%). With the smallest budget,
the gain from the pace could be chance. And by the rules of a [published benchmark](https://arxiv.org/abs/1407.7073),
our fixed bid buys 15% to 37% fewer clicks than it reports, for reasons that are only partly known.
[docs/ads-test.md](docs/ads-test.md) has every result.

## Speed

The bid service was [measured](results/bid-speed.json) from the request to the answer, over HTTP on one idle Mac with 10
cores, while wins and clicks came in. The goal is 5 ms for 99% of the requests.

| Requests per second | Half within | 99% within | 99.9% within |
|---|---|---|---|
| 1,000 | 0.12 ms | 0.30 ms | 52 ms |
| 14,000 | 0.25 ms | 2.4 ms | 3.8 ms |

14,000 requests per second was the highest rate that met the goal. At 1,000, one pause of 69 ms shows in the last
column. Without the network, 99% of the bids take 0.02 ms. On a busy machine, requests wait longer. The measurement
refuses to report anything if its own sender falls behind.

## Run it

You need [uv](https://docs.astral.sh/uv/), which also installs Python 3.13. Everything was run on a Mac, and the tests
also run on Linux. [docs/commands.md](docs/commands.md) lists all commands.

**The feed, without any account.** `collect` downloads a full hour of the network's posts and likes, a few hundred
megabytes. `rank` makes a list of popular posts from it, in the folder `feed` of the data directory. Read the [data
terms](DATA.md) first: a stored copy is personal data.

```bash
uv sync
export LIVE_RANKING_DATA_DIR=~/live-ranking-data
uv run live-ranking collect --max-hours 1
uv run live-ranking purge --all
uv run live-ranking rank
uv run live-ranking status
```

**The ads module.** `load` downloads the logs (1.3 GB) from Kaggle, checks them, and stores 1.2 GB. They may only be
used for non-commercial purposes. On a Mac, the models also need `brew install libomp`.

```bash
uv sync --extra models
export AD_BIDDING_DATA=~/ipinyou
uv run ad-bidding load
uv run ad-bidding compare       # click models, 4 minutes
uv run ad-bidding strategies    # ways to bid
uv run ad-bidding speed         # the bid service under load
```

**Both feature engines.** The Flink job needs Java 17 and Maven.

```bash
mvn -f streaming package
uv run ad-bidding parity --start 2013-06-12
```

**Tests.** They need no account and no data. Without the Flink job, its tests are skipped.

```bash
uv sync --extra models
uv run pytest
uv run ruff check && uv run mypy
terraform -chdir=infra init -backend=false && terraform -chdir=infra test
```

Rules are tested against plain versions of themselves on random histories. The crash tests kill a real process at each
step of a write and of a purge. The answers of the feed are checked against Bluesky's own definitions.
[docs/deploy.md](docs/deploy.md) says how to run it on AWS.

## What is not deployed or built

- **Nothing runs anywhere.** There is no server behind this repository, and no feed is announced on Bluesky. The
  Terraform code has been applied to a simulated AWS only.
- **The personal feed has only run on one computer.** The Terraform code has no server for the ranker, so the function
  on AWS would serve the popular feed only.
- **The Flink job has only computed replayed events.** The personal feed does not need it, because it counts from the
  likes that it holds.
- **The collector has stored days, not months.** Five days of December 2026 were loaded from the archive. The full
  backfill of 90 days has not been run.
- **There are no readers, and so no experiments.** The feeds record what they show, and the comparison of both lists is
  ready, but only made-up readers have used it.
- **The bids have never met a live auction.** The bid service is made for measuring. It keeps its state in memory and
  forgets what was spent when it stops.

## Limitations

- The half-life of the popularity ranking has not been tuned. Its lists come from complete hours, so they are up to
  about 75 minutes behind the network.
- On cheap ads, the click model predicts 56% too many clicks. On the ads that the paced bid bought in October, it
  expected 44% too many.
- The ad logs only have ads that were bought at the time. What a higher bid would have won besides them is unknown, and
  other bidders do not react.
- The logs are from 2013, when the winner of an auction paid the second-highest bid. Google's exchange has [charged the
  highest since
  2019](https://blog.google/products/admanager/rolling-out-first-price-auctions-google-ad-manager-partners/). Bids for
  such auctions need other rules.
- The archive keeps only the newest version of an edited post. If the edit came before the download, the post is missing
  from `posts` and only its edit is stored.
- Records deleted before an hour was collected are missing from it. The Jetstream hosts drop them after some hours.

## Data and license

The code is under the [MIT license](LICENSE). The data is not: the ad logs are for non-commercial use, and Bluesky posts
belong to their authors. [DATA.md](DATA.md) has the terms. This repository contains no ads from the logs, no posts, no
accounts, and no model that learned from them. Files in `results` hold totals only, and each names the commit that made
it.
