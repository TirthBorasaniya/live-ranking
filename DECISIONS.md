# Decisions

## 1. Collect whole hours in a scheduled job, not in an always-on consumer

- **Context.** Training needs an unbroken history. The live stream can start up to 36 hours back, and the archive goes
  back further. An always-on consumer needs a server, a saved position, and care on every restart.
- **Decision.** A job reads one finished hour at a time and replaces that hour's partition. A ledger lists complete
  hours.
- **Alternatives.** A consumer that appends micro-batches gives fresher data, but creates many small files and needs
  deduplication after each restart.
- **Consequences.** Any run can be repeated. Data is up to about an hour old, which is enough for training.

## 2. Remove files ourselves after Iceberg expires snapshots

- **Context.** Deleted posts and likes must leave storage. PyIceberg's snapshot expiry only edits metadata, and the
  old files stay readable.
- **Decision.** After rewriting partitions, the purge lists each table's files and deletes those that no snapshot
  refers to. It leaves recent files alone and stops if a referenced file is missing.
- **Alternatives.** Amazon S3 Tables does this as a service, but only in that service, and its files cannot be listed
  to check the result. Merge-on-read deletes keep the old rows by design.
- **Consequences.** The same code runs locally and on S3, and tests can prove that a deleted record is gone from every
  file. A mistake in this code could remove live data, so it has the strictest tests.

## 3. Keep the evidence of a resync on the first row

- **Context.** When an account's repo is resynced, all of its records are sent again, and one that is missing was
  deleted unseen. Dropping the repeated row also dropped the proof that the first one survived, and a later purge then
  removed a live record. A test on random histories found this.
- **Decision.** Each record has a `sent_again_at` column. The purge sets it before it drops a repeat, and keeps the
  repeat if the first row is not being rewritten in the same run.
- **Alternatives.** Ignoring resyncs is simpler, but posts whose deletion was missed would stay for 90 days.
- **Consequences.** Applying the same resync twice is safe. Some partitions are rewritten only to store this time.

## 4. Decide with keys, then load content

- **Context.** Applying the rules to full rows needed several times the memory of the rows themselves, too much for a
  small job on a busy hour.
- **Decision.** The query works on keys and times. The content of one hour is then loaded and filtered.
- **Alternatives.** Splitting an hour by account would lower memory further, at the cost of more files.
- **Consequences.** Hours without changes never load content.

## 5. Write a reader for the archive format

- **Context.** The archive uses its own file format. Client libraries exist for Go and TypeScript, not for Python.
- **Decision.** A small reader for the header, the block index and the block body, tested on files written by the
  reference implementation.
- **Alternatives.** A Go helper process would reuse the official client, but add a second language and a build step.
  That client also skips a file after failed downloads, which would leave a gap.
- **Consequences.** A new format version needs a change here. The reader refuses versions it does not know.

## 6. Treat an edit long after posting as a delete

- **Context.** Bluesky accepts edits in the first five minutes. Other clients can replace a post at any time.
- **Decision.** An edit within a day is applied to the post. A later one removes the stored version.
- **Alternatives.** Applying every edit would mean searching all stored hours for the original.
- **Consequences.** Text that its author replaced never stays. A few old posts are lost, which no longer matter for a
  feed of recent posts.

## 7. Load the evidence for deletes once per run

- **Context.** The purge looked up the deletes, resyncs and account changes for every stored hour separately. With 90
  days of data, that meant opening thousands of small files for each of about 470 hours a day.
- **Decision.** A run loads them once for up to 120 hours, and judges each hour in memory. Only deletes of records
  that can be in these hours are kept, which the time in most record keys tells. At most twelve days of deletes are
  applied at once, so that a long backlog cannot exhaust the memory.
- **Alternatives.** Sorting the deletes by the hour of the record they belong to would need another table and a second
  write for each delete.
- **Consequences.** The number of files opened no longer grows with the number of hours. The rules are unchanged.

## 8. One snapshot per change, and a short history

