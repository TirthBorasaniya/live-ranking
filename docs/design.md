# Design

## Purpose

Ranking models need to know who liked what, how popular each post was at a given moment, and what readers were shown.
The collector stores the public Bluesky event stream so that the first two can be computed for any point in time, and
so that nothing a user deleted stays behind. The feed produces the third, which no archive has.

```
Jetstream archive (older hours) --+
                                  +-> one hour of events -> rows -> Iceberg tables, one partition per hour
Jetstream live stream (36 hours) -+                                    |          |          |
                                                                       v          v          v
                                                                 hour ledger    purge     ranking -> check -> list
                                                                                                                |
reader -> Bluesky -> gateway -> feed service <------------------------------------------------------------------+
   +------ seen, liked, show less ------> reading history <------ what was shown

Jetstream live stream -> live state (last day in memory) -> ranker -> check -> feed service, for one reader
```

## One hour is the unit of work

Jetstream stamps each event with the time it first saw it, and that time never decreases. An hour is therefore
complete as soon as the stream has passed its end, and reading it again gives the same events. The collector replaces
the hour's partition in each table and writes a ledger entry last.

- **Crash:** without a ledger entry the hour is missing, and the next run redoes it.
- **Outage:** the live stream looks back 36 hours, so a run after an outage fills the gap. Beyond that the archive
  does.
- **Retries:** connections resume after the last event. Attempts are bounded and back off.
- **Unreadable hour:** it is reported and skipped, so it does not hold up the others. Two in a row end the run.
- **Format change:** an hour with more than 0.5% unreadable events counts as unreadable and is not stored.
- **Two jobs at once:** different hours do not disturb each other. For the same hour, the second commit is refused,
  and the next run repeats its work.

Event time is always the time Jetstream saw the event. The time in the record comes from the client and can be wrong.

## Tables

| Table | One row per | Notes |
|---|---|---|
| `posts` | post | Text, reply and quote links, link card, image descriptions, tags, self-applied labels |
| `post_edits` | newest version of an edited post | Merged into `posts` by the purge |
| `likes`, `reposts` | reaction to a post | Includes who reposted the post that was liked, when known |
| `deletes` | deleted record | |
| `account_events` | account status change or repo resync | |
| `resent` | old record that was sent again | Keys only, kept 14 days |
| `rejects` | unreadable event | Reason only, kept 14 days |
| `hours` | complete hour | Source, counts, and how far deletes have been applied |

Column statistics are turned off except for times. Iceberg would otherwise copy the start of each text and account id
into its metadata files. Files are written in small row groups, because a reader decodes a whole group at a time.

## What still counts

Reads and the purge use the same rules, in `storage/current.py`:

1. A record is gone once it is deleted, or its account is deleted or taken down.
2. The first sighting of a record wins. A repo resync sends all of an account's records again.
3. After a resync, a record that was not sent again was deleted without the network seeing it.
4. An edited post keeps the time it was first seen and shows its newest version. An edit more than a day after posting
   removes the stored version.
5. Records of deactivated or suspended accounts are hidden but kept, because the accounts may return.

Rule 3 needs evidence. The repeated row is what proves that a record survived the resync, so the purge copies that
fact onto the first row before it drops the repeat.

## Purge

Hours from the last 7 days are purged daily and older ones weekly. A run loads the deletes, resyncs and account
changes that concern its hours once. For each hour it then decides from keys alone which rows count, rewrites the
partition if anything changed, and records how far deletes have been applied. It never applies deletes past a missing
hour. A long backlog is worked off in steps of at most twelve days of deletes, so that it fits into memory.

Iceberg's snapshot expiry only edits metadata. The purge therefore lists each table's files and removes those that
nothing refers to. A version of a table stays readable for two hours after it was replaced, in case a job is still
using it. If a file that a table refers to is missing, nothing is removed.

The purge holds one hour in memory and works within a time budget, so it fits a short-lived job. It can run while the
collector stores new hours.

## Archive

The archive is a list of files. Each has an index of its blocks with their time ranges, so the client downloads only
the blocks of the hour it needs.

The host rewrites files to remove deleted records. After the first answer for a file, each request names the version
it continues. When a file has changed, the client reads its index again and continues after the last event it stored.
A host that sends no version tags is handled too, because blocks from another version do not decode.

The host may redirect downloads to a delivery network, which never receives the API key. The archive also has a byte
quota and names it in every answer. When it is used up, the client waits as long as its caller allows, and otherwise
ends the run without blaming the hour. `backfill --dry-run` reports the quota and the size of the download.

## Ranking

