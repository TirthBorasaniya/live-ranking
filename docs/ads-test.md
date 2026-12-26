# The ad test

The test days were opened once, on 26 December 2026, by the rules of the [protocol](ads-protocol.md). The rules had been
committed before, and nothing was changed afterwards. This page has every result. The numbers come from
[results/ad-test.json](../results/ad-test.json), made with commit `5f09802`. Ranges in brackets are 95% intervals.

## In short

- **Both questions about the bids are answered with yes.** With 1/8 of the usual cost, the fixed bid bought 459 clicks,
  the linear bid 919 and the paced bid 990. The linear bid bought 100% more clicks (+83% to +120%) than the fixed bid,
  and the paced bid 8% more clicks (+4% to +11%) than the linear bid.
- **The predictions meet the goal.** With the moving level, the model predicted 0.4% too many clicks in June and 6.7%
  too many in October. The goal was 10%. With the level as it was learned, it would have been 2% too many and 32% too
  many.
- **The simple click model holds up.** Logistic regression saves 5.9% of the loss, the trees 5.9% and the neural network
  6.1%.
- **October is much harder than June.** With 1/8 of the usual cost, the paced bid bought 195% more clicks (+162% to
  +236%) than the fixed bid in June, and 18% more clicks (+5% to +33%) in October.
- **Correcting bids for the price brought nothing,** as on the days before: 1% fewer clicks (-3% to +1%).
- **The check of the replay did not reproduce the published clicks.** By the published rules, our fixed bid buys 15%,
  23% and 37% fewer.

## What stays open

- **Whether the pace always helps.** With 1/32 of the usual cost, the paced bid bought 4.0% more clicks (-0.5% to +8.8%)
  than the linear bid. In October it bought 10.1% more clicks (+4.4% to +15.9%) with 1/2 of the usual cost, 10.0% more
  clicks (0.0% to +20.8%) with 1/8, and 9.1% fewer clicks (-17.8% to 0.0%) with 1/32.
- **Whether the model alone earns its place in October.** Without the pace, the linear bid bought 7% more clicks (-6% to
  +24%) than the fixed bid with 1/8 of the usual cost, and 7.6% more clicks (-0.4% to +16.8%) with 1/2. The model had
  two or three days of each campaign to learn from. In campaign 2997, with 47% of October's clicks, the fixed bid bought
  125 clicks, the linear bid 97 and the paced bid 123.
- **Why money was left in October.** The paced bid spent 73% of its budget there and 98% in June. A campaign knew only
  the average number of ads per test day, which is a poor guide if the days differ. The report does not have the ads by
  day. The best factor of each day would have bought 309 clicks instead of 243.
- **Whether another model is really better.** The network saved a little more of the loss than logistic regression. The
  report has an interval for each model, but none for the difference between two of them.
- **What explains the gap to the published clicks.** The published numbers count every click in the log: 3,230. Here, an
  ad counts once, even if it was logged or clicked twice, which leaves 2,993. That accounts for 7%. The paper does not
  say how its fixed bids were chosen, and their clicks react strongly to small changes. All strategies here are replayed
  by the same rules, so the comparisons between them do not depend on it.
- **How the bids would do in a live auction.** The logs only have ads that were bought at the time, and other bidders do
  not react.

## What still goes wrong

- **Cheap ads.** For ads that cost up to 30, the model predicts 56% too many clicks, and for those over 150 21% too few.
- **The ads that a bidder picks.** With 1/8 of the usual cost, the paced bid expected 4% too many clicks in June and 44%
  too many in October on the ads that it bought.
- **Single groups.** The model predicts 12% too many clicks for campaign 2821 and 45% too many for exchange 4.

## Click models

**Both months:** 4,093,431 ads, 2,993 clicks

| Model | Loss saved compared with the campaign average | A click scores higher than another ad | Clicks found with 1/8 of the money |
|---|---|---|---|
| Campaign average | 0.0% (0.0% to 0.0%) | 48.4% (47.4% to 49.4%) | 18.4% (17.1% to 19.7%) |
| Logistic regression | 5.9% (5.4% to 6.4%) | 71.9% (70.9% to 72.8%) | 37.6% (35.9% to 39.3%) |
| Boosted trees | 5.9% (5.5% to 6.4%) | 72.0% (71.1% to 72.9%) | 37.6% (35.9% to 39.4%) |
| Neural network | 6.1% (5.6% to 6.6%) | 71.1% (70.2% to 72.1%) | 38.2% (36.5% to 40.0%) |

