# Protocol for the ad test

This says what the test on the test days will do, and what has been decided for it. It is committed before any test day
is read. So far, code has only counted the ads and clicks of these days, to compare them with the published numbers. The
test days are opened once, for click models and bids together.

## Days

| | June 2013 | October 2013 |
|---|---|---|
| Campaigns | 1458, 3358, 3386, 3427, 3476 | 2259, 2261, 2821, 2997 |
| Settings chosen on | 8 and 9 June | taken from June |
| Models and bids compared on | 10 to 12 June | the last training day of each campaign |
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
level. The test files do not say when an ad was clicked, so there every click counts as in time. The slope of the
predictions is not corrected.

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

## Bids

Every strategy gets the same requests in the same order, the same budget, and the chance of a click from the logistic
regression with its moving level. From simple to complex, each adds one thing to the one before:

| Strategy | What it bids |
|---|---|
| Fixed bid | The same for every ad |
| Linear bid | The chance of a click times a factor |
| **Paced bid** (used) | The same, but the factor follows the money that is left |
| Paced bid, corrected for the price | The same, and it knows that cheap ads are clicked less often than predicted |

**Budget.** 1/2, 1/8 and 1/32 of what the campaign usually spent per day. It is the same for every day and is never
exceeded. What is left at midnight is lost.

**Replay.** A bid wins an ad if it is higher than the recorded price, and pays that price. The logs only have ads that
iPinYou won, so a high bid cannot win anything else. iPinYou's own bid is no upper limit, because some ads cost more
than the bid that was logged for them.

**Level.** Every strategy moves its level with the clicks on ads that it bought itself.

**From the days that the click model learned from:**

- the fixed bid: the one of 5, 10, 15 and so on up to 300 that would have bought the most clicks with this budget,
- the first factor: the one that would have spent the right share of the money,
- the usual cost and the usual number of requests per day.

**The test files hold fewer ads per day.** For campaign 1458, 205,000 were published for a test day and 440,000 for a
training day. In the test, a campaign therefore expects the published number of ads per test day as requests, and its
usual cost is lowered in the same proportion. The fixed bid and the first factor are still learned from the training
days as they are. A strategy learns nothing else about the test days before they begin.

The proportion is taken from the training days that are used, as the logs show them. The published numbers for the
training files of October also count days that overlap with the test.

### Pace

After every thousandth of the usual requests, the share of the money that is left is divided by the share of the
requests that is still to come. The first factor is multiplied by this ratio, to the power of 2, but never by more than
4 or less than 1/4. At least 2% of the requests are always expected to come.

The power was chosen from 0.5, 1 and 2, and the limit from 2 and 4, by the predicted clicks that they bought on 8 and 9
June with all three budgets. The pace first reacted every five minutes. That was changed after a look at 10 June, when
all requests of campaign 3358 came within one hour. The comparison may therefore flatter the pace a little. The test
cannot.

### Price

On cheap ads, the model predicts too many clicks. Other bidders seem to know why they are worth little. On 8 and 9 June,
the chance of a click was the predicted one times (price / 104) to the power of 0.225. The price is only known once an
ad is won, but this is enough for a better bid: the highest price at which the ad would still be worth it. The last
strategy bids that.

### Choice

With 1/8 of the usual cost, on the days on which the models were compared, the simplest strategy stays unless the next
one buys more clicks and the 95% interval of the difference does not include zero. Viewers are drawn again as above.

**Decision.** The paced bid is used. The correction for the price did not buy more clicks.

### The test of the bids

In the same run as the test of the click models:

1. With 1/8 of the usual cost, two questions in this order: does the linear bid buy more clicks than the fixed bid, and
   does the paced bid buy more than the linear bid? The second answer only counts if the first is yes.
2. Reported for all four strategies, all three budgets and both months, with intervals: the clicks, the cost per click,
   the share of the budget that was spent, how evenly it was spent, and predicted against actual clicks on the ads that
   were bought. Next to them stand the paced bid with a level that does not move, and what the best factor would have
   bought, had it been known in the morning.
3. To check the replay, the fixed bid runs once more by the [published rules](https://arxiv.org/abs/1407.7073): one
   budget for all test days of a campaign, as a share of what they really cost. The published clicks are 1,909, 628 and
   242 for 1/2, 1/8 and 1/32.

**The smallest gain that the test can see.** The test days have 3,230 clicks. If they are like the measured days, a gain
of this size is seen in four of five cases, and smaller ones less often:

| Budget | Linear over fixed bid | Paced over fixed bid | Paced over linear bid |
|---|---|---|---|
| 1/2 | 6% | 7% | 3% |
| 1/8 | 20% | 20% | 4% |
| 1/32 | 44% | 48% | 7% |

**The choice stays** here as well, and so does what is said above about mistakes.

## Running it

```bash
uv run ad-bidding rehearse
uv run ad-bidding --write results/ad-test.json test
```

`rehearse` does the whole test on the days on which the models were compared. They are made to look like the test files:
without the times of the clicks, and with as few ads per day. `test` opens the test days. It needs committed code,
writes only to this file, and refuses if the file exists.
