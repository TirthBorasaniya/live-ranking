# Data terms

The [license](LICENSE) covers the code and the documents in this repository. It does not cover the data that the code
downloads. This repository contains no such data: no ads from the logs, no posts, no accounts, and no model that learned
from them. Files in `results` hold totals only.

This page says what the sources state. It is not legal advice.

## iPinYou ad logs

- **Terms.** "The data is made available for non-commercial use." The
  [contest page](http://contest.ipinyou.com) says nothing else about the use of the data.
- **What this means here.** The logs are used for research only. Whoever runs the ads module downloads them and is
  bound by the same terms. The license of the code does not change that. Models that learned from the logs are treated
  like the logs themselves and are not published.
- **Source.** The original server is gone. `ad-bidding load` gets a
  [copy on Kaggle](https://www.kaggle.com/datasets/lastsummer/ipinyou) and compares each file with the checksums in the
  dataset's own list.
- **Papers** that describe the data:
  - H. Liao, L. Peng, Z. Liu, X. Shen: *iPinYou Global RTB Bidding Algorithm Competition Dataset.* ADKDD 2014.
  - W. Zhang, S. Yuan, J. Wang, X. Shen: *Real-Time Bidding Benchmarking with iPinYou Dataset.*
    [arXiv:1407.7073](https://arxiv.org/abs/1407.7073), 2014.

## Bluesky

- **Posts belong to their authors.** The [terms of service](https://bsky.social/about/support/tos) leave the ownership
  with them and give a license to Bluesky. They name none for others, so do not publish what the collector stores.
- **A stored copy is personal data,** although the stream is public. Whoever runs the collector is responsible for it,
  also under local law such as the GDPR.
- **Bluesky's [developer guidelines](https://bsky.network/docs/developer-guidelines)** ask every service for a way to
  delete what users want deleted, for reasonable security, and for public contact details with an email address that
  someone reads.

What the code does about it:

| Duty | In the code |
|---|---|
| Delete what users delete | `purge` removes deleted posts, undone likes, and all records of deleted or taken-down accounts from the stored files |
| Keep the data private | A local directory that only its owner can read, or an S3 bucket without public access |
| Limit the time | Everything is dropped after 90 days. The live ranking forgets after 25 hours. |
| Protect readers | The reading history has codes instead of account ids. Only the holder of a key can link them. `forget` removes one reader. |
| Inform | The feed links to a privacy notice with a contact |

Vectors of posts, models that learned from likes, and the copy of what the live ranking has in memory come from the same
data. `bluesky-ranker` keeps them in the same private folder, and they are deleted with it.

What it leaves to the operator: a contact address by email, because the notice names a Bluesky account only, answers to
people who ask about their data, and a legal basis for storing it.

## Text model

`bluesky-ranker describe` downloads
[potion-multilingual-128M](https://huggingface.co/minishlab/potion-multilingual-128M), which is under the MIT license, in
a fixed version, and checks its checksum. The repository does not contain it.

## Test data

All ads, posts and accounts in the tests are made up. Two folders come from Bluesky's own repositories, under the MIT
license that lies next to them: [archive files](tests/fixtures/jetstream/README.md) with synthetic events, and
[definitions of the feed requests](tests/fixtures/lexicons/README.md).