**June:** 2,516,352 ads, 1,863 clicks

| Model | Loss saved compared with the campaign average | A click scores higher than another ad | Clicks found with 1/8 of the money |
|---|---|---|---|
| Campaign average | 0.0% (0.0% to 0.0%) | 48.9% (47.7% to 50.1%) | 13.4% (11.8% to 14.9%) |
| Logistic regression | 8.5% (7.8% to 9.3%) | 77.2% (76.2% to 78.3%) | 42.9% (40.8% to 45.2%) |
| Boosted trees | 8.3% (7.5% to 9.0%) | 77.3% (76.2% to 78.4%) | 41.8% (39.7% to 44.1%) |
| Neural network | 8.6% (7.8% to 9.4%) | 77.4% (76.3% to 78.5%) | 42.5% (40.4% to 44.7%) |

**October:** 1,577,079 ads, 1,130 clicks

| Model | Loss saved compared with the campaign average | A click scores higher than another ad | Clicks found with 1/8 of the money |
|---|---|---|---|
| Campaign average | 0.0% (0.0% to 0.0%) | 47.5% (46.0% to 49.1%) | 26.6% (24.2% to 29.3%) |
| Logistic regression | 1.5% (1.0% to 2.0%) | 63.1% (61.5% to 64.6%) | 28.8% (26.3% to 31.4%) |
| Boosted trees | 1.9% (1.4% to 2.4%) | 63.3% (61.6% to 64.9%) | 30.7% (28.1% to 33.4%) |
| Neural network | 1.8% (1.4% to 2.3%) | 60.9% (59.4% to 62.4%) | 31.1% (28.4% to 33.8%) |

### Predicted against actual clicks

Predicted clicks for each actual one, of the logistic regression. 1.00 is right.

| Month | Clicks | Level as learned | Level that moves |
|---|---|---|---|
| June | 1,863 | 1.02 | 1.00 |
| October | 1,130 | 1.32 | 1.07 |

| Campaign | Clicks | Level as learned | Level that moves |
|---|---|---|---|
| 1458 | 515 | 0.98 | 1.02 |
| 2259 | 130 | 1.12 | 1.03 |
| 2261 | 97 | 1.13 | 1.04 |
| 2821 | 374 | 1.43 | 1.12 |
| 2997 | 529 | 1.32 | 1.04 |
| 3358 | 255 | 1.02 | 0.99 |
| 3386 | 443 | 0.96 | 0.97 |
| 3427 | 363 | 1.14 | 1.02 |
| 3476 | 287 | 1.05 | 1.02 |

| Day | Clicks | Level as learned | Level that moves |
|---|---|---|---|
| 2013-06-13 | 599 | 1.03 | 1.04 |
| 2013-06-14 | 622 | 1.03 | 0.99 |
| 2013-06-15 | 642 | 1.01 | 0.98 |
| 2013-10-22 | 9 | 1.12 | 1.15 |
| 2013-10-23 | 112 | 1.24 | 1.08 |
| 2013-10-24 | 199 | 1.31 | 1.08 |
| 2013-10-25 | 184 | 1.47 | 1.12 |
| 2013-10-26 | 118 | 1.60 | 1.23 |
| 2013-10-27 | 427 | 1.24 | 0.99 |
| 2013-10-28 | 81 | 1.12 | 1.03 |

| Exchange | Clicks | Level as learned | Level that moves |
|---|---|---|---|
| 1 | 831 | 1.04 | 1.00 |
| 2 | 614 | 1.03 | 0.97 |
| 3 | 906 | 1.08 | 1.03 |
| 4 | 113 | 1.89 | 1.45 |
| not named | 529 | 1.32 | 1.04 |

| Hours | Clicks | Level as learned | Level that moves |
|---|---|---|---|
| 0 to 5 | 452 | 1.15 | 1.07 |
| 6 to 11 | 549 | 1.17 | 1.05 |
| 12 to 17 | 974 | 1.10 | 0.99 |
| 18 to 23 | 1,018 | 1.14 | 1.03 |

