# Backend Denteel - Jacques

Backend service that fetches Fireflies transcripts, maps them into a dashboard-friendly schema, and stores records in `database.json`.

## 1. What This Service Does

- Runs a Flask API on port `8000`.
- Pulls transcripts from Fireflies GraphQL.
- Maps transcript data into a normalized structure used by the dashboard.
- Appends unique mapped records to `database.json`.
- Supports both manual updates and scheduled live updates.

Frontend repo:
- https://github.com/OwaisNoor000/Fireflies-ai-dashboard

## 2. Project Structure

- `server.py`: Main Flask app, scheduler, Fireflies fetch logic, mapping logic.
- `config.json`: Runtime settings (email, plan type, company domains, dashboard behavior).
- `database.json`: Mapped transcript records used by the frontend/dashboard.
- `.env`: Optional place for `FIREFLIES_KEY` (recommended).

## 3. Setup and Run

### Prerequisites

- Python 3.10+
- A Fireflies API key

### Install dependencies

```bash
pip install flask requests python-dotenv
```

### Configure credentials

No manual `config.json` edits are required for normal usage.
The frontend settings page manages these config values by calling backend config endpoints.

You can provide your Fireflies key in either of these ways:

1. `.env` file:

```env
FIREFLIES_KEY=your_fireflies_api_key
```

2. Frontend settings page (recommended for runtime changes):

- Frontend repo: https://github.com/OwaisNoor000/Fireflies-ai-dashboard
- The frontend persists values via `PATCH /config`.

3. `config.json` value (fallback/manual only):

```json
{
  "fireflies-api-key": "your_fireflies_api_key"
}
```

### Run the backend

```bash
python server.py
```

Server starts on:
- `http://localhost:8000`

## 4. `config.json` Explained

These values are expected to be managed by the frontend settings page in normal operation.
The backend reads and validates them, and uses them to control mapping and refresh behavior.

Current keys used by the service:

- `my-email` (string): Identity anchor used to determine host/owner role and your talk-time calculations.
- `startup` (boolean): Reserved runtime preference flag stored in config.
- `live-dashboard` (boolean): Enables the scheduler for automatic background refresh jobs.
- `fireflies-api-key` (string): Fireflies credential fallback when `FIREFLIES_KEY` is not set in `.env`.
- `paid-plan` (boolean): Chooses scheduler interval (`30m` paid vs `2h` free).
- `requests-used` (number): Stored usage counter field (currently not incremented by backend logic).
- `company-domains` (string[]): Defines which attendee email domains are classified as internal staff.

Validation highlights:
- `my-email` must be a valid email format.
- `paid-plan`, `startup`, and `live-dashboard` must be booleans.
- `company-domains` must be an array of strings.
- For backward compatibility, `live-dashbaord` is accepted as an alias for `live-dashboard` in `PATCH /config`.

## 5. API Schemas

### `GET /config`

Returns full config object.

Response schema:

```json
{
  "my-email": "string",
  "startup": true,
  "live-dashboard": true,
  "fireflies-api-key": "string",
  "paid-plan": false,
  "requests-used": 0,
  "company-domains": ["example.com"]
}
```

### `PATCH /config`

Updates selected config fields.

Allowed request fields:

```json
{
  "my-email": "string",
  "fireflies-api-key": "string",
  "paid-plan": true,
  "startup": true,
  "live-dashboard": true,
  "live-dashbaord": true,
  "company-domains": ["example.com", "example.org"]
}
```

Behavior:
- Rejects unknown keys with HTTP `400`.
- Rejects invalid value types with HTTP `400`.
- Returns updated config on success.

### `GET /database`

Returns mapped transcript records from `database.json`.

Record schema:

