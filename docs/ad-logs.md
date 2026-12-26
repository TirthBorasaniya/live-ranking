# The ad logs

The ads module learns from real auctions of 2013. The ad buyer iPinYou published its logs for a
[contest](http://contest.ipinyou.com): what it knew about each ad request, what it bid, what the ad cost, and whether
someone clicked.

**Terms.** "The data is made available for non-commercial use." This repository holds no rows of it and no models that
were trained on it.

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
| `ads/test` | ad of the test files | The final comparison |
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
files, so later training days are not used. `campaigns.json` lists the days. `open_training` is the only way to the
data in the code, and it returns training days only.

## User tags are not used

The logs also describe each viewer with tags. In season 2, some tags mark a few viewers who click far more often than
all others. A viewer has the same tags on every day of the week, also on the days before the first click. So the
profiles must have been written once, after the clicks. A model that learns from them looks far better than it could be
in a live auction.

`load` keeps the tags in a folder of their own. `ad-bidding leak` measures the problem on the training days, and a test
makes sure that it is found.
