# Protocol for the Bluesky ranker

This says how rankings for Bluesky readers are compared, and what has been decided for it. Each part was committed
before the settings day was used for it. The last day is a sealed test. It is opened once.

**Questions**, in this order:

1. Does a personal order of posts show readers earlier what they like than the feed of popular posts does? Is it enough
   to follow the people who liked the same posts, or does a learned ranker do better?
2. Do counters that are updated in seconds rank better than hourly ones?

## Days

Five days of December 2026, midnight to midnight UTC. All of them are weekdays, so nothing here says how weekends are.

| Day | Use |
|---|---|
| Monday 7 | History only |
| Tuesday 8 and Wednesday 9 | Models learn |
| Thursday 10 | All settings are chosen |
| **Friday 11** | **Test** |

The ranking code refuses to read the test day. Only the purge does: it applies the deletes of all days to all days,
because deleted posts must not stay in storage.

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

The first two order the same posts, and only their counters differ. This answers the question. The third also finds posts
that are too new for an hourly job, as a reader would notice it.

The Flink job gets each event and request up to a minute late and in random order. It therefore answers for 60 seconds
before the case. The gain is also shown by the age of the liked post. Fresh counters differ for every case, so this part
is measured for 1% of the readers.

## Before the test day is opened

These are added here and committed first:

1. the settings that Thursday chose, and the ranker,
2. the smallest gain that the test can show, from the spread of Thursday's cases,
3. what a longer memory brought on Thursday.

Then the test runs once, from committed code, and every result is reported. The choice stays, whatever the test says. If
the run stops before it writes its results, the error is fixed and it runs again. If a mistake is found later, the first
results stay in the repository next to the corrected ones, with the reason.

## The sample

It stays on one computer, and only totals are published. Deletes made after the download do not reach it. It is
therefore deleted after the test, and on 26 January 2027 at the latest.
