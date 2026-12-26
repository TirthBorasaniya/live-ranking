# Deployment

Terraform creates everything on AWS: storage, scheduled jobs, the feed service, alarms and a budget. It is made for
one operator and one account, and it works on a Free plan account.

## Before the first deployment

You need Docker, [Terraform](https://developer.hashicorp.com/terraform/install) 1.11 or later, the [AWS
CLI](https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html), a key for the [Jetstream
archive](https://bsky.network/account), and the Bluesky account that will own the feed.

**1. Connect the AWS CLI.** `aws login` creates short-lived credentials, so no access key is stored. The second
profile hands them to Terraform and Docker.

```bash
aws login --profile live-ranking-login
aws configure set region us-east-2 --profile live-ranking
aws configure set credential_process "aws configure export-credentials --profile live-ranking-login --format process" --profile live-ranking
```

**2. Write the settings** into a private folder outside of the repository. Terraform keeps its state file there, too.
The file `settings.tfvars` needs three lines:

```hcl
publisher_did = "did:plc:..."          # account that owns the feed
contact       = "you.bsky.social"      # named in the privacy notice
alarm_email   = "you@example.com"
```

The account id belongs to the handle: `https://public.api.bsky.app/xrpc/com.atproto.identity.resolveHandle?handle=...`

**3. Set three variables** in the terminal that you deploy from:

```bash
export AWS_PROFILE=live-ranking
export LIVE_RANKING_DEPLOY=/path/to/the/private/folder
export TF_VAR_jetstream_api_key=...
```

## Deploy

```bash
infra/deploy.sh
```

The script builds the image of the current commit, uploads it, shows what will change on AWS, and waits for `yes`. The
first run takes about ten minutes. Then:

1. Confirm the e-mail that AWS sends for the alarms. Until each job has run once, alarms report it as stopped.
2. Wait until the jobs have caught up with the present, about two hours. `last_hour` then names the last full hour, in
   UTC:

   ```bash
   export LIVE_RANKING_BUCKET=$(terraform -chdir=infra output -raw bucket)
   uv run live-ranking status
   ```

3. Create an [app password](https://bsky.app/settings/app-passwords) for the account and announce the feed. The
   command first checks that the service answers with posts.

   ```bash
   BLUESKY_APP_PASSWORD=... uv run live-ranking publish --handle you.bsky.social \
     --service "$(terraform -chdir=infra output -raw feed_hostname)"
   ```

The archive fills the last 90 days within two to four days. Afterwards, set `backfill_schedule = "rate(6 hours)"` in
the settings and deploy again. The job then only looks for gaps.

## Later changes

Run `infra/deploy.sh` again after each commit. To go back, check out the older commit and run it: the last five images
are kept.

| Change | How |
|---|---|
| New key for the archive | Export it, set `jetstream_api_key_version = 2` in the settings, deploy |
| Move the feed to another host | Run the service there, then `live-ranking publish` with the new host name. Readers keep the feed. |

## Take everything down

```bash
uv run live-ranking withdraw --handle you.bsky.social   # or move the feed first
infra/teardown.sh
```

The script asks for confirmation, deletes all stored data and every resource, and lists what AWS still shows with the
project's tag. Without this script, `terraform destroy` stops at the bucket for as long as it holds data.
