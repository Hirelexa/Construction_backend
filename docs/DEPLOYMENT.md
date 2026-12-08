# Deployment: one EC2 server, Docker, CI/CD from `main`

The backend and its database run on one EC2 host with Docker Compose: **Caddy** (automatic HTTPS), the
**API** and **Postgres**. The frontend stays on Vercel. Pull requests run CI (lint, types and tests);
each push to `main` builds an image, pushes it to GitHub's container registry (GHCR) and deploys it to
the server by GitHub Actions.

```
Vercel (frontend)  --HTTPS-->  api.yourdomain.com  -->  Caddy :443  -->  API :8000  -->  Postgres (private)
```

Files: `deploy/docker-compose.prod.yml`, `deploy/Caddyfile`, `deploy/postgres-init/`, `deploy/deploy.sh`,
`deploy/backup.sh`, `deploy/.env.prod.example`, `.github/workflows/deploy.yml`.

## Cost (approximate, on-demand, one region)

| Item | Per month |
|---|---|
| EC2 `t3.small` (2 vCPU, 2 GB) | $15 to 17 |
| EBS gp3 30 GB | $2.5 to 3 |
| Elastic IP | $3.65 |
| S3 backups | under $1 |
| Data out (first 100 GB free) | $0 at low traffic |
| **Total** | **about $22 to 25** |

A 1 year commitment lowers the EC2 part by about a third. If it gets slow, resize to `t3.medium` (about
$30). For real customer data prefer RDS (about $15 to 20 more) over Postgres on the same host.

## One-time setup

1. **Server.** Launch Ubuntu 24.04 on a `t3.small` with a 30 GB gp3 disk. Allocate an **Elastic IP** and
   attach it. Security group: inbound 80 and 443 from anywhere; 22 only from your IP (or use SSM instead of
   SSH). Never open 5432.
2. **DNS.** Create an `A` record `api.yourdomain.com` -> the Elastic IP.
3. **Install Docker and a swap file** (2 GB of RAM is tight without it):
   ```bash
   sudo apt-get update && sudo apt-get install -y docker.io docker-compose-v2 awscli
   sudo usermod -aG docker ubuntu
   sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile
   echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
   sudo mkdir -p /opt/construction/deploy && sudo chown -R ubuntu /opt/construction
   ```
4. **Secrets on the server.** Copy `deploy/.env.prod.example` to `/opt/construction/deploy/.env.prod` and fill
   every value (the file explains how to generate each). `chmod 600` it. It is never in git.
   Production refuses to start with weak or missing security settings.