After every new hour, a job ranks the posts of the last 24 hours. A like counts 1 when it is given and loses half of
its weight every three hours. Undone likes, likes of one's own posts and repeated likes by one account do not count.
Replies, deleted posts, posts of inactive accounts, and posts that their authors labelled as unsafe are left out.

Each language gets its own best 200 posts, and one more list covers all languages. Together they form one file,
ordered by score, with at most two posts per author. Bluesky's public API is asked about every candidate first. Posts
that no longer exist or that carry a moderation label are dropped. If this check is not possible, the last good list
stays in use.

## Feed service

The service answers the requests that Bluesky defines for feeds. Bluesky waits five seconds for an answer, so the
service only reads a finished list, which it keeps in memory.

- **Lists never change.** A new one gets a new name, and a small file names the current one. The position that Bluesky
  sends back for the next page names the list, so all pages of a visit come from the same one.
- **Languages.** Apps send the languages a reader chose. If they have fewer than 30 posts, the reader gets all posts.
- **Identity.** Bluesky attaches a token that is signed with the reader's key. It is checked against the public
  directory of accounts. A reader who cannot be verified gets the same feed, but nothing is recorded.

## Personal feed

Next to the popular feed, the service can have a second one, "Personal Now", with a list for each reader. The
[ranker](#live-ranking) makes it in a process of its own, which the service asks over HTTP. Because Bluesky waits five
seconds, every step has a limit:

| Step | At most | If it fails or takes longer |
|---|---|---|
| Check the reader's token | 1.5 s | popular posts |
| Look up what the reader has seen here in the last day | 0.4 s | the list may repeat some posts |
| Ranker: find and order posts | 1.5 s with the next step | popular posts |
| Ranker: have Bluesky check the first 100, in four questions at once | 0.9 s | popular posts |
| Write down the list and the page | 0.6 s | the next page has popular posts |

- **Popular posts are always there.** Readers also get them if they liked nothing in the last 24 hours. A first like
  counts within seconds.
- **A visit keeps its list.** The list lies in the reader's part of the reading history, so nobody else can read it, and
  it is deleted with the rest. At its end, popular posts follow.
- **One slow answer does not hold up the list.** If Bluesky has answered two of the four questions after half a second,
  the posts in the others are left out. Only posts that were checked are shown.
- **What was seen does not come again.** The service sends the posts that the reader's app reported as seen. The ranker
  leaves them out before Bluesky checks the first 100, and forgets them.
- **The history says why** a reader got popular posts.

**Which list do readers like more?** In half of the visits, drawn at random, both lists take turns. In each round, both
name their best post that is not there yet, and a coin decides which one goes first. A like counts for the list that
brought the post, and `live-ranking preferences` counts how many readers favour each list.

- **Both have the same chances.** On average they have the same places, and neither has posts that the reader has seen
  here, liked already or written. The ranker therefore says which of the popular posts fit the reader.
- **Every reader counts once,** because the likes of one person depend on each other. If 60% favour one list, 200
  readers usually show it. If 55% do, it takes 800. With fewer than 200 there is no answer.
- **Tests plant a winner.** Made-up readers open the feed and like more posts of one list, and the comparison has to
  find it. Without a difference, it must not find one.

It runs on one computer so far: `bluesky-ranker serve` is the ranker, and `live-ranking serve` the feed service. The
function on AWS has only the popular feed. The personal one would need a server for the ranker, and the function would
have to be allowed to read the reading history.

## Reading history

The history records each page that was sent and each reaction that the reader's app reports: seen, liked, reposted,
answered, quoted, shared, followed the author, more like this, less like this. A page and its reactions share a random
number. The question of the app whether there are new posts, which nobody sees, is not recorded.

A visit to the personal feed also leaves both lists, even if the reader got only one: the places of the posts, the 20
numbers that the model knew about each, how old the data were, and which model it was. The numbers also say which method
found a post. A later model can learn from them.

An account id is replaced by a keyed hash. Everything about one reader lies in one folder with that name. The purge
removes the folder when the account is deleted. After 90 days, storage deletes each file by itself.

If the history cannot be written, the feed is still shown, and an alarm reports it.

## Features

A model needs the same numbers twice: for millions of past requests when it is trained, and for the current one when it
ranks. If two programs compute them, they drift apart, and the model sees other numbers than it learned from.

A definition file therefore names each feature once: what is counted, for which keys, over which windows. Two engines
read it, and neither has code for a single feature. For training, `batch` turns it into SQL. For live use, a Flink job
in `streaming` keeps the same numbers up to date.

| Combination | Gives |
|---|---|
| `count` | Number of events |
| `sum` | Total of a whole number, such as the price |
| `fading` | Number of events, of which older ones count less |
| `since` | Seconds since the last event |

- **Only the past counts.** An event counts for a request if it became known before it.
- **Undone events count backwards,** from the moment they are undone, in the step in which they had counted.
- **Windows move in steps.** One hour in steps of five minutes covers the current step and the twelve before it. The
  engines keep one total per step instead of every event.

`parity` replays the same events through both engines and requires equal values for every feature of every request. The
job gets the events up to a minute late and in random order. It holds each request back until nothing earlier can
arrive. Tests also kill it halfway and let it continue from its last checkpoint.

The files `ranking/features.toml` for Bluesky and `ad_bidding/features.toml` for ads use the same engines. The job has
only computed replayed events. The [live ranking](#live-ranking) does not need it: it reads the same file and counts
from the likes that it holds.

## Learning

`learning` holds models that predict how likely an event is, such as a click or a like. They learn from a table with one
column of text for each fact. A number becomes a fact by being put into steps.

| Part | Does |
|---|---|
| `logistic` | Adds up one weight for every fact of a row |
| `trees` | Boosted trees, from facts with few values and from counters |
| `network` | Learns a vector for every value of a fact. PyTorch runs in a process of its own, and the finished network needs only numpy. |
| `calibration` | Compares predictions with what happened, and raises or lowers the next ones by the same factor |
| `measures` | Loss, ranking, slope, and intervals from drawing people again |

The simplest model that is not clearly beaten is used. Nothing here knows about ads or posts: `ad_bidding` says which
facts a click model gets and which days it may learn from, and `ranking` does the same for posts and likes.

## Order for one reader

`ranking` compares ways to order posts for a single reader, by a [protocol](ranker-protocol.md) that also has the
results. Popular posts, known authors and shared likes find posts, and boosted trees order them.

| Part | Does |
|---|---|
| `events` | Loads stored hours into posts, likes and reposts, and into the events that both feature engines read |
| `cases` | Describes a reader at a moment, and finds what this reader liked next |
| `methods` | Finds and orders the posts that a case offers: by popularity, by known authors, or by people with the same likes |
| `text`, `descriptions` | Turn the text of posts into vectors, once for each day |
| `towers` | Two networks that turn posts and readers into vectors. The product says how they fit. |
| `ranker` | Puts together what the methods find, adds the counters, and orders everything by a model. It does without the towers. |
| `freshness` | Compares counters from the Flink job with hourly ones |
| `choose`, `compare` | Choose the settings of each method, and measure the orders by recall and NDCG |
| `final` | The test on the last day, and its rehearsal on the day before |

- **Every row stands for a period,** from the moment that something was seen until it was deleted or undone. A case
  takes the rows that stand at its moment. Later events only end or add periods, so they change nothing about it.
- **A test proves this.** It replaces everything after a case by other events and requires the same posts, in the same
  order, with the same counters.
- **Numbers take the place of account ids and keys.** Two days of likes then fit into memory.
- **A model never learns from scores that know the answers.** Scores of the two towers look better than they are for
  likes that the towers learned from. A ranker that reads them therefore learns on the day after.
- **The towers look at every post.** One hour offers more than a million posts and has thousands of readers. A sample of
  the scores says how high a score has to be, and only the posts above it are sorted. The result is the same as after
  sorting all of them.
- **What the models learn is as private as the posts.** It lies next to the collected data and is deleted with it.

## Live ranking

`live` answers for one reader at the moment of a request, by the same rules as `ranking`. One process keeps the last day
of likes and posts in memory, and nothing older counts. One of its threads follows Bluesky's live stream, and others
answer the [feed service](#personal-feed).

| Part | Does |
|---|---|
| `following` | Reads the live stream, a second at a time, by the rules of the collector |
| `news` | Turns new rows into numbers, by the SQL of `ranking` |
| `reactions`, `posts` | Hold likes, reposts and posts in sorted arrays, and find them by post, by author or by reader |
| `hourly` | Works out once an hour which posts are popular and how many likes everyone gave |
| `counters` | Computes the features of `ranking/features.toml` |
| `ranker` | Finds posts by the three methods, adds what the model needs to know, and orders them |
| `teaching` | Lets the model learn from the ranker's own answers, and compares it on the next day |
| `service`, `running` | Answer the feed service, and start and stop the process |
| `copies` | Keeps a copy on disk for a restart |
| `replay`, `check` | Play stored hours as a stream, compare the answers with the SQL, and measure memory and time |
| `second_reading` | Compares the state behind the live stream with a second reading of the same minutes |
| `end_to_end` | Measures the answers of the feed service while the live stream comes in, and stops the ranker |
| `showing` | Shows the list for one account on a local page, next to the popular posts |

- **Each hour is a sorted block.** It is sorted once, when it is over, and dropped as a whole 25 hours later. New likes
  go into a small block first. So nothing large is sorted twice, and each hour is written to disk once.
- **An undone like keeps its place, with the time of its end.** The hourly values count likes that stood at the end of
  the hour, even if they are undone minutes later.
- **Two likes of a reader for the same post are one,** as in the SQL. They end when both are undone.
- **Tests hold it to the SQL.** On made-up days, the state must have the same rows as the tables, however the news are
  cut into pieces, and the answers must have the same posts, numbers and order. `bluesky-ranker live` compares answers
  on a stored day, from which the purge has removed undone likes. `live-stream` therefore follows the live stream for
  some minutes, reads them again like the collector, and compares every row, also those of likes that were undone.
- **The state follows the stream without gaps.** After a lost connection it goes on with the next event, and after a
  restart from its last copy, which is at most ten minutes old. Without a copy it begins a day back, which means about
  10 GB of the stream. If the stream is down, the state gets old. The ranker answers as long as that is an hour at most:
  the [test](ranker-protocol.md#what-friday-showed) had data that were up to 70 minutes old, and they still ranked far
  better than popularity.
- **One thread writes, and the others read.** They share a lock, which is held for some milliseconds of each second. The
  hourly values and the copy take longer but need no lock, because the thread that makes them is the only one that
  changes the state. It works the values out ten minutes before the first request needs them.
- **The model learns from the ranker's own answers.** A stored day is played through the state, and the ranker is asked
  at the moments of the cases. So the model sees the numbers that it gets later. It is used only if it beats shared
  likes on the day after.
- **One account can look at its own list.** `bluesky-ranker show` reads the last day of the stream, and shows the list
  next to the popular posts. It writes no file and has nothing in memory that is older than 24 hours. The page has only
  the addresses of posts, and the browser gets the posts from Bluesky.
- **An old post can look new.** The state forgets a post after 25 hours. If the author edits it later, it comes back as
  a post of that moment. The SQL has the same rule for posts from before the hours that it loads.

## Bids

`ad_bidding` turns the chance of a click into a bid and spends a budget for each day.

| Part | Does |
|---|---|
| `bids` | The rules: a factor for the chance of a click, the pace, and what the price says about a click |
| `replay` | Bids for logged days, many requests at once, against the recorded prices |
| `bidder` | Bids for one request at a time and keeps the state of a campaign |
| `bidding` | Compares ways to bid on days before the test days |
| `service` | Answers bid requests, and takes notice of wins and clicks |
| `speed` | Plays the ad exchange and measures how long the service takes |
| `final` | The [test](ads-test.md) on the last days, and its rehearsal on earlier ones |

- **The first factor** is the one that would have spent the budget on the days before.
- **The pace** compares the share of the money that is left with the share of the requests that is still to come, a
  thousand times in a usual day, and moves the factor.
- **Every bidder learns only from its own ads.** Their clicks move the level of its predictions.
- **Replay, bidder and service buy the same ads.** Tests give them the same days and compare every purchase.

## Serving

`serving` has a small web server and a load generator. The server has one thread, because a bid only computes and never
waits. The load generator sends requests at random moments with a fixed average rate, whether or not earlier ones were
answered. Time counts from the planned moment, so a server that falls behind cannot hide it. Neither knows about ads.
The ranking of the Bluesky feed will be measured with them, too.

## On AWS

One container image runs as six Lambda functions. EventBridge starts the jobs, S3 holds all files, and the Glue
catalog names the current version of each table.

| Function | Starts | May access |
|---|---|---|
| `collect` | every 15 minutes | tables |
| `backfill` | every 15 minutes, until nothing is missing | tables, archive key |
| `purge` | hourly at night | tables, reader key, deleting reading history |
| `rank` | every 15 minutes | reading tables, lists |
| `compare` | daily | reading tables |
| `feed` | on requests, and every 5 minutes to stay warm | reading lists, reader key, adding to the reading history |

A job that finds nothing to do ends after a few seconds, so a frequent schedule replaces retries and dependencies. An
alarm fires when a job has not succeeded for some hours, whatever the reason.

The gateway limits the number of requests, which bounds what a flood can cost. S3 keeps replaced and deleted files for
one more day, so that a mistake can be undone. Secrets are created without being written to Terraform's state file.

## Not included

- Follows, blocks, profiles and images.
- Exactly-once delivery from the network. Rows are identified by record key instead.
- Records that were deleted before their hour was collected.
- A server for the live ranking. The personal feed has only run on one computer.
