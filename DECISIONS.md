# Decisions

## 1. Collect whole hours in a scheduled job, not in an always-on consumer

- **Context.** Training needs an unbroken history. The live stream can start up to 36 hours back, and the archive goes
  back further. An always-on consumer needs a server, a saved position, and care on every restart.
- **Decision.** A job reads one finished hour at a time and replaces that hour's partition. A ledger lists complete
  hours.
- **Alternatives.** A consumer that appends micro-batches gives fresher data, but creates many small files and needs
  deduplication after each restart.
- **Consequences.** Any run can be repeated. Data is up to about an hour old, which is enough for training.

## 2. Remove files ourselves after Iceberg expires snapshots

- **Context.** Deleted posts and likes must leave storage. PyIceberg's snapshot expiry only edits metadata, and the
  old files stay readable.
- **Decision.** After rewriting partitions, the purge lists each table's files and deletes those that no snapshot
  refers to. It leaves recent files alone and stops if a referenced file is missing.
- **Alternatives.** Amazon S3 Tables does this as a service, but only in that service, and its files cannot be listed
  to check the result. Merge-on-read deletes keep the old rows by design.
- **Consequences.** The same code runs locally and on S3, and tests can prove that a deleted record is gone from every
  file. A mistake in this code could remove live data, so it has the strictest tests.

## 3. Keep the evidence of a resync on the first row

- **Context.** When an account's repo is resynced, all of its records are sent again, and one that is missing was
  deleted unseen. Dropping the repeated row also dropped the proof that the first one survived, and a later purge then
  removed a live record. A test on random histories found this.
- **Decision.** Each record has a `sent_again_at` column. The purge sets it before it drops a repeat, and keeps the
  repeat if the first row is not being rewritten in the same run.
- **Alternatives.** Ignoring resyncs is simpler, but posts whose deletion was missed would stay for 90 days.
- **Consequences.** Applying the same resync twice is safe. Some partitions are rewritten only to store this time.

## 4. Decide with keys, then load content

- **Context.** Applying the rules to full rows needed several times the memory of the rows themselves, too much for a
  small job on a busy hour.
- **Decision.** The query works on keys and times. The content of one hour is then loaded and filtered.
- **Alternatives.** Splitting an hour by account would lower memory further, at the cost of more files.
- **Consequences.** Hours without changes never load content.

## 5. Write a reader for the archive format

- **Context.** The archive uses its own file format. Client libraries exist for Go and TypeScript, not for Python.
- **Decision.** A small reader for the header, the block index and the block body, tested on files written by the
  reference implementation.
- **Alternatives.** A Go helper process would reuse the official client, but add a second language and a build step.
  That client also skips a file after failed downloads, which would leave a gap.
- **Consequences.** A new format version needs a change here. The reader refuses versions it does not know.

## 6. Treat an edit long after posting as a delete

- **Context.** Bluesky accepts edits in the first five minutes. Other clients can replace a post at any time.
- **Decision.** An edit within a day is applied to the post. A later one removes the stored version.
- **Alternatives.** Applying every edit would mean searching all stored hours for the original.
- **Consequences.** Text that its author replaced never stays. A few old posts are lost, which no longer matter for a
  feed of recent posts.