| Price | Clicks | Level as learned | Level that moves |
|---|---|---|---|
| up to 30 | 328 | 1.83 | 1.56 |
| 31 to 80 | 1,046 | 1.18 | 1.10 |
| 81 to 150 | 680 | 1.09 | 0.99 |
| over 150 | 939 | 0.87 | 0.79 |

| Month | Slope | Loss per click, level as learned | Loss per click, level that moves |
|---|---|---|---|
| June | 1.00 ± 0.03 | 7.505 | 7.506 |
| October | 0.89 ± 0.05 | 7.693 | 7.657 |

## Bids

Costs are in hundredths of a yuan. The gap of the pace is the average distance between the share of the budget that was
spent and the share of the day's requests that had come.

### Budget: 1/2 of the usual cost

**Both months**

| Strategy | Clicks | Cost per click | Budget spent | Gap of the pace | Predicted per actual click |
|---|---|---|---|---|---|
| Fixed bid | 1,478 (1,403 to 1,555) | 101.4 (96.4 to 106.8) | 90% | 0.14 |  |
| Linear bid | 2,005 (1,917 to 2,089) | 72.1 (69.2 to 75.5) | 87% | 0.12 | 1.07 (1.03 to 1.12) |
| Paced bid | 2,077 (1,988 to 2,162) | 70.8 (68.0 to 73.9) | 88% | 0.12 | 1.05 (1.01 to 1.09) |
| Paced bid, corrected for the price | 2,074 (1,984 to 2,157) | 71.0 (68.3 to 74.2) | 88% | 0.12 | 1.03 (0.99 to 1.07) |
| Paced bid, level stands still | 2,076 (1,989 to 2,157) | 71.1 (68.4 to 74.2) | 88% | 0.12 | 1.21 (1.16 to 1.26) |
| Best factor in hindsight | 2,190 (2,098 to 2,279) | 70.6 (67.9 to 73.8) |  |  |  |

| More clicks | than the fixed bid | than the linear bid | than the paced bid |
|---|---|---|---|
| Linear bid | +36% (+30% to +41%) |  |  |
| Paced bid | +41% (+35% to +46%) | +4% (+2% to +5%) |  |
| Paced bid, corrected for the price | +40% (+35% to +46%) | +3% (+2% to +5%) | -0% (-1% to +1%) |

**June**

| Strategy | Clicks | Cost per click | Budget spent | Gap of the pace | Predicted per actual click |
|---|---|---|---|---|---|
| Fixed bid | 962 (902 to 1,021) | 101.2 (95.3 to 108.0) | 99% | 0.06 |  |
| Linear bid | 1,450 (1,374 to 1,523) | 67.1 (63.9 to 70.8) | 99% | 0.03 | 1.01 (0.97 to 1.07) |
| Paced bid | 1,466 (1,389 to 1,538) | 66.1 (63.0 to 69.7) | 98% | 0.02 | 1.02 (0.97 to 1.07) |
| Paced bid, corrected for the price | 1,471 (1,393 to 1,543) | 65.9 (62.8 to 69.5) | 98% | 0.02 | 1.01 (0.96 to 1.06) |
| Paced bid, level stands still | 1,467 (1,393 to 1,541) | 66.1 (62.9 to 69.7) | 98% | 0.02 | 1.07 (1.02 to 1.13) |
| Best factor in hindsight | 1,480 (1,405 to 1,551) | 66.5 (63.4 to 70.0) |  |  |  |

| More clicks | than the fixed bid | than the linear bid | than the paced bid |
|---|---|---|---|
| Linear bid | +51% (+44% to +57%) |  |  |
| Paced bid | +52% (+46% to +59%) | +1% (-0% to +2%) |  |
| Paced bid, corrected for the price | +53% (+46% to +60%) | +1% (+0% to +3%) | +0% (-1% to +1%) |

**October**