- **Context.** PyIceberg copies the list of a table's versions about twenty times in every commit. With one version
  per hour of 90 days, storing an hour took several seconds of nothing but copying.
- **Decision.** Each change is one overwrite, also for a new hour, and versions older than two hours are forgotten
  before a change once there are twenty of them.
- **Alternatives.** The public methods write two versions per hour. Appending new hours is simpler, but two jobs could
  then store the same hour twice.
- **Consequences.** The time to store an hour no longer depends on how many are stored. The code uses two functions
  that PyIceberg does not document, so its version is pinned to 0.12 and tests cover both.

## 9. Trust the archive with old deletes, but not with takedowns

- **Context.** The first purge of a backfilled hour would have to apply up to 90 days of deletes. The archive removes
  deleted records from its own files every few hours. In a sampled hour from the archive, records that had been
  deleted later were gone, but not those of accounts that had been taken down.
- **Decision.** For hours from the archive, the purge applies deletes from one day before the download on, and
  takedowns from the beginning.
- **Consequences.** The first purge after a backfill takes about as long as any other. If the archive stopped removing
  deletes, records deleted earlier would stay until they expire.

## 10. Scheduled functions, without a server or an orchestrator

- **Context.** The work is five short jobs and a web service with few requests. Each job can tell from storage what is
  missing.
- **Decision.** One container image runs as several Lambda functions on fixed schedules. The backfill uses the same
  mechanism, in runs of 14 minutes.
- **Alternatives.** A server costs more than everything else together and needs care. A workflow engine such as
  Airflow is a server as well, for dependencies that the ledger already covers. A container task for the backfill is a
  few dollars cheaper, but needs a network, a cluster and someone who starts it again after a failure.
- **Consequences.** Nothing has to be restarted by hand. A step must finish within 15 minutes and 3 GB.

## 11. Popularity as a sum of likes that fade

- **Context.** The first ranking has to be simple, because later models are measured against it.
- **Decision.** Every like counts 1 when it is given and loses half of its weight every three hours. Each language has
  its own list, because apps hide posts in other languages from the page after it was delivered.
- **Alternatives.** Dividing the number of likes by a power of the post's age is common, but needs the full history of
  a post whenever the score changes. A fading sum needs one number and a time, in tables and in a stream alike.
- **Consequences.** The half-life is a guess until it can be tested on 90 days of data.

## 12. Ask Bluesky about every candidate

- **Context.** Authors label some unsafe posts themselves, and Bluesky's moderators label many more. In the sampled
  hours, that was about one candidate in ten, and some of the most popular posts were among them.
- **Decision.** Every candidate is looked up in Bluesky's public API before a list is published. Posts that are gone
  or labelled are left out. If the answer is missing or carries no moderation labels, the last good list stays.
- **Alternatives.** The stream of labels would allow the check without requests, but has to be collected and kept
  complete.
- **Consequences.** About 150 requests an hour. An outage of the API makes the list older, never unsafe.

## 13. Record every page as one file, under a code for its reader

- **Context.** What readers were shown cannot be recovered later, and says more about them than their public likes.
- **Decision.** Each page is one small file, written before the answer is sent. An account id is replaced by a keyed
  hash, which is also the name of the folder. The function that answers the internet can write these files, but not
  read them.
- **Alternatives.** A log stream needs no request per page, but loses entries under load, and removing one reader from
  it means rewriting it.
- **Consequences.** Removing a reader needs no search. Every page costs one write, about five dollars per million.
  Beyond about 50,000 pages a day, the files should be combined.

## 14. No domain name

- **Context.** Bluesky finds a feed service through the host name in the feed's record.
- **Decision.** The record names the address that AWS assigns to the gateway. If the service moves, the record is
  updated.
- **Alternatives.** An own domain needs certificates, a distribution and a yearly fee, to protect an address that no
  reader ever sees.
- **Consequences.** Subscribers keep the feed when it moves, because its address on Bluesky does not change.