```json
{
  "title": "string",
  "department": "string",
  "campaign": "string",
  "ownerCategory": "by-you | by-other-staff",
  "ownerName": "string",
  "jacquesRole": "attendee | host",
  "meetingSizeType": "1:1 | 1:M",
  "meetingAudienceType": "staff | external",
  "startTime": "ISO-8601 UTC string",
  "scheduledDurationMinutes": 0,
  "actualDurationMinutes": 0,
  "myTalkTime": 0,
  "participants": ["string"],
  "participantDetails": [
    {
      "name": "string",
      "type": "staff | external",
      "company": "domain",
      "isExecutive": false,
      "talkativeScore": 0,
      "minutesConsumed": 0,
      "inquisitiveScore": 0
    }
  ],
  "outcome": "undertime"
}
```

### `POST /update`

Starts an async update job.

Input sources:
- JSON body OR query params
- `startDate` and `endDate` required

Accepted date formats:
- `YYYY-MM-DD`
- ISO datetime (with or without `Z`)

Request example:

```json
{
  "startDate": "2026-01-01",
  "endDate": "2026-03-30"
}
```

Responses:
- `202`: Update started.
- `409`: Update already running.
- `400`: Invalid/missing dates.

### `GET /progress`

Returns current/last update status.

Response fields include:
- `running`, `startedAt`, `completedAt`
- `startDate`, `endDate`
- `completedBatches`, `queuedBatches`
- `fetchedTranscripts`, `mappedTranscripts`, `appendedTranscripts`, `skippedDuplicates`
- `currentWindow`
- `message`, `error`

## 6. Rate Limits and Fetch Strategy

This service uses several safeguards and interval controls:

- Fireflies response cap handling:
  - `TRANSCRIPT_CAP = 50`
  - If a request returns 50+ transcripts, the date window is split into smaller windows and retried.
- Minimum split window:
  - `MIN_SPLIT_WINDOW_SECONDS = 60`
  - Prevents over-splitting very tiny windows.
- Scheduler polling:
  - `SCHEDULER_POLL_SECONDS = 30`
  - Background scheduler checks every 30 seconds.
- Live refresh interval:
  - Paid plan (`paid-plan = true`): every 30 minutes.
  - Free plan (`paid-plan = false`): every 2 hours.

Notes:
- There is no explicit per-minute request throttle in code; the interval-based scheduler is the main control mechanism.
- Duplicate mapped records are skipped before writing to `database.json`.

## 7. Fireflies API -> `database.json` Mapping

Source endpoint:
- Fireflies GraphQL `transcripts(fromDate, toDate)`

Selected source fields:
- Transcript: `title`, `host_email`, `duration`
- User: `user.user_id`
- Attendance: `meeting_attendance[].join_time`, `meeting_attendance[].name`
- Attendees: `meeting_attendees[].email`, `name`, `displayName`
- Analytics: `analytics.speakers[].duration`, `questions`, `name`

Mapping highlights:

- `title` <- `transcript.title`
- `department` <- `config.user-groups[user.user_id]` (empty if missing)
- `ownerCategory` <- `by-you` when `host_email == my-email`, else `by-other-staff`
- `jacquesRole` <- `attendee` when host matches `my-email`, else `host`
- `startTime` <- earliest `meeting_attendance.join_time` (UTC ISO)
- `scheduledDurationMinutes` and `actualDurationMinutes` <- `transcript.duration`
- `myTalkTime` <- percentage of your speaking duration over total duration
- `participantDetails[].type` <- `staff` if attendee email domain is in `company-domains`, otherwise `external`
- `participants` <- names extracted from `participantDetails`
- `meetingAudienceType` <- `staff` only when all participants are staff, otherwise `external`
- `meetingSizeType` <- `1:1` when participant count is 2, else `1:M`

Deduplication key when writing:
- (`title`, `startTime`, `actualDurationMinutes`)

## 8. Typical Workflow

1. Start backend (`python server.py`).
2. Open the frontend settings page and set email, API key, plan, domains, and dashboard mode.
3. Optionally set `FIREFLIES_KEY` in `.env` for local/dev fallback.
4. Trigger manual backfill with `POST /update`.
5. Use `GET /progress` to track job status.
6. Read mapped output via `GET /database` (consumed by frontend dashboard).
7. Keep `live-dashboard` enabled in frontend settings for scheduled auto-refresh.