| Strategy | Clicks | Cost per click | Budget spent | Gap of the pace | Predicted per actual click |
|---|---|---|---|---|---|
| Fixed bid | 516 (472 to 560) | 101.6 (93.6 to 111.3) | 76% | 0.25 |  |
| Linear bid | 555 (507 to 604) | 85.4 (78.5 to 93.4) | 69% | 0.25 | 1.21 (1.11 to 1.33) |
| Paced bid | 611 (562 to 660) | 82.0 (75.9 to 89.2) | 73% | 0.25 | 1.11 (1.03 to 1.21) |
| Paced bid, corrected for the price | 603 (556 to 651) | 83.4 (77.4 to 90.5) | 73% | 0.25 | 1.07 (1.00 to 1.16) |
| Paced bid, level stands still | 609 (561 to 656) | 83.2 (77.3 to 90.4) | 74% | 0.25 | 1.54 (1.43 to 1.68) |
| Best factor in hindsight | 710 (657 to 763) | 79.3 (73.8 to 85.7) |  |  |  |

| More clicks | than the fixed bid | than the linear bid | than the paced bid |
|---|---|---|---|
| Linear bid | +8% (-0% to +17%) |  |  |
| Paced bid | +18% (+11% to +27%) | +10% (+4% to +16%) |  |
| Paced bid, corrected for the price | +17% (+9% to +25%) | +9% (+3% to +15%) | -1% (-4% to +1%) |

| Clicks by campaign | Fixed bid | Linear bid | Paced bid | Paced bid, corrected for the price | Paced bid, level stands still | Best factor in hindsight |
|---|---|---|---|---|---|---|
| 1458 | 289 | 375 | 373 | 377 | 375 | 381 |
| 2259 | 52 | 80 | 82 | 77 | 82 | 83 |
| 2261 | 42 | 56 | 56 | 53 | 56 | 58 |
| 2821 | 144 | 164 | 159 | 159 | 154 | 199 |
| 2997 | 278 | 255 | 314 | 314 | 317 | 370 |
| 3358 | 96 | 205 | 205 | 209 | 205 | 208 |
| 3386 | 218 | 358 | 365 | 364 | 365 | 364 |
| 3427 | 183 | 289 | 296 | 297 | 297 | 295 |
| 3476 | 176 | 223 | 227 | 224 | 225 | 232 |

### Budget: 1/8 of the usual cost

**Both months**

| Strategy | Clicks | Cost per click | Budget spent | Gap of the pace | Predicted per actual click |
|---|---|---|---|---|---|
| Fixed bid | 459 (416 to 502) | 77.7 (71.1 to 85.8) | 85% | 0.29 |  |
| Linear bid | 919 (863 to 977) | 37.1 (34.9 to 39.5) | 82% | 0.15 | 1.19 (1.12 to 1.27) |
| Paced bid | 990 (928 to 1,052) | 37.0 (34.8 to 39.5) | 88% | 0.12 | 1.14 (1.07 to 1.21) |
| Paced bid, corrected for the price | 978 (918 to 1,041) | 37.5 (35.3 to 40.0) | 88% | 0.12 | 1.09 (1.02 to 1.16) |
| Paced bid, level stands still | 997 (937 to 1,060) | 37.0 (34.8 to 39.3) | 88% | 0.12 | 1.35 (1.27 to 1.43) |
| Best factor in hindsight | 1,067 (1,006 to 1,130) | 37.4 (35.3 to 39.7) |  |  |  |

| More clicks | than the fixed bid | than the linear bid | than the paced bid |
|---|---|---|---|
| Linear bid | +100% (+83% to +120%) |  |  |
| Paced bid | +116% (+97% to +136%) | +8% (+4% to +11%) |  |
| Paced bid, corrected for the price | +113% (+95% to +135%) | +6% (+3% to +10%) | -1% (-3% to +1%) |

**June**

| Strategy | Clicks | Cost per click | Budget spent | Gap of the pace | Predicted per actual click |
|---|---|---|---|---|---|
| Fixed bid | 253 (222 to 285) | 95.6 (84.8 to 108.8) | 98% | 0.32 |  |
| Linear bid | 698 (650 to 750) | 33.0 (30.7 to 35.4) | 93% | 0.07 | 1.06 (0.99 to 1.14) |
| Paced bid | 747 (695 to 802) | 32.2 (30.1 to 34.6) | 98% | 0.02 | 1.04 (0.97 to 1.12) |
| Paced bid, corrected for the price | 741 (691 to 798) | 32.5 (30.2 to 34.9) | 98% | 0.02 | 1.03 (0.95 to 1.10) |
| Paced bid, level stands still | 743 (691 to 797) | 32.5 (30.2 to 34.9) | 98% | 0.02 | 1.10 (1.03 to 1.19) |
| Best factor in hindsight | 758 (707 to 813) | 32.4 (30.2 to 34.8) |  |  |  |