## 15. Rehearse in a simulated AWS, with the provider unchanged

- **Context.** Building and removing everything has to be tested before it runs in an account. Moto simulates AWS inside
  the test process, but some of its answers differ from what AWS documents and Terraform needs. S3 Control also puts
  the account id in front of the host, which cannot be resolved for a local address.
- **Decision.** The rehearsal uses the released provider and the real configuration. The simulation is also the
  provider's HTTP proxy, so that no host has to be resolved. What it leaves out is added in `tests/moto_gaps.py`.
- **Alternatives.** Dropping tags or log settings from the rehearsal, or accepting known differences in the second plan,
  would also hide real mistakes.
- **Consequences.** The additions depend on Moto's internals and must be checked when it is updated. The rehearsal
  applies the policy of the bucket, but says nothing about the rights of the functions, quotas or delays of the real
  AWS. It leaves out the budget.

## 16. Define features in a file that two engines read

- **Context.** Training needs features for millions of past requests, and live ranking needs them within milliseconds.
  Written twice, they drift apart, and a model then sees other numbers than it learned from.
- **Decision.** One file names each feature. It becomes SQL for training, and a plan for a Flink job in Java for live
  use. Both must give equal values for the same events, which is tested on generated and on real ones.
- **Alternatives.** Using the Flink job for training as well needs one engine only, but it replays the whole history for
  every change and is many times slower than SQL. Chronon solves the same problem, on top of Spark, Kafka and a
  key-value store that one operator would have to run. Feast stores and serves features, but leaves computing them to
  others.
- **Consequences.** A feature must fit one of four combinations. A new combination has to be written twice.

## 17. Windows move in steps

- **Context.** A window that ends exactly at the request needs every single event for as long as the window lasts.
- **Decision.** A window covers the current step and a number of whole steps before it. Both engines keep one total per
  key and step.
- **Alternatives.** Windows that start again at every full hour are cheaper still, but drop to zero there.
- **Consequences.** A window of one hour with steps of five minutes covers 60 to 65 minutes. Models learn with the same
  rounding that they meet live.

## 18. Leave out the user tags of the ad logs

- **Context.** In season 2, the tags of a viewer were written after the clicks, and in four of five campaigns they give
  the clicks away. Published results for this data use them.
- **Decision.** No feature or model may use the tags. They are stored apart from the ads, and only the check that shows
  the leak reads them.
- **Alternatives.** Season 3 does not have the problem, but models that use tags in one season and not in the other
  cannot be compared.
- **Consequences.** Results are lower than published ones that use the tags, and cannot be compared with them.

## 19. Train on days before the first test day

- **Context.** The official test of season 3 overlaps with its training files by up to a day.
- **Decision.** A campaign is trained only on whole days before its first test day.
- **Alternatives.** The official split is needed to compare with published results, but it lets a model learn from the
  day that it is tested on.
- **Consequences.** Campaigns of season 3 have two or three days to learn from.

## 20. Use the simplest click model that is not clearly beaten

- **Context.** The chance of a click decides what every bid is worth. Clicks are rare: the days used for the comparison
  have 5,094 of them.
- **Decision.** Logistic regression on a dozen facts. A more complex model replaces it only if its loss is lower beyond
  chance, on days before the test days.
- **Alternatives.** Boosted trees save 0.25 percentage points less of the loss and need counters of every site and slot.
  A small neural network is level, but takes PyTorch to learn and three networks to answer. A hidden layer made it worse
  on the days on which settings were chosen.
- **Consequences.** A prediction is a dozen look-ups and a sum. In October, with two or three days to learn from, the
  model exaggerates the differences between ads (slope 0.79).

## 21. Learning needs optional packages, and PyTorch a process of its own

- **Context.** The packages for learning are large, and the functions on AWS never learn. On a Mac, PyTorch and LightGBM
  each use their own library for threads, and the second one to load ends the process.
