# APM Notifier

The notifier checks **55 employers** for 2027 full-time graduate roles and summer internships. It also checks the public Y Combinator job selections and the [new-grad](https://github.com/SimplifyJobs/New-Grad-Positions) and [summer internship](https://github.com/SimplifyJobs/Summer2027-Internships) community trackers. Wellfound is disabled because the public feed is unavailable. Run `python3 -m apm_notifier sources` to see the configured list.

## What qualifies

- Each source looks for product, growth, marketing and go-to-market (GTM) roles independently. Palantir also includes new-grad Deployment Strategist listings. Vercel, Oura and Rippling use public employer boards.
- A graduate or entry-level title, a recognized program, or an explicit early-career qualification is required. Generic manager titles alone don't qualify. The checks reject explicit seniority and required prior experience beyond the new-grad range.
- Full postings may omit education or list a bachelor's alongside higher degrees. A mandatory postgraduate degree or existing security clearance excludes the role. Being eligible to obtain clearance later is allowed. Unreadable qualifications are held for retry.
- The year and region filters default to 2027 in the US, Canada and UK. Autodesk retains its Canada-only scope. Internship checks exclude explicit off-season terms and long placements. Internships open to bachelor's students can require continued enrollment after summer. Alerts flag detected return-to-school and later graduation requirements. Listings without a named season can still match when the employer advertises an internship without a conflicting term.
- These are text filters. Check the application for exact dates, eligible majors, work authorization and other individual requirements.

## How coverage works

- Cloudflare requests a scan every five minutes. An independent GitHub schedule checks for missed scans. TikTok starts first and can deliver eligible matches while slower boards finish. It checks the campus directory and a separate graduate search. Each search must return the advertised number of distinct job IDs. A changing or overlapping result gets one fresh pass and stays flagged if still incomplete.
- Apple, Amazon, Visa, Salesforce and NVIDIA scan their configured directories initially, then check new postings plus rotating older pages. Workday scans continue through the previous first page and save progress after accounting for unreadable postings. Capital One and Intuit use their job sitemaps. Google checks its early-career and intern search pages. Oracle checks all pages by country. Meta, Microsoft and Walmart use targeted browser searches whose public results can be limited.
- Adobe and Mastercard use their public careers directories first, with Workday as fallback. NVIDIA and Autodesk Canada have employer directory backups. HubSpot uses its Greenhouse feed and checks its paginated careers site if the feed is incomplete. The backup must cover all known posting IDs and the reported job count.
- NVIDIA checks the newest pages each scan and rotates one older page after the initial scan. It skips details for already notified requisitions, so the live match count excludes those IDs. If Workday blocks a description, the bot looks up the exact requisition on NVIDIA’s careers site before retrying later. If the full backup directory is interrupted, it checks the first page and prioritizes the unread pages next time.
- Workday retries up to two incomplete job IDs per scan using the employer's own search and the same filters. Unreadable entries keep coverage flagged while later pages are checked. On rotating boards, the queue survives restarts and blank cards without IDs are tracked by position.
- Visa checks the newest pages each scan and rotates one older page per scan after the initial pass. Failed detail checks with an exact Visa requisition ID enter the same retry queue so they cannot stall page rotation. The LinkedIn backup checks recent postings across the US, Canada and UK and counts as partial coverage. To reduce rate limits, the bot remembers confirmed ineligible listings for up to two hours. A change in the listing's URL, title, location or requisition ID triggers a fresh check. Unreadable details and eligible results are never reused for alerts.
- Opendoor and Rippling use their separate public Rippling boards and fall back to their own application pages. Wispr Flow uses its public Ashby directory, including secondary locations. Rubrik internships on the community list use the matching Greenhouse posting ID.
- ServiceNow sometimes blocks the detail page for JBR0003216, a Dublin internship. Only the exact previously verified URL and sitemap version can reuse the Dublin location after a 403. The original application must still confirm the employer and title. A changed or unavailable application leaves the check incomplete.
- Revolut uses [Point Nine’s board](https://jobs.pointnine.com/jobs?organization.id=21659), which can lag the employer. Uber compares its public feeds with the sitemap. The community trackers can include other employers. If an employer page is inaccessible, a matching active copy of the same requisition can supply the full description.
- Verified employer alerts can go out as each board finishes. Each community tracker loads its current list every scan and checks unnotified roles first. After three minutes it stops starting new detail checks, reports incomplete coverage and gives deferred entries priority within their group next time. Only their IDs are saved for scheduling. Each alert still needs fresh verification.
- Shopify supports both versions of its job directory. If Bloomberg's job count changes during a scan, the bot starts the search over once and flags a second change as incomplete.
- Requisition IDs and canonical links preserve deduplication across scans. Telegram groups multiple summer community results with individual links. Undelivered roles must qualify again before retry. A sustained failure triggers a warning after 15 minutes for TikTok or six hours for other sites, with at most one delivered warning per career site in seven days. A recovery clears the outage timer and preserves the warning history. This limit never applies to job alerts.
- A successful scan describes the configured pages checked. It cannot guarantee instant discovery of every vacancy. The workflow log reports each source's status separately.

## Hourly discovery

After the first successful scan each UTC hour with restored history, the cloud workflow uses
[TinySearch](https://docs.tinyfish.ai/tinysearch) to look for additional roles. Set
`TINYFISH_API_KEY` as a GitHub Actions secret to enable it. Both primary and backup scans use
the same lock, clock marker and SQLite history. The search step has a separate 90-second limit.
It uses up to 22 searches per pass, with US, Canadian and UK rankings rotating each hour.
Search results may lag or omit a job. Indexed LinkedIn headlines supply search terms only.
This step never signs into LinkedIn, reads a mailbox or alerts from a search snippet.

Only a live Greenhouse, Ashby or Lever listing published within seven days qualifies. The
extra search checks for specific duties in technology products, marketing, growth or GTM,
rejects sales prospecting and requires evidence of new-grad level or a summer term.
Employer posting IDs, board URLs, and exact normalized company, title and location combinations
are checked against prior alerts. Reposts with changed identifiers and wording may still slip
through. Distinct openings with identical names and locations may be suppressed by this check.
Unverified matches and empty scans stay quiet. Partial results appear in Actions logs.
A failed delivery is rechecked on the next hourly pass. The main employer checks still run on
their own schedule with their existing criteria and health notifications.

## Quick start with Docker

Docker is the easiest way to leave the service running on a Mac, home server, or small cloud host.

1. Create your local settings file:

   ```bash
   cp .env.example .env
   ```

2. Configure either Telegram or ntfy in `.env` using one of the sections below.

3. Verify the phone notification:

   ```bash
   docker compose run --rm notifier test-notification
   ```

4. Preview currently matching jobs without notifying or changing state:

   ```bash
   docker compose run --rm notifier check
   ```

5. Start the monitor:

   ```bash
   docker compose up --build -d
   docker compose logs -f notifier
   ```

The SQLite history lives in the persistent `notifier-state` Docker volume. Restarting or rebuilding the container does not cause duplicate alerts.

## Phone alerts

### Option A: Telegram

Telegram is private and gives each alert a tappable application link.

The easiest and safest setup is the interactive command below. It hides the token while you type, discovers your chat ID, stores the credentials in a user-readable-only `.env` file, and sends a test alert:

```bash
python3 -m apm_notifier setup-telegram
```

1. In Telegram, message `@BotFather`, run `/newbot`, and copy the bot token into `TELEGRAM_BOT_TOKEN` in `.env`.
2. Open the new bot and send it `/start`.
3. In a browser, open `https://api.telegram.org/bot<YOUR_TOKEN>/getUpdates` and copy the numeric `message.chat.id` into `TELEGRAM_CHAT_ID`.
4. Run the test-notification command above.

### Option B: ntfy

ntfy requires no bot account. Topics on the public ntfy server are reachable by anyone who knows their name, so use a long random topic.

1. Generate a topic name, for example with `openssl rand -hex 20`, and put it in `NTFY_TOPIC` in `.env`.
2. Install the ntfy app on your phone.
3. Subscribe in the app to `https://ntfy.sh/<YOUR_RANDOM_TOPIC>`.
4. Run the test-notification command above.

You can configure both; the service will send through both channels and considers an alert delivered if at least one succeeds.

## Run without Docker

The monitor uses only the Python standard library and needs Python 3.11 or newer.

```bash
cp .env.example .env
python3 -m apm_notifier test-notification
python3 -m apm_notifier check
python3 -m apm_notifier run
```

Your computer must remain awake and connected. For genuine 24/7 coverage, run the same Docker container on an always-on server or cloud container service with persistent storage.

## Free cloud monitoring with GitHub Actions

Cloudflare dispatches the included `.github/workflows/monitor.yml` every five minutes, and `.github/workflows/backup.yml` requests a separate check every five minutes, offset by three minutes. Both use the same scan, concurrency group and notification history. The repository may be public, but `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` must be stored as encrypted repository secrets under **Settings → Secrets and variables → Actions**. Never commit `.env`.

Cloud scans allow up to two isolated Chrome renders at once. A shared 260-second budget for new requests, retries and browser searches leaves time for alert delivery and history checks before the seven-minute step limit. Unfinished searches stay flagged for retry.

Runner queues, previous scans, provider rate limits and delays in the employer's feed can all delay a five-minute check. TikTok notifications no longer wait for the full multi-company scan once the job starts.

The workflow retries a missing Actions cache and checks SQLite integrity before use and before saving. If no history is available after both attempts, the existing first-run policy sends current matches again. A failed alert fails the run and remains eligible for retry after revalidation. If a scan fails, the workflow keeps committed alert history and restores prior page positions when the runner can finish the cleanup steps.

The backup uses [GitHub's automatic job token](https://docs.github.com/en/actions/concepts/security/github_token). It skips the scan if a primary scan started within the last six minutes and is still running or succeeded. A history check does not count. If the primary stops, fails or its status is unreadable, the backup runs the scanner with the same roles, delivery history and concurrency lock. A manual backup run always scans.

[GitHub can disable public schedules after 60 days without repository activity](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule). The first available backup check each UTC month publishes a [scheduler report](.github/scheduler-status.md) on the default branch, recording aggregate workflow counts for the previous UTC day. A failed report is retried on subsequent checks. Only the report job has write access. It never reads notification history or Telegram credentials.

GitHub may delay or drop scheduled jobs. If both triggers stop, the bot cannot issue its own warning. The external scheduler uses a separate GitHub credential and the backup runs independently of that credential.

## Useful commands

```bash
# One real check: persists results and sends any pending alerts
python3 -m apm_notifier run --once

# Continuous check every two minutes
python3 -m apm_notifier run --interval 120

# Read-only live preview
python3 -m apm_notifier check

# Source health and notification backlog
python3 -m apm_notifier status

# Read stored discovery and notification timestamps without modifying history
python3 -m apm_notifier history --company TikTok

# Show all configured companies
python3 -m apm_notifier sources

# Run automated tests
python3 -m unittest discover -s tests -v
```

Set the cloud workflow's **history_company** input to an exact company name for a read-only audit. The **show_tiktok_history** shortcut also works. Audits run independently, skip notification delivery and preserve the cloud cache. `notified_at` is the stored notification timestamp; older silent baselines can also populate it, so corroborate a disputed historical delivery with the corresponding run's `Alert delivered` log. LinkedIn alert dates do not establish when an employer first published a job.

## Customize the targets

Edit [`config/sources.json`](config/sources.json). Each source needs a stable `id`, display `name`, official `career_url`, and one or more searchable `urls`.

```json
{
  "id": "example",
  "name": "Example Company",
  "career_url": "https://example.com/careers",
  "include_adjacent_marketing": true,
  "require_early_career": true,
  "verify_all_education": true,
  "urls": ["https://example.com/careers/jobs"]
}
```

The extractor reads normal job links, JSON job APIs, JSON-LD `JobPosting` data, and embedded application state used by many JavaScript career sites. Career providers change their markup occasionally; the persisted `status` report and throttled phone health warning make those changes visible.

## First-run behavior

`ALERT_ON_FIRST_RUN=true` sends any matching role already live when the monitor first starts. Set it to `false` if you want the first successful check to establish a silent baseline and only alert for later additions.

Deleting the SQLite state intentionally resets deduplication and may alert for every currently matching job again.

## Location filtering

`ALLOWED_COUNTRIES=US,CA,UK` is the default. A posting must identify at least one allowed country, constituent region, province/state, or recognizable city. Multi-location roles qualify when at least one listed location is allowed. Shopify’s Americas, North America and NAMER labels qualify when the US or Canada is enabled. Generic `Remote`, worldwide, and missing-location postings are rejected because their eligibility cannot be confirmed.
