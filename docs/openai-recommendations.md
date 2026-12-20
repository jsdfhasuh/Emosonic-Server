# OpenAI music profiles and recommendations

The opt-in `recommendation_agent.provider = openai` path uses the official API.
Music profiles and daily selection default to `gpt-6.2-sol`. Chat uses
`gpt-6-luna`. The analysis and song ordering use playback history, counts,
favorites and negative feedback from the database.

## Configuration

```ini
[recommendation_agent]
enabled = on
provider = openai
api_base_url = https://api.openai.com/v1
api_key =
api_key_file = /run/secrets/track_metadata_openai_key
model = gpt-6-luna
timeout_seconds = 120
reasoning_effort = low
profile_enabled = on
profile_model = gpt-6.2-sol
avatar_generation_enabled = on
daily_selection_enabled = on
daily_model = gpt-6.2-sol
profile_refresh_interval_seconds = 21600
profile_batch_size = 2
cache_ttl_seconds = 900

[track_metadata_llm]
; Keep existing model/key/enrichment settings in this section.
monthly_budget_usd = 60
budget_safety_buffer_usd = 3
daily_budget_usd = 3
budget_timezone = Asia/Shanghai
```

Exactly one recommendation key source (`api_key`, `api_key_file`, `api_key_env`)
must be nonempty. Both services may reference the same private key file, but
credentials are never inherited from a different provider. Legacy compatible
provider mode is unchanged and is not covered by this OpenAI budget path.

## Music avatars

The web profile's avatar editor offers GPT Image 2.6 Flare when the OpenAI provider and
`avatar_generation_enabled` are enabled. The user can edit the description suggested by
their listening tags and choose an art style. Clicking Generate sends the description
and style to the Images API for one square image. The preview stays in the browser
until the user chooses to save it through the account's avatar upload form.

Each generation reserves funds from the same daily and monthly ledger. A verified
response settles the reported token usage and logs `avatar_generation_accounted`.
An interrupted request or an unverifiable usage report retains the reservation.

## Background behavior

- A separate daemon profile job checks bounded users each tick. Successful
  profiles refresh no sooner than six hours; unchanged music facts are reused.
  A model change takes effect at the next eligible refresh. Failed attempts
  back off per user and retain the previous profile. Set
  `profile_model = gpt-6-luna` to use Luna for profiles.
- Daily playlists first recall at most 150 eligible local tracks. OpenAI ranks
  request-local IDs. Sol compares the candidates' albums, credited artists and
  available music tags with up to 90 days of listening history. Setting
  `daily_model = gpt-6-luna` selects the compact ranking input for daily playlists.
  Repeated IDs keep their first position, and omitted IDs
  caused by repeats are appended in local candidate order. Wrong lengths and
  unknown IDs are rejected.
  Listening/negative feedback eligibility and diversity are rechecked before save.
- Same-day existing playlists and API backfill remain non-billable. A deliberate
  first-day replacement needs a private playlist backup and a validated replacement;
  enabling the switch alone does not delete today's playlist.
- Chat still returns outside-library artists, retains filtering and cached
  follow-ups. The SSE endpoint emits the existing events after the completion has
  been accounted and validated; it does not expose unaccounted partial tokens.
- The server profile page/API only reads cached AI analysis. Flutter consumes
  unchanged daily song entries; no client build is needed for these features.

## Learning from repeated listening

Sol uses current high-quality tags and moods for songs played on multiple dates
in the last 30 days. It compares the latest seven days with the preceding 23.
The profile gets aggregate patterns shared by different artists. The daily
ranker can also see up to ten example songs. These are metadata observations,
not audio measurements or evidence of intent.

The ranker may consider up to eight unheard songs from those albums within the
existing candidate limit. An album neighbor must share a tag or mood. Recent
recommendations, negative feedback, known title variants and stale metadata
are excluded. A matching album never guarantees a playlist position.

For longer feedback the server reads up to 42 days of retained playlists,
existing per-user archives and album discovery placements. Missing archives
can contribute discovery-only days. Day one is the date listed. The daily
ranker sees completed days 2–7 and 8–30 separately, using the latest eligible
listing for each song in each window. The profile uses a weekly cutoff at
Monday midnight. Counts distinguish prior plays, new stars, later returns and
other album tracks heard after the listed track. The source of a play remains
unknown. An absence of plays does not count as a skip.

When regional exploration is enabled, a separate budgeted Luna call can
suggest up to six artist and title searches based on a subgenre supported by
two different artists with repeat listening. Only exact hits from the current
storefront can reach the Sol ranking step. A single standard album can resolve
competing single and deluxe editions from the same artist. Ambiguous matches
are skipped. Model output never supplies a release ID or link. Existing
library exclusions, release verification, allocation and daily limits remain
in effect. Unavailable optional searches leave the original catalog path intact.

## Budget and failures

These workloads reserve spending through the existing `mb:*` ledger before
HTTP and settle before using output. Metadata and recommendations together have
USD 57 admission capacity within the USD 60 monthly limit, and USD 3 daily pacing
in Asia/Shanghai. Existing counters are not reset; unknown-outcome reservations
are retained. Prices are conservative software estimates, not a provider invoice.

No hidden retries, repair requests, browsing tools or fallback providers are used
by the OpenAI recommendation path. Daily ranking, profiles and chat share a
provider lease. Album discovery uses a separate lease and draws from the same
budget. Sol daily ranking has its own 5/10/20/30-minute transient-error backoff.
An unverifiable charge pauses requests across workloads until reconciled.

Logs use `openai_recommendation_accounted workload=profile|daily|chat|style|album_discovery` with
the model and micro-USD cost. Local deterministic tests mock
OpenAI; a live deployment still requires bounded profile/daily/chat probes and
separate user listening acceptance.

## Client acceptance

No Android or Windows application build is required. On each platform:

1. Open Discovery and pull to refresh daily recommendations. The existing daily
   playlist must open with real library songs and its normal cover/title fields.
2. Refresh again: the same day's order should remain stable, with no additional
   `recommendation_daily` reservation or accounted-call log.
3. Tap a recommended song once. Record expected versus actual title/audio and
   whether playback starts with one tap; backend health does not establish this.
4. Confirm favorites, play history and negative feedback retain their behavior.

For a playback mismatch, provide both Android controller and Windows authority
logs with the test time and expected/actual behavior. The default Windows log is
`%USERPROFILE%\Documents\debug.log`; it must not be edited or truncated. Android
logs may be collected read-only through an already-authorized ADB connection.
Server-side evidence is `openai_recommendation_accounted` and the persisted budget
workload records. Real-device and subjective listening acceptance are separate
from automated tests and the bounded live service probes.
