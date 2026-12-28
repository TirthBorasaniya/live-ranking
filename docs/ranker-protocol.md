# Protocol for the Bluesky ranker

This says how rankings for Bluesky readers are compared, and what has been decided for it. It is committed before any
post or like of these days is read. So far, only the number of their events is known. The last day is a sealed test. It
is opened once.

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
| People who liked the same posts | Looks up the reader's last likes and who else liked these posts, and adds up what these people liked |
| Ranker | Takes the posts that several methods find, and orders them by counters, age and the scores of the methods |

All of them know what an hourly job had stored by then. An hour is stored 10 minutes after its end, so they are 10 to 70
minutes behind. Popular leaves out the limit of two posts per author of today's feed, and so do the others.

**People who liked the same posts.** A person gets 1/n for every shared post, if n people liked it. The sum is divided
by the number of likes that the person gave in the last day. Both numbers may be taken to a power. The people with the
highest sums are kept, and each adds their sum to every post that they liked, less for older likes. If this finds fewer
than 500 posts, popular ones follow. Settings start with the values in bold and are tried in this order, one after the
other. The value with the highest NDCG on Thursday stays.

| Setting | Values |
|---|---|
| Last likes of the reader | 20, **50**, 200 |
| Power for the likers of a post | 0, 0.5, **1** |
| Power for the likes of a person | 0, **0.5**, 1 |
| People | 50, **200**, 1000 |
| A like loses half of its weight in | 3, **6**, 24 hours |

**The ranker** and the other methods that find posts for it are not built yet. This page will list their settings before
Thursday is used to choose from them.

## Measures

- **NDCG at 30** decides. It is 1 if the right answers come first, and lower the later they come. Only the first 30
  places count.
- **Recall at 100** is reported next to it: the share of the right answers that are among the first 100 places.

Both look at the order of all offered posts, not at a sample of them. Every case counts the same.

**Intervals.** Readers are drawn again 2,000 times in 1,000 groups, because the cases of one reader are not independent.

**Rule.** The simplest method stays unless a more complex one has a higher NDCG and the 95% interval of the difference
does not include zero. Readers with few and with many likes are also reported on their own. They do not decide.

## Seconds against hours

The same ranker is learned twice, from the same cases and the same posts, and each side learns from its own counters:

- **Fresh:** the Flink job gets the events up to a minute late and in random order, and answers for 60 seconds before
  the case.
- **Hourly:** the shared SQL answers for the end of the last stored hour.

The gain is also shown by the age of the liked post. In a second comparison, posts that were written after the stored
hour are taken away from the hourly side, as a reader would notice it.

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
