# Runbook

Every alarm sends an e-mail. All jobs repeat by themselves and do whatever is missing, so an outage that ends needs no
repair.

The log of a job, with one JSON object per line and no account ids:

```bash
aws logs tail /aws/lambda/live-ranking-collect --since 3h
```

## Alarms

**`collect-stopped`** means that no run succeeded for 4 hours. The live stream looks back 36 hours, which leaves 32 to
fix it. After that, the hours come from the archive.

- `hour failed` or `hour unavailable` in the log: Bluesky's host has a problem. Check the [status
  page](https://jetstream.us-west.bsky.network/status).
- `Task timed out` or `Runtime exited` with `signal: killed`: an hour was too big. Raise `memory` or `timeout` of the
  job in `infra/functions.tf`, or store that hour from a computer: `live-ranking collect --hour ...` with
  `LIVE_RANKING_BUCKET` set.
- `StorageFull`: the tables reached `max_gb`. Look at `live-ranking status` before raising it.

**`rank-stopped`** means that readers still get the last good list, which is more than 4 hours old.

- `CheckFailed`: Bluesky's API does not answer or does not send its moderation labels. An unchecked list is never
  published.
- `NothingToShow`: no new hours are stored. The cause is in `collect`.

**`backfill-stopped`** means that hours older than 35 hours are missing and could not be read for a day. An `HTTP 401`
in the log means that the archive key has expired. [Deployment](deploy.md) says how to replace it.

**`purge-stopped`** means that deleted posts stay longer than promised. Treat it as urgent if it lasts for three days.

- `StorageDamaged`: a file that a table refers to is missing, so nothing is removed. S3 keeps deleted files for one
  day: restore the file by removing its delete marker, then find out what deleted it.
- `hours_left` in the reports of all runs of a night: there is more work than time. Add hours to the schedule.

**`hosts-differ`** means that ten minutes of a stored hour do not match Bluesky's other host. One of them lost data or
lags behind. Run `live-ranking verify --hour ...` for more hours, with `--against archive` as a third opinion. To read
an hour again, run `live-ranking collect --hour ...`.

**`feed-failing`** means that readers get errors. Read the log of `live-ranking-feed`. If the last deployment caused
it, go back to the commit before and deploy that.

**`history-failing`** means that the feed works, but what it shows is not recorded. Results of experiments from this
time are not valid.

**The budget e-mail** means that this month's use passed 80% of the limit. If the feed gets a flood of requests, lower
`requests_per_second`. To stop all cost at once, run the teardown.

## A reader asks for deletion

Reading history carries codes instead of account ids. The key turns one into the other:

```bash
export LIVE_RANKING_READER_KEY=$(aws ssm get-parameter --name /live-ranking/reader-key --with-decryption \
  --query Parameter.Value --output text)
uv run live-ranking forget did:plc:...
```

S3 keeps the old versions for one more day.
