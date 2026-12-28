# Protocol for the Bluesky ranker

This says how rankings for Bluesky readers are compared, and what has been decided for it. Each part was committed
before the settings day was used for it. The last day stayed sealed until all of it was committed. It was opened once, on
28 December 2026, and [What Friday showed](#what-friday-showed) has the results.

**Questions**, in this order:

1. Does a personal order of posts show readers earlier what they like than the feed of popular posts does? Is it enough
   to follow the people who liked the same posts, or does a learned ranker do better?
2. Does data that is updated in seconds rank better than hourly data? How much of this do the counters bring?

## Days

Five days of December 2026, midnight to midnight UTC. All of them are weekdays, so nothing here says how weekends are.

| Day | Use |
|---|---|
| Monday 7 | History only |
| Tuesday 8 and Wednesday 9 | Models learn |
| Thursday 10 | All settings are chosen |
| **Friday 11** | **Test** |

The ranking code refuses to read the test day, except in the final test. The purge reads it as well: it applies the
deletes of all days to all days, because deleted posts must not stay in storage.

## Cases

- **A case** is one reader at the moment just before their first like in an hour of the clock. 5% of the readers are
  drawn by a checksum of their account id. Counters see the likes of everyone.
- **Right answers** are the posts that this reader likes from then on, for one hour. A like that was undone later does
  not count. A case without a right answer is left out, because it cannot tell two orders apart.
- **Hours.** Cases begin between 01:00 and 22:59, so that the hour after each case lies on the same day.
- **Offered** are all posts of the last 24 hours that are no replies, are not marked as unsafe by their author, and are
  in a language of the posts that the reader liked. If no language is known, posts in all languages are offered. A post
  without a language counts as a language of its own. Deleted posts, the reader's own posts and those that the reader
  liked before are not offered.
- **What is left out is reported:** how many likes go to replies, to older posts and to new languages.

Nobody knows what these readers were shown. A post without a like is therefore unknown, not disliked.

## Only the past

Everything about a case was known before it and is at most 24 hours old, counted from the case or from the last stored
hour. A test replaces everything from the moment of a case on, once by nothing, once by other events, and once by a
flood of likes, deletes and leaving accounts. The offered posts, their order and their counters must stay the same.

Posts and likes that were deleted before the download are missing, also for the time before they were deleted. This is
the same for every method.

### One day of history

The first cases are on Tuesday, so the history day is all that is stored before them. For the rules on this page that is
enough: a test leaves out everything before the history day and gets the same cases, orders and counters. The rules were
made to fit, and this has a price:

| What needs more than a day | What is done | What it affects |
|---|---|---|
| The counter of a reader's likes for an author in seven days | It is not used. One for 24 hours was added. | Loyalty to an author counts only if it showed in the last day |
| The list for the first ten minutes of Tuesday, which would need an hour of Sunday | Cases begin at 01:00 on every day | One hour less per day |
| Knowing who is new on Bluesky | Readers are divided by their likes in the last day: fewer than 5, or 5 and more | Regular users who took a day off are among those with few likes |
| A longer memory for tastes | Every method knows 24 hours, on every day | A service that keeps 90 days knows its readers better. Personal methods may do better there than here. |

A post of Sunday that was edited or sent again on Monday looks new, and so does a like that was sent again. Both are
rare.

**How much a longer memory would help is measured on Thursday,** which has three days before it. The shared likes run
there with 24, 48 and 72 hours, next to the share of cases with an earlier like. The choice does not depend on it, and
Friday uses 24 hours. The learning days have less to look back on, and a model must not see more on the test day than it
learned from.

## Ways to order posts

From simple to complex:

| Method | How |
|---|---|
| Popular | The score of today's feed: each like loses half of its weight every 3 hours, and a post needs 5 likes |
| Known authors | New posts by the authors whose posts the reader liked in the last day |
| People who liked the same posts | Looks up the reader's last likes and who else liked these posts, and adds up what these people liked |
| Two towers | One network turns a post into a vector, and another one the reader. The product of both says how they fit. |
| Ranker | Takes the first 200 posts of each method above, and orders them by counters, age and what the methods say |

All of them know what an hourly job had stored by then. An hour is stored 10 minutes after its end, so they are 10 to 70
minutes behind. Popular leaves out the limit of two posts per author of today's feed, and so do the others. If a method
finds fewer than 500 posts, popular ones follow.

Settings start with the values in bold and are tried in the order of the tables, one after the other. The value with the
highest NDCG on Thursday stays. The values to choose from come from trials on the two learning days.

**Known authors.** A post counts n to a power if the reader liked n posts of its author. This is multiplied by one plus
the likes of the post, to another power, and gets smaller with the age of the post.

| Setting | Values |
|---|---|
| Power for the likes that the author got from the reader | 0, **0.5**, 1 |
| Power for the likes of the post | 0, **0.25**, 0.5 |
| A post loses half of its weight in | 0.5, 1, **2**, 4 hours |

**People who liked the same posts.** A person gets 1/n for every shared post, if n people liked it. The sum is divided
by the number of likes that the person gave in the last day. Both numbers may be taken to a power. The people with the
highest sums are kept, and each adds their sum to every post that they liked, less for older likes.

| Setting | Values |
|---|---|
| Last likes of the reader | 20, **50**, 200 |
| Power for the likers of a post | 0, 0.5, **1** |
| Power for the likes of a person | 0, **0.5**, 1 |
| People | 50, **200**, 1000 |
| A like loses half of its weight in | 0.5, 1, 2, 3, **6**, 24 hours |

The first list ended at 3 hours, and Thursday chose that. On Wednesday, a day to learn from, shorter times were better
still, and larger values of the other settings were not. The three shorter times were added for this reason, and
Thursday was run again. Without them, a ranker would have been compared with something weaker than it had to be.

**Two towers.** A post is described by its text, author, language and media, and by its age and its likes at the end of
the last stored hour, but never by its number. The text becomes a vector with a
[small model for 101 languages](https://huggingface.co/minishlab/potion-multilingual-128M). A reader is described by the
posts that the reader liked last. The networks learn from 20% of the readers on both learning days: they have to tell a
right answer from thousands of other posts of the same hour. Popular posts are drawn more often as others, which is
corrected for.

| Setting | Values |
|---|---|
| Length of a learning step | 0.005, **0.01** |
| How often the networks see every case | 4, **8**, 16 |
| Length of the vectors | **64**, 128 |
| Last likes of the reader | 10, **30**, 100 |

**The ranker** knows 22 numbers about each post: the 15 counters, the age, the place on the list of each method, and the
scores of the shared likes and the towers. It learns on Wednesday, from the right answers among its posts and 30 others
per case, which stand for all others. Its towers learned on Tuesday only, because scores for likes that they had
already seen would look better than they are. It keeps these towers on later days.

Three kinds of models learn. For each kind, the setting with the highest NDCG on Thursday stays.

| Model | Settings |
|---|---|
| Logistic regression, on steps of these numbers | With and without five pairs of numbers; shrinkage 2 or 8 |
| Boosted trees | 15 or 63 leaves; 200 or 400 trees |
| Neural network, on the same steps | Products of vectors, or a hidden layer of 32 |

**Does the ranker need the two towers?** They are its most complex part: two networks, a vector for every text, and a
search among all posts. The chosen model therefore learns once more without them, from the posts of the three other
methods and 20 numbers. If this ranker has less than 2% less NDCG on Thursday, the towers are left out.

## Measures

- **NDCG at 30** decides. It is 1 if the right answers come first, and lower the later they come. Only the first 30
  places count.
- **Recall at 100** is reported next to it: the share of the right answers that are among the first 100 places.

Both look at the order of all offered posts, not at a sample of them. Every case counts the same.

**Intervals.** Readers are drawn again 2,000 times in 1,000 groups, because the cases of one reader are not independent.

**Rule.** The simplest method stays unless a more complex one has a higher NDCG and the 95% interval of the difference
does not include zero. Readers with few and with many likes are also reported on their own. They do not decide.

## Seconds against hours

The chosen ranker learns three times, from the same cases on Wednesday. Each one learns from what it would know live:

| Ranker | Posts and scores of the methods | Counters |
|---|---|---|
| Hourly | Last stored hour | Last stored hour, from the shared SQL |
| **Fresh counters** | Last stored hour | One minute before the case, from the Flink job |
| Everything fresh | Shared likes and known authors one minute before the case | One minute before the case, from the Flink job |

The first two order the same posts, and only their counters differ. This shows what fresh counters bring alone. The third
also finds posts that are too new for an hourly job, as a reader would notice it.

The Flink job gets each event and request up to a minute late and in random order. It therefore answers for 60 seconds
before the case. The gain is also shown by the age of the liked post. Fresh counters differ for every case, so this part
is measured for 1% of the readers.

## What Thursday chose

Thursday had 115,673 cases of 40,529 readers, with 579,263 right answers. All numbers come from the day that chose the
settings, so they are a little too good. Ranges are 95% intervals.

| Method | Chosen settings | Results |
|---|---|---|
| Known authors | Powers 0.5 and 0.25; half of the weight in 2 hours | [file](../results/ranker-known-authors.json) |
| People who liked the same posts | Last 200 likes; powers 0.5 and 0.5; 1,000 people; half of the weight in 1 hour | [file](../results/ranker-shared-likes.json) |
| Two towers | Steps of 0.01; every case 16 times; vectors of 128; last 100 likes | [file](../results/ranker-towers.json) |
| Logistic regression | With pairs; shrinkage 8 | [file](../results/ranker-models.json) |
| Boosted trees | 63 leaves; 400 trees | [file](../results/ranker-models.json) |
| Neural network | Hidden layer of 32 | [file](../results/ranker-models.json) |

Some of these values are the largest of their list. For the people who liked the same posts, larger ones had not been
better on Wednesday. For the two towers, the last step of each setting brought at most 3.4%. They are 27% behind the
shared likes, so longer lists would hardly have closed the gap.

### All methods on the same cases

| Method | NDCG at 30 | Recall at 100 | NDCG over popular | NDCG, few likes | NDCG, many likes |
|---|---|---|---|---|---|
| Popular | 0.0189 | 7.1% |  | 0.0204 | 0.0184 |
| Known authors | 0.0915 | 16.4% | +384% (+369% to +399%) | 0.0597 | 0.1025 |
| People who liked the same posts | 0.1006 | 24.7% | +432% (+417% to +447%) | 0.0622 | 0.1139 |
| Two towers | 0.0738 | 19.0% | +290% (+280% to +301%) | 0.0363 | 0.0868 |
| Ranker: logistic regression | 0.1357 | 29.6% | +618% (+598% to +639%) | 0.0794 | 0.1552 |
| **Ranker: boosted trees (chosen)** | 0.1415 | 30.1% | +648% (+628% to +670%) | 0.0871 | 0.1603 |
| Ranker: neural network | 0.1405 | 30.0% | +644% (+623% to +665%) | 0.0858 | 0.1595 |

- **People who liked the same posts beat the two towers.** The networks have 27% (25% to 28%) less NDCG. They learned
  from two days only. Whether more days would be enough is open.
- **The ranker beats every single method.** Even a logistic regression has 35% (34% to 36%) more NDCG than the shared
  likes. Boosted trees add 4% (4% to 5%) to that, and the neural network is not better than they are. By the rule above,
  the ranker therefore uses **boosted trees**.
- **The ranker can only order what the four methods find.** That is 533 posts per case, with 48% of the right answers.
  It would be 39% without the shared likes, 42% without the known authors, 45% without the towers, and 47% without the
  popular posts.

**What is left out.** 140,265 moments were drawn, and 24,592 of them had no right answer. Of all likes in the hour after
these moments, 52% are right answers. Another 18% went to posts older than a day, 12% to replies, 12% to posts that were
written after the moment, 5% to posts marked as unsafe, and 2% to posts in a language that was new for the reader.

### The ranker without the two towers

| Ranker | NDCG at 30 | Recall at 100 | Right answers that it can find | Numbers |
|---|---|---|---|---|
| With the two towers | 0.1415 | 30.1% | 47.8% | 22 |
| Without them | 0.1410 | 29.6% | 44.6% | 20 |

Without the towers, the ranker has 0.4% (0.1% to 0.6%) [less NDCG](../results/ranker-without-towers.json). Readers with
many likes lose 0.5% (0.2% to 0.7%). For those with few likes, the difference is within chance. This is less than 2%, so
**the towers are left out**. The ranker takes posts from three methods and knows 20 numbers. No text has to be turned
into a vector any more.

### Fresh against hourly

This part has 23,122 cases of 8,197 readers. Its [results](../results/ranker-freshness.json) are those of the boosted
trees that still knew the two towers:

| Ranker | NDCG at 30 | Recall at 100 | NDCG over hourly |
|---|---|---|---|
| Hourly | 0.1366 | 29.1% |  |
| Fresh counters | 0.1387 | 29.5% | +1.5% (+0.8% to +2.1%) |
| Everything fresh | 0.2027 | 41.0% | +48.3% (+45.4% to +51.5%) |

- **Fresh counters alone bring little:** 1.5% (0.8% to 2.1%) more NDCG for the same posts. It is more than chance.
- **Fresh lookups bring much:** 48% (45% to 52%) more. The shared likes and the known authors then find posts that are
  too new for an hourly job. 28% of the right answers were at most an hour old.

This is the share of the liked posts that are among the first 30 places, by their age:

| Age of the liked post | Right answers | Hourly | Fresh counters | Everything fresh |
|---|---|---|---|---|
| Up to 1 hour | 32,105 | 9.1% | 9.3% | 35.7% |
| 1 to 6 hours | 42,880 | 31.4% | 32.0% | 29.3% |
| 6 to 24 hours | 40,947 | 15.5% | 15.8% | 13.6% |

New posts take places from older ones, so these are found a little less often. One in 50 answers of the Flink job was
compared with SQL: 3,955,738 values, and none was different. No event came too late for it.

People who read a feed in the order of time see new posts first, and so they like these. That favours a fresh ranker in
this comparison. How much of the gain is left with real readers is open.

### A longer memory

People who liked the same posts, looked up in one, two and three days:

| Memory | Cases with an earlier like | NDCG at 30 | Over 24 hours | Over 24 hours, few likes |
|---|---|---|---|---|
| 24 hours | 88% | 0.1006 |  |  |
| 48 hours | 94% | 0.1143 | +14% (+13% to +14%) | +58% (+54% to +61%) |
| 72 hours | 96% | 0.1185 | +18% (+17% to +19%) | +81% (+77% to +86%) |

Friday uses 24 hours all the same, as said above. A service that keeps more days can do better than these numbers.

## The test day

One command opens Friday: `bluesky-ranker test`. It refuses to run if its report exists. The ranker learns from
Wednesday again, with the settings above and without the two towers. The same test has run on Thursday as a
[rehearsal](../results/ranker-rehearsal.json).

Two questions are answered. The answer is yes if the 95% interval of the gain lies above zero:

1. **Does the ranker have more NDCG than the best simple method?** By Thursday's results, that is people who liked the
   same posts.
2. **Does fresh data bring more NDCG than hourly data?** The ranker with everything fresh is compared with the hourly
   one. What fresh counters bring alone is reported next to it.

Before Thursday, the second question was about counters only. Thursday showed that most of the gain comes from newer
posts and likes, so it now covers all fresh data.

Also reported are popular posts and known authors, readers with few and with many likes apart, and both gains by the age
of the liked post.

If Friday is like Thursday, a gain of the size in the last column is found in four of five cases, and a smaller one less
often:

| Question | Gain on Thursday | Smallest gain |
|---|---|---|
| 1. Ranker over people who liked the same posts | +40% (+39% to +41%) | 1.8% |
| 2. Fresh data over hourly data | +49% (+46% to +52%) | 4.4% |
| Fresh counters alone | +1.7% (+1.1% to +2.3%) | 0.9% |

The choice stays, whatever the test says. If the run stops before it writes its results, the error is fixed and it runs
again. If a mistake is found later, the first results stay in the repository next to the corrected ones, with the
reason.

## What Friday showed

The test ran once, from commit 04a414c, and nothing was changed afterwards. Friday had 120,225 cases of 41,180 readers,
with 606,192 right answers. All numbers are in [its results](../results/ranker-test.json).

| Question | Gain on Thursday | Gain on Friday | Answer |
|---|---|---|---|
| 1. Does the ranker beat people who liked the same posts, the best simple method? | +40% (+39% to +41%) | +38% (+37% to +39%) | **Yes** |
| 2. Does fresh data beat hourly data? | +49% (+46% to +52%) | +51% (+48% to +54%) | **Yes** |
| Fresh counters alone | +1.7% (+1.1% to +2.3%) | +2.3% (+1.7% to +2.9%) | Yes |

The ranker gains a little less than on Thursday, the day that chose its settings. The gain from fresh data is about the
same on both days.

### All methods on Friday

| Method | NDCG at 30 | Recall at 100 | NDCG over popular | NDCG, few likes | NDCG, many likes |
|---|---|---|---|---|---|
| Popular | 0.0189 | 6.9% |  | 0.0202 | 0.0185 |
| Known authors | 0.0863 | 15.5% | +357% (+343% to +370%) | 0.0592 | 0.0956 |
| People who liked the same posts | 0.0978 | 24.1% | +417% (+404% to +430%) | 0.0628 | 0.1097 |
| Ranker | 0.1347 | 28.7% | +612% (+592% to +631%) | 0.0859 | 0.1514 |

### Fresh data on Friday

This part has 24,122 cases of 8,285 readers. One in 50 answers of the Flink job for Wednesday and Friday was compared
with SQL: 3,605,917 values, and none was different. No event came too late for it.

| Ranker | NDCG at 30 | Recall at 100 | NDCG over hourly |
|---|---|---|---|
| Hourly | 0.1341 | 28.4% |  |
| Fresh counters | 0.1372 | 28.8% | +2.3% (+1.7% to +2.9%) |
| Everything fresh | 0.2024 | 40.7% | +50.9% (+47.8% to +54.1%) |

### Few and many likes

Readers with few likes gave fewer than 5 in the last day. They have 25% of the cases in both parts.

| Readers | Ranker over shared likes | Fresh data over hourly | Fresh counters alone |
|---|---|---|---|
| Few likes | +37% (+34% to +40%) | +25% (+19% to +31%) | +2.0% (+0.7% to +3.3%) |
| Many likes | +38% (+37% to +39%) | +56% (+52% to +59%) | +2.4% (+1.7% to +3.0%) |

### New and older posts

This is the share of the liked posts that are among the first 30 places, by their age. The gain is that of the last
order over the first one. For the ranker and the shared likes:

| Age of the liked post | Right answers | People who liked the same posts | Ranker | Gain |
|---|---|---|---|---|
| Up to 1 hour | 176,393 | 3.0% | 8.4% | +176% (+167% to +186%) |
| 1 to 6 hours | 226,681 | 26.4% | 31.4% | +19% (+18% to +20%) |
| 6 to 24 hours | 203,118 | 13.1% | 16.3% | +24% (+22% to +26%) |

For fresh and hourly data:

| Age of the liked post | Right answers | Hourly | Fresh counters | Everything fresh | Gain |
|---|---|---|---|---|---|
| Up to 1 hour | 35,404 | 8.2% | 8.4% | 36.0% | +337% (+311% to +370%) |
| 1 to 6 hours | 45,281 | 31.0% | 31.7% | 28.6% | -8% (-9% to -6%) |
| 6 to 24 hours | 39,752 | 16.7% | 17.3% | 14.6% | -12% (-14% to -10%) |

### Limits

- **Nobody knows what these readers were shown.** The right answers are what they liked, wherever they saw it, so posts
  that other feeds showed them have an advantage. Only readers can tell whether an order is better.
- **With real readers, fresh data may bring less.** People who read a feed in the order of time see new posts first, and
  so they like these. That favours a fresh ranker here.
- **Finding posts is the limit.** The three methods find 422 posts per case, with 44% of the right answers. The ranker
  cannot show the others.
- **It is one Friday.** Weekends and other weeks may differ.
- **Every method knows 24 hours only.** On Thursday, three days of likes brought the shared likes 18% more NDCG.
- **Nothing ran live.** Fresh data was replayed from stored hours.
- **One list of settings became longer after a first look at Thursday,** as said above. Friday was not used for any
  choice.

## The sample

It stays on one computer, and only totals are published. Deletes made after the download do not reach it. It is
therefore deleted after the test, and on 26 January 2027 at the latest.