- **Decision.** The packages are an optional group. The network learns in a process of its own, which leaves a few
  arrays, and numpy computes its predictions.
- **Alternatives.** A setting allows both libraries in one process. The library itself warns of wrong results.
- **Consequences.** Development needs `uv sync --extra models`. Starting PyTorch adds a few seconds to each training.

## 22. Move the level of the predictions, not their slope

- **Context.** Click rates change from day to day. A model that learned last week predicts too many or too few clicks
  for a whole campaign.
- **Decision.** Every ten minutes, the clicks of each campaign are compared with the predicted ones, and the next
  predictions are raised or lowered by the same factor. An ad counts two hours after it was shown, clicked or not.
- **Alternatives.** Learning the model again every day reacts only on the next day. Correcting the slope as well needs
  hundreds of clicks per campaign, more than most October campaigns get in a day.
- **Consequences.** In October, the surplus of predicted clicks fell from 17% to 6%. In June, the level was right and
  stays right.

## 23. Counters stand still while a model is measured

- **Context.** In a replay, a bidder only learns from the ads that it buys. Counters that go on would know the clicks of
  ads that it did not buy.
- **Decision.** From the first measured day on, a model gets the counters as they stood then.
- **Alternatives.** Counters of every strategy's own ads would be exact, but differ in size from those that the model
  learned from.
- **Consequences.** The logs cannot show whether fresh counters help.

## 24. Bid the chance of a click times a factor

- **Context.** A campaign wants as many clicks as its budget can buy. The winner of an auction pays the second-highest
  bid.
- **Decision.** The bid is the chance of a click times one factor for all ads of a campaign. The factor starts as the
  one that would have spent the budget on the days before.