| More clicks | than the fixed bid | than the linear bid | than the paced bid |
|---|---|---|---|
| Linear bid | +176% (+145% to +214%) |  |  |
| Paced bid | +195% (+162% to +236%) | +7% (+4% to +10%) |  |
| Paced bid, corrected for the price | +193% (+160% to +235%) | +6% (+3% to +10%) | -1% (-3% to +1%) |

**October**

| Strategy | Clicks | Cost per click | Budget spent | Gap of the pace | Predicted per actual click |
|---|---|---|---|---|---|
| Fixed bid | 206 (177 to 235) | 55.7 (48.8 to 64.7) | 67% | 0.24 |  |
| Linear bid | 221 (192 to 250) | 50.1 (44.3 to 57.7) | 65% | 0.25 | 1.58 (1.40 to 1.82) |
| Paced bid | 243 (214 to 273) | 51.6 (45.9 to 58.6) | 73% | 0.24 | 1.44 (1.29 to 1.64) |
| Paced bid, corrected for the price | 237 (209 to 267) | 53.3 (47.3 to 60.5) | 74% | 0.24 | 1.28 (1.13 to 1.45) |
| Paced bid, level stands still | 254 (225 to 286) | 50.2 (44.6 to 56.6) | 74% | 0.25 | 2.07 (1.84 to 2.33) |
| Best factor in hindsight | 309 (274 to 345) | 49.6 (44.4 to 55.7) |  |  |  |

| More clicks | than the fixed bid | than the linear bid | than the paced bid |
|---|---|---|---|
| Linear bid | +7% (-6% to +24%) |  |  |
| Paced bid | +18% (+5% to +33%) | +10% (+0% to +21%) |  |
| Paced bid, corrected for the price | +15% (+1% to +31%) | +7% (-3% to +18%) | -2% (-7% to +2%) |

| Clicks by campaign | Fixed bid | Linear bid | Paced bid | Paced bid, corrected for the price | Paced bid, level stands still | Best factor in hindsight |
|---|---|---|---|---|---|---|
| 1458 | 77 | 152 | 163 | 162 | 164 | 164 |
| 2259 | 19 | 31 | 28 | 28 | 28 | 33 |
| 2261 | 18 | 25 | 24 | 26 | 24 | 33 |
| 2821 | 44 | 68 | 68 | 71 | 69 | 81 |
| 2997 | 125 | 97 | 123 | 112 | 133 | 162 |
| 3358 | 20 | 138 | 145 | 144 | 145 | 146 |
| 3386 | 65 | 183 | 207 | 207 | 207 | 210 |
| 3427 | 44 | 128 | 141 | 142 | 141 | 144 |
| 3476 | 47 | 97 | 91 | 86 | 86 | 94 |

### Budget: 1/32 of the usual cost

**Both months**

| Strategy | Clicks | Cost per click | Budget spent | Gap of the pace | Predicted per actual click |
|---|---|---|---|---|---|
| Fixed bid | 151 (128 to 175) | 62.0 (53.6 to 73.1) | 90% | 0.25 |  |
| Linear bid | 450 (411 to 492) | 18.4 (16.9 to 20.1) | 79% | 0.17 | 1.27 (1.17 to 1.39) |
| Paced bid | 468 (427 to 512) | 19.5 (17.9 to 21.4) | 88% | 0.13 | 1.26 (1.15 to 1.38) |
| Paced bid, corrected for the price | 468 (427 to 512) | 19.6 (17.9 to 21.4) | 88% | 0.13 | 1.16 (1.06 to 1.27) |
| Paced bid, level stands still | 470 (429 to 514) | 19.5 (17.9 to 21.4) | 88% | 0.13 | 1.47 (1.34 to 1.60) |
| Best factor in hindsight | 504 (462 to 550) | 19.8 (18.1 to 21.5) |  |  |  |

| More clicks | than the fixed bid | than the linear bid | than the paced bid |
|---|---|---|---|
| Linear bid | +198% (+158% to +248%) |  |  |
| Paced bid | +210% (+168% to +264%) | +4% (-0% to +9%) |  |
| Paced bid, corrected for the price | +210% (+167% to +264%) | +4% (-1% to +9%) | +0% (-3% to +3%) |