5. **GitHub.** In the repository settings add these secrets (environment `production`; add required
   reviewers there if you want a manual approval before each deploy):
   - `EC2_HOST` (the Elastic IP or domain), `EC2_USER` (`ubuntu`)
   - `EC2_SSH_KEY`: a private key made only for deploying (`ssh-keygen -t ed25519`; put the public key in the
     server's `~/.ssh/authorized_keys`)
   - `EC2_KNOWN_HOSTS`: the output of `ssh-keyscan -t ed25519 <EC2_HOST>` (so the runner checks the server)

   `GITHUB_TOKEN` is automatic. The package is pushed to `ghcr.io/<owner>/<repo>` (lowercase).
6. **Backups.** Create an S3 bucket with a lifecycle rule that deletes objects after 14 days, attach an IAM
   role with `s3:PutObject` on it to the instance, set `BACKUP_BUCKET` in `.env.prod`, then:
   ```bash
   (crontab -l 2>/dev/null; echo '15 2 * * * bash /opt/construction/deploy/backup.sh >> /var/log/construction-backup.log 2>&1') | crontab -
   ```
7. **Scheduled jobs.** These commands work across every organization, so `deploy/run-job.sh` runs them as
   the database superuser, and never lets one overlap itself (a minute job still busy skips the next minute).
   Add them all at once with `crontab -e`:
   ```cron
   # Messages and calls queued by campaigns and automations (docs/OUTREACH.md)
   * * * * *   /opt/construction/deploy/run-job.sh send-messages   >> /var/log/construction-jobs.log 2>&1
   # Automations: "when this happens to a lead, do that" (docs/AUTOMATIONS.md)
   * * * * *   /opt/construction/deploy/run-job.sh run-automations >> /var/log/construction-jobs.log 2>&1
   # Campaign calendar: start/complete/repeat campaigns, planned sends, content file scan (CAMPAIGNS.md)
   * * * * *   /opt/construction/deploy/run-job.sh run-campaigns   >> /var/log/construction-jobs.log 2>&1
   # Virus scan of uploaded owner documents (a file cannot be downloaded until it is clean)
   * * * * *   /opt/construction/deploy/run-job.sh scan-documents  >> /var/log/construction-jobs.log 2>&1
   # In-app reminders that have come due (docs/NOTIFICATIONS.md)
   */5 * * * * /opt/construction/deploy/run-job.sh notify-due      >> /var/log/construction-jobs.log 2>&1
   # Release unit holds that have expired
   */5 * * * * /opt/construction/deploy/run-job.sh sweep-holds     >> /var/log/construction-jobs.log 2>&1
   # Daily cleanup: spent tokens, old rate limit counters, old notifications, intake payloads
   30 3 * * *  /opt/construction/deploy/run-job.sh purge-expired   >> /var/log/construction-jobs.log 2>&1
   # Daily: files of owner documents deleted more than 30 days ago
   45 3 * * *  /opt/construction/deploy/run-job.sh purge-documents >> /var/log/construction-jobs.log 2>&1
   ```
   Without the first two, messages sent from a campaign page still go out (the first 50 are sent at once),
   but larger sends, paced AI calls, retries and every automation wait until the jobs run.
8. **First deploy.** Merge to `main` (or re-run the workflow). When it is green, check
   `https://api.yourdomain.com/health/ready`.
9. **First organization.** Support creates it from the server (replaces the local seed commands, which refuse
   to run in production):
   ```bash
   cd /opt/construction/deploy && set -a && . ./.env.prod && set +a
   docker compose run --rm -e DATABASE_URL="postgresql+asyncpg://postgres:${POSTGRES_PASSWORD}@db:5432/construction" \
     api python -m app.cli register-organization --name "Acme Builders" --admin-name "Asha Rao" --admin-email asha@acme.example
   ```
10. **Frontend (Vercel).** Set `VITE_API_URL=https://api.yourdomain.com` and redeploy. `CORS_ORIGINS` and
    `APP_BASE_URL` in `.env.prod` must be exactly the Vercel URL (see the cookie note in the env file).

## Uploaded files in S3

By default uploaded files (owner documents, Inventory media, logos, outreach assets, marketing invoices)
live on the server's disk in the `appdata` volume. With `STORAGE_BACKEND=s3` they live in a bucket
instead: nothing is lost if the server is replaced, a second API server sees the same files, and the
bucket keeps old versions. The API still serves every file itself (permission check, then virus scan
status, then the bytes), so the bucket is never public.

Files go under `<S3_PREFIX>/documents/<organization>/<random>` and `<S3_PREFIX>/marketing/...`. The key is
generated by the server; a file name is never part of it. Every object is encrypted at rest (SSE-S3).

### 1. The bucket

- **Region:** the same as the server (ap-south-1), so there is no transfer charge and it is fast.
- **Block all public access:** on (all four settings).
- **Default encryption:** SSE-S3. **Versioning:** on, so a wrong delete or overwrite can be undone.
- **Lifecycle rules:** delete non-current versions after 30 days, and abort incomplete multipart
  uploads after 7 days.
- **Bucket policy:** refuse plain HTTP (`"Condition": {"Bool": {"aws:SecureTransport": "false"}}` with
  `Effect: Deny`).

### 2. Permissions

Use **an IAM role on the EC2 instance** (the same role that already writes the backups) and leave
`S3_ACCESS_KEY_ID` and `S3_SECRET_ACCESS_KEY` empty: there is then no secret to leak or rotate. Add this
policy to the role, replacing `BUCKET` and `prod`:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
      "Resource": "arn:aws:s3:::BUCKET/prod/*"
    },
    {
      "Effect": "Allow",
      "Action": "s3:ListBucket",
      "Resource": "arn:aws:s3:::BUCKET",
      "Condition": {"StringLike": {"s3:prefix": ["prod/*"]}}
    }
  ]
}
```

`s3:ListBucket` is needed on purpose: without it S3 answers "forbidden" instead of "not found" for a
missing file, and the API could not tell the two apart.

If you must use access keys instead, make **a new IAM user used only by this application** with exactly
this policy, put the two keys in `.env.prod` (`chmod 600`), never in git, chat or a ticket, and rotate
them every few months. Do not reuse an administrator's keys. Any key that has been pasted somewhere
outside `.env.prod` should be deleted in IAM and replaced.

### 3. Switch over (once)

On the server, in `/opt/construction/deploy`, with the new settings added to `.env.prod`
(`STORAGE_BACKEND` still `local`, `S3_BUCKET`, `S3_REGION`, `S3_PREFIX` set):

```bash
export COMPOSE_FILE=docker-compose.prod.yml && set -a && . ./.env.prod && set +a
# 1. Prove the bucket and the permissions work (writes, reads and deletes one small test object):
docker compose run --rm api python -m app.cli check-storage
# 2. See what would be copied, then copy the files already on the disk (safe to run again):
docker compose run --rm api python -m app.cli copy-files-to-s3 --dry-run
docker compose run --rm api python -m app.cli copy-files-to-s3
# 3. Switch: set STORAGE_BACKEND=s3 in .env.prod, then recreate the containers
docker compose up -d --force-recreate api
```

Run `copy-files-to-s3` once more right after the switch to catch any file uploaded in the minutes
between step 2 and step 3. Nothing is deleted from the disk; leave the `appdata` files in place for a few
weeks, then remove them when everything is confirmed. The cron jobs (`scan-documents`,
`purge-documents`, `purge-attachments`) use the bucket automatically.

### Backups

The bucket's versioning protects the files, so the nightly job no longer needs to archive the `appdata`
volume once everything is in S3: keep the database dump, and drop the `files/` archive step of
`backup.sh` after the switch is confirmed. Back up the bucket itself (cross-region replication or AWS
Backup) if the company's retention rules ask for a copy in a second place.

## Every deploy (automatic)

1. CI runs on pull requests (lint, types, tests with 90% coverage). Configure `main` branch protection
   to require the CI check before merging, so tests remain a merge gate without running on pushes.
2. A push to `main` starts the deploy workflow directly; it does not wait for or run tests.
3. The workflow builds the image tagged with the commit and `latest`, and pushes it to GHCR.
4. It copies `deploy/` to the server and runs `deploy.sh <commit>`: pull, start the database, run
   `alembic upgrade head`, restart the API, wait for `/health/ready`.
5. If the API is not healthy within 90 seconds, the previous image is started again.

Migrations only move forward. A rollback restores the code, not the schema, so keep a migration compatible
with the previous release for one deploy, and use a backup restore for anything worse.

## Notes from the first deployment

- Until a real domain exists, `API_DOMAIN` can be `<elastic-ip>.sslip.io` (for example
  `43.204.253.232.sslip.io`): it resolves to that IP and Caddy gets a real certificate for it. Change
  `API_DOMAIN` in `.env.prod` and restart Caddy when the real domain is ready.
- Changing `.env.prod` needs the containers recreated:
  `cd /opt/construction/deploy && export COMPOSE_FILE=docker-compose.prod.yml && set -a && . ./.env.prod && set +a && docker compose up -d --force-recreate api caddy`.
- A manual deploy of an image built on the server: `SKIP_PULL=1 bash deploy.sh <tag>`.

## Operations

- **Logs:** `cd /opt/construction/deploy && docker compose logs -f api`
- **Redeploy an older version:** `bash deploy.sh <older-commit-sha>` (the image tag is the commit).
- **Restore a backup:** copy the dump from S3, then
  `docker compose exec -T db pg_restore -U postgres -d construction --clean --if-exists < file.dump`.
- **Row level security:** the API connects as `construction_app` (no superuser, no bypass). Do not point
  `DATABASE_URL` at the superuser for the running API, or the tenant isolation does not apply.
- **Not included:** document virus scanning (ClamAV needs about 1 GB more RAM; until it runs, uploaded
  files stay "being checked" and cannot be opened), a second server, monitoring
  and alerts. Add CloudWatch alarms for CPU, disk and the health check when real users arrive.
