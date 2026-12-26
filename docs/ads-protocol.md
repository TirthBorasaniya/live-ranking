# Protocol for the ad test

This says what the test on the test days will do, and what has been decided for it. It is committed before any test day
is read. So far, code has only counted the ads and clicks of these days, to compare them with the published numbers.

The part on click models is complete. The part on bidding follows, and the test days stay closed until it is committed
here as well. They are opened once, for both.

## Days

| | June 2013 | October 2013 |
|---|---|---|
| Campaigns | 1458, 3358, 3386, 3427, 3476 | 2259, 2261, 2821, 2997 |
| Settings chosen on | 8 and 9 June | taken from June |
| Models compared on | 10 to 12 June | the last training day of each campaign |
| **Test** | **13 to 15 June** | **22 to 25, 27 to 28, 23 to 26, 26 to 27 October** |

No model is judged on days that led to its settings. The speed of the level is the one exception (below). 10 to 12 June
was a [public holiday](https://www.gov.cn/zwgk/2012-12/10/content_2286598.htm) in China. The test days in June were not.

## What a model may know

- **It learns from everything that was known before its first day:** the training days of all campaigns, for October
  also those of June. No model learns from a test day, not even from one of another campaign that lies before its own.
- **A click counts if it was known by then.** Later clicks on earlier ads are treated as if there had been none.
- **Facts:** campaign, exchange, size, position on the page, format, site, slot, floor price, operating system and
  browser.
- **Counters stand still from the first day of a period.** A bidder only learns from ads that it buys, so it does not
  know how a site did with others. The trees use counters. The other models do not.
- **Not used:** the user tags, because they [give the clicks away](ad-logs.md#user-tags-are-not-used), and the price
  paid and iPinYou's own bid, because they are not known before a bid.

## Models

Four kinds, from simple to complex: the average of the campaign, logistic regression, boosted trees, and a neural
network. Each may choose from a few settings, listed in `ad_bidding/compare.py`. They learn from all clicks and from
every tenth ad without one, which counts for ten.

**Rule.** The measure is the log loss on all measured ads of June and October together, with the moving level described
below for every model. The simplest model stays unless a more complex one has a lower loss and the 95% interval of the
difference does not include zero.

**Intervals.** Viewers are drawn again 2,000 times in 1,000 groups, because the ads of one viewer are not independent.

**Decision.** Logistic regression is used for bids. Its settings, and those that the other models go into the test with,
are in `ad_bidding/protocol.py`.

## Level

Click rates move from day to day. For each campaign, actual clicks are compared with predicted ones, and the next
predictions are raised or lowered by the same factor.

| Setting | Value |
|---|---|
| Predicted clicks that speak for no change | 20 |
| Outcomes lose half of their weight in | 12 hours |
| An outcome counts, click or not | 2 hours after the ad |
| The level changes every | 10 minutes |

These values were chosen with logistic regression, on the days on which the models were compared. The level hardly moved
on 8 and 9 June, so those days could not tell. A click that comes later than two hours after its ad does not move the
level. The slope of the predictions is not corrected.

## The test of the click models

One command, run once, from committed code:

1. The models learn as described above and predict every ad of the test days. The level moves with the clicks on ads
   that are at least two hours old, as if all of these ads had been bought.
2. Reported for all four models, for both months and together, each with its interval: the loss saved compared with the
   campaign average, how often a click scores higher than another ad, and how many clicks an eighth of the money buys.
3. Reported for the chosen model: predicted against actual clicks by month, campaign, day, time of day, exchange and
   price, with a level that was learned and with one that moves, and the slope.

**Goal.** With the moving level, predicted clicks are within 10% of actual clicks in each month.

**The choice stays.** If another model does better in the test, this is reported, and bids still use logistic
regression. The goal may be missed as well. Nothing is tuned afterwards.

**Mistakes.** If the run stops before it writes its results, the error is fixed and it runs again. If a mistake is found
later, the first results stay in the repository next to the corrected ones, with the reason.

## Bidding

Not complete. Settled so far:

- Budgets of 1/2, 1/8 and 1/32 of what the campaign really spent on each day. They are never exceeded.
- A bid wins if it beats the recorded price, and pays that price. Bids are capped at iPinYou's own.
- Every strategy moves its level with the clicks on ads that it bought itself.

To be added before the test days are opened: the settings of the pacing and of each strategy, chosen on training days,
and the order in which the strategies are compared.