**June**

| Strategy | Clicks | Cost per click | Budget spent | Gap of the pace | Predicted per actual click |
|---|---|---|---|---|---|
| Fixed bid | 72 (55 to 89) | 82.3 (66.6 to 107.4) | 96% | 0.27 |  |
| Linear bid | 329 (296 to 365) | 16.3 (14.7 to 18.1) | 87% | 0.12 | 1.08 (0.97 to 1.20) |
| Paced bid | 358 (323 to 398) | 16.8 (15.1 to 18.7) | 98% | 0.03 | 1.08 (0.97 to 1.20) |
| Paced bid, corrected for the price | 357 (322 to 394) | 16.9 (15.3 to 18.7) | 98% | 0.03 | 1.07 (0.97 to 1.19) |
| Paced bid, level stands still | 360 (324 to 400) | 16.8 (15.1 to 18.6) | 98% | 0.03 | 1.13 (1.02 to 1.25) |
| Best factor in hindsight | 362 (327 to 402) | 16.9 (15.2 to 18.7) |  |  |  |

| More clicks | than the fixed bid | than the linear bid | than the paced bid |
|---|---|---|---|
| Linear bid | +357% (+267% to +491%) |  |  |
| Paced bid | +397% (+300% to +544%) | +9% (+4% to +14%) |  |
| Paced bid, corrected for the price | +396% (+297% to +548%) | +9% (+3% to +15%) | -0% (-4% to +3%) |

**October**

| Strategy | Clicks | Cost per click | Budget spent | Gap of the pace | Predicted per actual click |
|---|---|---|---|---|---|
| Fixed bid | 79 (61 to 97) | 43.5 (35.5 to 56.3) | 80% | 0.24 |  |
| Linear bid | 121 (100 to 143) | 24.2 (20.5 to 29.4) | 68% | 0.23 | 1.80 (1.53 to 2.19) |
| Paced bid | 110 (89 to 131) | 28.4 (23.8 to 35.0) | 73% | 0.24 | 1.86 (1.56 to 2.30) |
| Paced bid, corrected for the price | 111 (91 to 133) | 28.3 (23.6 to 34.6) | 73% | 0.24 | 1.45 (1.21 to 1.77) |
| Paced bid, level stands still | 110 (90 to 130) | 28.7 (24.2 to 35.2) | 74% | 0.25 | 2.58 (2.17 to 3.16) |
| Best factor in hindsight | 142 (119 to 166) | 27.0 (23.0 to 32.2) |  |  |  |

| More clicks | than the fixed bid | than the linear bid | than the paced bid |
|---|---|---|---|
| Linear bid | +53% (+29% to +87%) |  |  |
| Paced bid | +39% (+17% to +69%) | -9% (-18% to +0%) |  |
| Paced bid, corrected for the price | +41% (+18% to +72%) | -8% (-17% to +1%) | +1% (-5% to +8%) |

| Clicks by campaign | Fixed bid | Linear bid | Paced bid | Paced bid, corrected for the price | Paced bid, level stands still | Best factor in hindsight |
|---|---|---|---|---|---|---|
| 1458 | 27 | 65 | 66 | 69 | 66 | 71 |
| 2259 | 8 | 14 | 11 | 13 | 11 | 18 |
| 2261 | 7 | 10 | 10 | 9 | 10 | 15 |
| 2821 | 20 | 35 | 34 | 34 | 36 | 38 |
| 2997 | 44 | 62 | 55 | 55 | 53 | 71 |
| 3358 | 7 | 75 | 84 | 81 | 85 | 87 |
| 3386 | 19 | 109 | 112 | 113 | 111 | 109 |
| 3427 | 7 | 55 | 65 | 64 | 67 | 63 |
| 3476 | 12 | 25 | 31 | 30 | 31 | 32 |

## Check of the replay

| Budget | Both months: ours | published | June: ours | published | October: ours | published |
|---|---|---|---|---|---|---|
| 1/2 | 1,620 | 1,909 | 1,024 | 1,164 | 596 | 745 |
| 1/8 | 486 | 628 | 252 | 328 | 234 | 300 |
| 1/32 | 152 | 242 | 77 | 110 | 75 | 132 |