- **Alternatives.** A fixed bid buys less than half of the clicks with 1/8 of the usual cost. A curved formula has
  little to add: if ads are cheap compared with the budget, the plain product [comes close to the
  best](https://arxiv.org/abs/1810.10661) in such auctions.
- **Consequences.** On a day that differs from the ones before, the first factor is wrong. The pace has to correct it.

## 25. Pace by requests, not by the clock

- **Context.** Campaigns start and stop at any hour. On 10 June 2013, all requests of one campaign came within one hour.
- **Decision.** The share of the money that is left is compared with the share of the usual requests that is still to
  come, after every thousandth of them. The factor follows the ratio, within limits.
- **Alternatives.** A plan for the hours of the day runs into nothing when a campaign stops early. Looking every five
  minutes was too slow for the rush of 10 June.
- **Consequences.** The pace buys 5% more clicks with 1/8 of the usual cost. On days with fewer requests than usual,
  money is left: 8% on average.

## 26. Budgets come from the days before

- **Context.** In a replay it is easy to define a budget as a share of what the day really cost. A bidder would then
  know in the morning how much the day will bring.
- **Decision.** A budget is a share of the usual cost of a day before, and the same for every day.
- **Alternatives.** Published results use a share of what the test really cost. That is needed only to compare with
  them.
- **Consequences.** Strategies are also tested on how they deal with unusual days.

## 27. Do not correct bids for what the price says

- **Context.** On cheap ads the model predicts too many clicks. Other bidders seem to know why nobody wants them. A
  small budget buys mostly such ads.
- **Decision.** Bids ignore it. The moving level sees only the ads that were bought, so it corrects much of the error on
  its own.
- **Alternatives.** The price is known once an ad is won, so a bidder can bid the highest price at which the ad would
  still be worth it. With 1/8 of the usual cost, this changes the clicks by -0.1% (-1.4% to +1.2%).
- **Consequences.** For the ads that it buys, the strategy expects 8% too many clicks. The correction would lower this
  to 4%. With a level that stands still, it would be 19%, with as many clicks bought.

## 28. Answer bids in one thread

- **Context.** A bid must be ready within 5 ms for 99% of the requests. All bids of a campaign share its budget.
- **Decision.** One process with one thread answers over plain HTTP. `h11`, which was installed already, reads and
  writes the messages.
- **Alternatives.** A framework with faster parsers brings several packages for speed that is not needed. Several
  processes would have to agree on the budget after every purchase.
- **Consequences.** On an idle Mac, one process meets the goal up to 14,000 requests per second. For more, campaigns
  can be divided among several. Bids that are open at the same moment do not know of each other, so together they can
  exceed the end of a budget by a few ads.

## 29. Publish the code and totals, but no data and no models

- **Context.** The ad logs are for non-commercial use, and Bluesky posts belong to their authors. Readers should still
  be able to check the results.
- **Decision.** The code is under the MIT license. The repository holds totals, the commands that made them, and the
  checksums of the ad logs. Collected posts, rows of the logs and learned models stay out.
- **Alternatives.** A small sample of the data would make the start easier, but its owners did not release it for that.
  The Apache license adds a clause on patents that a project of this size does not need.
- **Consequences.** Whoever wants to repeat a result gets the data from its source and accepts its terms.

## 30. Every case knows 24 hours, no more

- **Context.** The sample for the ranker has five days, and one day of history before the first cases. Later days have
  more behind them.
- **Decision.** Posts, likes and counters reach back 24 hours for every case, on every day. The counter over seven days
  is not used, and one over 24 hours was added next to it.
- **Alternatives.** Using all that is stored would give the test day four days of history, and the first day of learning
  one. A model would then meet larger counts than it learned from. More days would not fit into the space for the
  sample.
- **Consequences.** One day of history is enough, which a test shows by leaving out everything before it. Readers whose
  last like is older look new. A service that keeps 90 days would know more about them: with three days, shared likes
  had 18% more NDCG on the settings day.

## 31. Follow the people who liked the same posts

- **Context.** A learned ranker has to beat something better than a list of popular posts. The
  [For You feed](https://atproto.com/blog/serving-the-for-you-feed) on Bluesky follows shared likes, and tens of
  thousands of people use it every day.
- **Decision.** The reader's last likes lead to other people, and these to what they liked. A post that few people liked
  counts more, and so does a person who likes little. This is one query in SQL.
- **Alternatives.** Learned vectors for posts and readers need training, and a new post has none. Without the weights,
  the busiest accounts would decide what everyone sees.
- **Consequences.** Readers without a like in the last day get popular posts. The query looks at 300 likers of a crowded
  post and at those who came after the last stored hour. Reading all of them would take many times as long.

## 32. Compare whole lists, not samples

- **Context.** A case has hundreds of thousands of posts to choose from. Published comparisons often rank the right
  answer among a hundred random ones, which is cheap.
- **Decision.** Every method orders all posts that a case offers, and the places of the right answers in this order
  count.
- **Alternatives.** Measures on samples do not always
  [keep the order of the methods](https://doi.org/10.1145/3394486.3403226).
- **Consequences.** The numbers are lower than those of papers that use samples, and cannot be compared with them.

## 33. Describe posts by a table of word vectors

- **Context.** A new post has no likes yet, so its text has to say whom it may interest. One day has 1.7 million posts
  that may be offered, in many languages.
- **Decision.** [A table with a vector for each of 500,000 tokens](https://huggingface.co/minishlab/potion-multilingual-128M).
  The text gets the average, which is turned to the 128 directions with the largest differences and stored in one byte
  per number. A day takes half a minute on a laptop.
- **Alternatives.** Language models know the order of the words, but would need hours for each day. Learning words from
  the likes alone needs more than two days of them.
- **Consequences.** Posts in different languages about the same thing get similar vectors. Irony and negations are lost.

## 34. Let the ranker learn on the day after the towers

- **Context.** The ranker reads the scores of the two towers. For likes that the towers learned from, these scores are
  better than they will be on any later day.
- **Decision.** The towers learn on the first learning day and the ranker on the second. The ranker keeps these towers.
- **Alternatives.** Towers of the second day could score the first, but they would know the future of its cases.
  Teaching both on the same likes makes the ranker trust the towers too much.
- **Consequences.** The ranker has one day to learn from. The towers that are measured on their own learn on both days.

## 35. Tell the Flink job only what somebody asks for

- **Context.** For each account and post in the events, the job keeps totals of the last day. Two days of Bluesky have
  40 million likes between a million readers and three million posts.
- **Decision.** Before a replay, keys that no request names are left out of the events.
- **Alternatives.** The job could keep its totals on disk, which is slower and helps only when they do not fit into
  memory.
- **Consequences.** A replay of a day runs on a laptop. A live job does not know what will be asked, so it needs
  room for all keys.

## 36. Order what four methods find with boosted trees

- **Context.** An hour offers more than a million posts, too many for a model that looks at every pair of a reader and a
  post. Of the methods that find posts, following people with the same likes had the highest NDCG on the settings day.
- **Decision.** Popular posts, known authors, shared likes and the two towers name their first 200 posts each. Boosted
  trees order these by 22 numbers. This had [41% more NDCG](docs/ranker-protocol.md#what-thursday-chose) than the shared
  likes alone.
- **Alternatives.** The shared likes alone are one query and learn nothing. A logistic regression with five pairs of
  numbers has 4% less NDCG than the trees, and a neural network is not better than they are.
- **Consequences.** The ranker never shows what none of the methods finds, which is half of the right answers. All of
  them have to run for every reader. Decision 38 therefore asks whether each is worth it.

## 37. Prepare training data on one machine

- **Context.** The ranker learns from cases, their candidates and the counters of each. One day has 3.8 million rows for
  5% of the readers. A laptop [prepares it](results/ranker-models.json) in 23 minutes, with 6 GB for the database.
- **Decision.** One process with DuckDB prepares one day after the other.
- **Alternatives.** Spark would spread the work over a cluster. Without it, 90 days take a day and a half, once, and
  each new day 23 minutes.
- **Consequences.** There is no cluster to run. A day needs only itself and the day before it, so several machines could
  share the days if more readers are wanted.

## 38. Leave the two towers out of the ranker

- **Context.** The towers are the most complex part of the ranker: two networks that learn, a vector for every text, and
  a search among all posts for every reader. On their own, they are behind the shared likes.
- **Decision.** The ranker orders popular posts, posts by known authors and shared likes. It does without the towers if
  this costs less than 2% of its NDCG, a limit that was set before the
  [comparison](docs/ranker-protocol.md#the-ranker-without-the-two-towers). It costs 0.4%.
- **Alternatives.** With the towers, the methods find 48% of the right answers instead of 45%. Hardly any of these posts
  get to the first places, so readers would not notice.
- **Consequences.** No network has to learn, and no text model has to run. A post without a like can only be found for
  readers who know its author. On the [test day](docs/ranker-protocol.md#what-friday-showed), this ranker had 38% more
  NDCG than the shared likes.

## 39. Rank live from memory, without Kafka and Flink

- **Context.** On the test day, posts and likes up to a minute old brought 51% more NDCG than hourly ones. Fresh
  counters alone brought 2.3%, but only for posts that an hourly job knew already. For a post from the last minutes,
  that job has counted nothing yet.
- **Decision.** One process keeps the last day of likes and posts in memory. When a reader asks, it finds posts there
  and counts from the same likes, by the shared definition file.
- **Alternatives.** Kafka and Flink keep counters up to date, but do not find posts. The likes would have to be in
  memory next to them. The SQL of the comparison reads whole tables, which is quick for thousands of cases and slow for
  one.
- **Consequences.** A third engine computes the features, so tests hold it to the SQL. The process has to run all the
  time and needs [1.5 GB](results/ranker-live-speed.json) of memory. While it starts again, readers get the popular
  posts. The Flink job stays for replays and as a check of the definitions.

## 40. Keep each hour of the live state as a sorted block

- **Context.** The state holds more than 20 million likes and gets up to 300 more in a second. A request looks for the
  likes of some posts, of some authors and of a thousand people.
- **Decision.** Every hour is one block, sorted by post, with an index for authors and one for readers. It is sorted
  when the hour is over. New likes go into a small block, which is merged into that of the hour now and then.
- **Alternatives.** One table for the whole day would have to be merged every few seconds. A database on disk would
  survive a restart by itself, but a request would read thousands of places on the disk.
- **Consequences.** A request looks into some 26 blocks one after the other. Old hours are dropped without any work, and
  each hour is written to disk once.

## 41. Ask the ranker over HTTP, and show popular posts when it cannot answer

- **Context.** Bluesky waits five seconds for a feed. The ranker needs 1.5 GB of memory that must not get lost, so it is
  one process that runs all the time. It can be down, late, or without anything for a reader.
- **Decision.** The feed service checks the reader, asks the ranker over HTTP, and has a limit for every step. Whatever
  goes wrong, the reader gets the popular posts, and the reading history says why.
- **Alternatives.** The ranker could answer Bluesky itself, but then nothing answers while it is down. The service could
  rank by itself, but functions on AWS lose their memory at any time.
- **Consequences.** Each visit costs one more request between two machines. A broken ranker shows only as a larger share
  of popular posts, so that share has to be watched.

## 42. Leave out seen posts before Bluesky checks the list

- **Context.** Bluesky's post check takes 25 posts per question, and a visit gets the first 100. Somebody who opens the
  feed often has seen most of the posts that rank first.
- **Decision.** The feed service sends the ranker what the reader has seen here in the last day. The ranker leaves it
  out, keeps two posts per author, and only then has the first 100 checked.
- **Alternatives.** The service could leave them out of the finished list. That is simpler, but would leave little of it
  for those who come often. Checking all 400 candidates takes four times as many questions.
- **Consequences.** The ranker learns for a moment what somebody has seen, and keeps none of it. The service has to read
  the reading history, not only write it. Readers whose app does not report what they see get some posts again.

## 43. Let the live ranker teach its own model

- **Context.** A model works only with the numbers that it learned from. The offline test took them from SQL and a Flink
  job, which needs 25 minutes for a day.
- **Decision.** A stored day is played through the live state, and the live ranker finds and counts for 5,000 cases. The
  model that learns from them is kept if it beats shared likes on the next day.
- **Alternatives.** The SQL gives the same numbers, but one more program would have to stay the same as the live one.
  More cases would take longer: the ranker needs some 40 ms for each.
- **Consequences.** Teaching and comparing take 11 minutes on a laptop, without Java. The model had
  [69% more NDCG](results/ranker-live-model.json) than shared likes on 1,500 cases of the next day.

## 44. Let both lists take turns in half of the visits

- **Context.** Offline, the ranker is far ahead of the popular posts, but only readers can say whether they like its
  list more. The feed starts with few readers.
- **Decision.** In half of the visits, the list for the reader and the popular one take turns, and a coin decides in
  each round which one goes first. A like counts for the list that brought the post, and every reader counts once.
- **Alternatives.** Giving each reader only one of the lists needs many times more readers, because people differ much
  in how often they like something. Asking readers which list is better would show what they say, not what they do.
- **Consequences.** 200 readers are enough if 60% favour one list. In these visits, half of the posts are not made for
  the reader. The privacy notice says so. The number of readers has to be fixed before anybody looks at the result.

## 45. Show one's own list without storing anything

- **Context.** The first list to judge is that of the operator. It needs a day of the stream, which holds what millions
  of people did.
- **Decision.** One command reads the day into memory and shows the list on a local page, next to the popular posts and
  without names. It writes no file, holds nothing older than 24 hours, and ends by itself after two hours.
- **Alternatives.** A file with the list could be read later, but would have to be deleted by hand. With a copy of the
  state on disk, a second look would not need the download again.
- **Consequences.** Every start reads about 10 GB. The model has seen 24 hours at training, and here some of the oldest
  hour is missing, which changes the counters a little.
