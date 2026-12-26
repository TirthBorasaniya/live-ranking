# The ad logs

The ads module learns from real auctions of 2013. The ad buyer iPinYou published its logs for a
[contest](http://contest.ipinyou.com): what it knew about each ad request, what it bid, what the ad cost, and whether
someone clicked.

**Terms.** "The data is made available for non-commercial use." This repository holds no rows of it and no models that
were trained on it. [DATA.md](../DATA.md) has the details.

**Source.** The original download server is gone. `ad-bidding load` gets the 34 files it needs, 1.3 GB, from a
[copy on Kaggle](https://www.kaggle.com/datasets/lastsummer/ipinyou), and compares each with the checksum in the
dataset's own list.

```bash
export AD_BIDDING_DATA=~/ipinyou
uv run ad-bidding load
```

The logs are read without unpacking them on disk, and become 1.2 GB of Parquet files. `load` fails if the ads or clicks
of a campaign differ from the [published counts](https://arxiv.org/abs/1407.7073).

## What is stored

| Folder | One row per | Used for |
|---|---|---|
| `ads/training` | ad of the training files | Features and models |
| `ads/test` | ad of the test files | The final test |
| `ads/tags` | ad, with the tags of its viewer | Showing why no model may use them |

- **Seasons 2 and 3,** of June and October 2013. Season 1 does not name the campaigns.
- **Only ads that were shown.** iPinYou also logged the auctions that it lost, but their prices are unknown.
- **Each ad once.** Some were logged twice within seconds, with a new viewer id. The first entry counts. The published
  counts include both.
- **Chinese days and hours.** The logs use local time. Stored times are in UTC.
- **Click times** are missing in season 3, where a click has the time of its ad. Features treat such a click as known
  two hours later. Season 2 shows that by then, nearly all clicks have come.

## Which days are used for what

A campaign is trained only on days before its first test day. The official test of season 3 overlaps with the training
files, so later training days are not used. `campaigns.json` lists the days. `open_training` returns training days only.
`open_test` adds the test days, and only the [final test](ads-test.md) calls it. It ran once.

## User tags are not used

The logs also describe each viewer with tags. In four of the five campaigns of season 2, the tags give the clicks away.
A model that learns from them looks far better than it could be in a live auction.

- **A few viewers make most of the clicks.** Viewers with the tag 11278 clicked 34% of the ads of campaign 1458, all
  others 0.02%. They saw 0.2% of its ads and made 70% of its clicks.
- **The tags were written after the clicks.** In season 2, viewers have the same tags on every day, also before their
  first click. That holds for all but one of the 572,932 viewers who saw ads on several days. Yet the tag depends on
  the day of the click: 93% of those who first clicked an ad of campaign 1458 on 12 June have it, and 9% of those who
  clicked on 6 June. A profile from before that week could not know who would click on which day.
- **They beat everything known before the ad.** For each campaign, a simple score was learned on all training days but
  the last, and tried on the last one. The table shows how often a clicked ad scores higher than one that was not
  clicked. 0.50 is a coin toss.

| Campaign | Season | Clicks on the last day | Score without tags | Score from tags only |
|---|---|---|---|---|
| 1458 | 2 | 355 | 0.68 | 0.97 |
| 3358 | 2 | 303 | 0.74 | 0.93 |
| 3386 | 2 | 355 | 0.73 | 0.61 |
| 3427 | 2 | 310 | 0.74 | 0.94 |
| 3476 | 2 | 37 | 0.62 | 0.90 |
| 2259 | 3 | 67 | 0.69 | 0.50 |
| 2261 | 3 | 83 | 0.64 | 0.45 |
| 2821 | 3 | 323 | 0.60 | 0.53 |
| 2997 | 3 | 360 | 0.54 | 0.51 |

Campaign 3386 and season 3 do not have the problem. The tags are left out there as well, so that all campaigns are
treated alike.

`load` keeps the tags in a folder of their own, and a test makes sure that no feature uses them. The numbers are in
[results/ad-tags.json](../results/ad-tags.json) and come from `ad-bidding leak`, which reads training days only.
