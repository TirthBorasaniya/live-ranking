# Design: collector and storage

## Purpose

Ranking models need two things from the past: who liked what, and how popular each post was at a given moment. The
collector stores the public Bluesky event stream so that both can be computed for any point in time, and so that
nothing a user deleted stays behind.

```
Jetstream archive (older hours) --+
                                  +-> one hour of events -> rows -> Iceberg tables, one partition per hour
Jetstream live stream (36 hours) -+                                    |            |
                                                                       v            v
                                                                 hour ledger     purge -> files removed
```

## One hour is the unit of work

Jetstream stamps each event with the time it first saw it, and that time never decreases. An hour is therefore
complete as soon as the stream has passed its end, and reading it again gives the same events. The collector replaces
the hour's partition in each table and writes a ledger entry last.

- **Crash:** without a ledger entry the hour is missing, and the next run redoes it.
- **Outage:** the live stream looks back 36 hours, so a run after an outage fills the gap. Beyond that the archive
  does.
- **Retries:** connections resume after the last event. Attempts are bounded and back off.
- **Unreadable hour:** it is reported and skipped, so it does not hold up the others. Two in a row end the run.
- **Format change:** an hour with more than 0.5% unreadable events counts as unreadable and is not stored.

Event time is always the time Jetstream saw the event. The time in the record comes from the client and can be wrong.

## Tables

| Table | One row per | Notes |
|---|---|---|
| `posts` | post | Text, reply and quote links, link card, image descriptions, tags, self-applied labels |
| `post_edits` | newest version of an edited post | Merged into `posts` by the purge |
| `likes`, `reposts` | reaction to a post | Includes who reposted the post that was liked, when known |
| `deletes` | deleted record | |
| `account_events` | account status change or repo resync | |
| `resent` | old record that was sent again | Keys only, kept 14 days |
| `rejects` | unreadable event | Reason only, kept 14 days |
| `hours` | complete hour | Source, counts, and how far deletes have been applied |

Column statistics are turned off except for times. Iceberg would otherwise copy the start of each text and account id
into its metadata files.

## What still counts

Reads and the purge use the same rules, in `storage/current.py`:

1. A record is gone once it is deleted, or its account is deleted or taken down.
2. The first sighting of a record wins. A repo resync sends all of an account's records again.
3. After a resync, a record that was not sent again was deleted without the network seeing it.
4. An edited post keeps the time it was first seen and shows its newest version. An edit more than a day after posting
   removes the stored version.
5. Records of deactivated or suspended accounts are hidden but kept, because the accounts may return.

Rule 3 needs evidence. The repeated row is what proves that a record survived the resync, so the purge copies that
fact onto the first row before it drops the repeat.

## Purge

Hours from the last 7 days are purged daily and older ones weekly. For each due hour, the purge decides from keys
alone which rows count, rewrites the partition if anything changed, and records how far deletes have been applied. It
never applies deletes past a missing hour.

Iceberg's snapshot expiry only edits metadata. The purge therefore lists each table's files and removes those that
nothing refers to. Files changed in the last two hours are left for the next run, in case a job is still using them.
If a file that a table refers to is missing, nothing is removed.

The purge holds one hour in memory and works within a time budget, so it fits a short-lived job. It can run while the
collector stores new hours. If two jobs change the same hour, the second commit is refused and the next run repeats
its work.

## Archive

The archive is a list of files. Each has an index of its blocks with their time ranges, so the client downloads only
the blocks of the hour it needs.

The host rewrites files to remove deleted records. After the first answer for a file, each request names the version
it continues. When a file has changed, the client reads its index again and continues after the last event it stored.
A host that sends no version tags is handled too, because blocks from another version do not decode.

The host may redirect downloads to a delivery network, which never receives the API key. The archive also has a byte
quota. When it is used up, the host says how long to wait, and the client waits and reports how often and for how
long.

## Not included

- Follows, blocks, profiles and images.
- Exactly-once delivery from the network. Rows are identified by record key instead.
- Records that were deleted before their hour was collected.
