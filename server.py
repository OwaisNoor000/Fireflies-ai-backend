import json
import os
import time
from threading import Lock, Thread
from datetime import datetime, timedelta, timezone
from calendar import monthrange

import requests
from dotenv import load_dotenv
from flask import Flask, jsonify, request


CONFIG_PATH = "config.json"
DATABASE_PATH = "database.json"
ORIGINAL_RESPONSE_PATH = "original_api_resp.json"
FIREFLIES_URL = "https://api.fireflies.ai/graphql"
TRANSCRIPT_CAP = 50
MIN_SPLIT_WINDOW_SECONDS = 60
PAID_PLAN_INTERVAL_SECONDS = 30 * 60
FREE_PLAN_INTERVAL_SECONDS = 2 * 60 * 60
SCHEDULER_POLL_SECONDS = 30


app = Flask(__name__)
UPDATE_LOCK = Lock()
CONFIG_LOCK = Lock()
UPDATE_STATUS = {
    "running": False,
    "startedAt": "",
    "completedAt": "",
    "startDate": "",
    "endDate": "",
    "completedBatches": 0,
    "queuedBatches": 0,
    "fetchedTranscripts": 0,
    "mappedTranscripts": 0,
    "appendedTranscripts": 0,
    "skippedDuplicates": 0,
    "currentWindow": {"from": "", "to": ""},
    "message": "idle",
    "error": "",
}


@app.after_request
def add_cors_headers(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, PATCH, PUT, DELETE, OPTIONS"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
    return response


def load_config(path):
    with open(path, "r", encoding="utf-8") as file:
        config = json.load(file)

    config.setdefault("live-dashboard", False)
    return config


def save_config(path, config):
    with open(path, "w", encoding="utf-8") as file:
        json.dump(config, file, indent=2)


def normalize_company_domains(domains):
    normalized = []
    seen = set()

    for domain in domains:
        value = str(domain).strip().lower()
        if not value:
            continue
        if value in seen:
            continue

        seen.add(value)
        normalized.append(value)

    return normalized


def apply_config_updates(config, payload):
    updated = dict(config)
    canonical_payload = dict(payload)

    # Backward-compatible alias for a commonly misspelled key.
    if "live-dashbaord" in canonical_payload and "live-dashboard" not in canonical_payload:
        canonical_payload["live-dashboard"] = canonical_payload.get("live-dashbaord")

    if "my-email" in canonical_payload:
        email = str(canonical_payload.get("my-email") or "").strip().lower()
        if not email or "@" not in email:
            raise ValueError("my-email must be a valid email address.")
        updated["my-email"] = email

    if "fireflies-api-key" in canonical_payload:
        api_key = str(canonical_payload.get("fireflies-api-key") or "").strip()
        updated["fireflies-api-key"] = api_key

    if "paid-plan" in canonical_payload:
        paid_plan = canonical_payload.get("paid-plan")
        if not isinstance(paid_plan, bool):
            raise ValueError("paid-plan must be a boolean.")
        updated["paid-plan"] = paid_plan

    if "startup" in canonical_payload:
        startup = canonical_payload.get("startup")
        if not isinstance(startup, bool):
            raise ValueError("startup must be a boolean.")
        updated["startup"] = startup

    if "live-dashboard" in canonical_payload:
        live_dashboard = canonical_payload.get("live-dashboard")
        if not isinstance(live_dashboard, bool):
            raise ValueError("live-dashboard must be a boolean.")
        updated["live-dashboard"] = live_dashboard

    if "company-domains" in canonical_payload:
        domains = canonical_payload.get("company-domains")
        if not isinstance(domains, list):
            raise ValueError("company-domains must be an array of domain strings.")
        updated["company-domains"] = normalize_company_domains(domains)

    return updated


def extract_domain(email):
    if not email or "@" not in email:
        return ""
    return email.split("@", 1)[1].lower()


def extract_email_local_part(email):
    if not email or "@" not in email:
        return ""
    return email.split("@", 1)[0]


def parse_iso_utc(value):
    if not value:
        return None

    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def format_iso_utc(value):
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_client_date(value, is_end=False):
    if not value:
        raise ValueError("Date value is required.")

    value = value.strip()
    if not value:
        raise ValueError("Date value is required.")

    try:
        if len(value) == 10:
            parsed = datetime.fromisoformat(value).replace(tzinfo=timezone.utc)
            if is_end:
                return parsed.replace(hour=23, minute=59, second=59, microsecond=999000)
            return parsed.replace(hour=0, minute=0, second=0, microsecond=0)

        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except ValueError as exc:
        raise ValueError(f"Invalid date format: {value}") from exc


def resolve_attendee_name(attendee, attendance, idx):
    name = attendee.get("name") or attendee.get("displayName") or ""
    if not name and idx < len(attendance):
        name = attendance[idx].get("name") or ""
    if not name:
        name = extract_email_local_part(attendee.get("email", ""))
    return name


def is_staff_email(email, company_domains):
    return extract_domain(email) in company_domains


def safe_load_json_array(path):
    if not os.path.exists(path):
        return []

    with open(path, "r", encoding="utf-8") as file:
        content = file.read().strip()
        if not content:
            return []
        payload = json.loads(content)
        return payload if isinstance(payload, list) else [payload]


def append_json_records(path, new_records):
    existing = safe_load_json_array(path)
    existing.extend(new_records)

    with open(path, "w", encoding="utf-8") as file:
        json.dump(existing, file, indent=2)


def build_record_key(record):
    return (
        record.get("title", ""),
        record.get("startTime", ""),
        record.get("actualDurationMinutes", 0),
    )


def append_json_records_unique(path, new_records):
    existing = safe_load_json_array(path)
    seen = {build_record_key(record) for record in existing if isinstance(record, dict)}

    appended = 0
    for record in new_records:
        if not isinstance(record, dict):
            continue

        key = build_record_key(record)
        if key in seen:
            continue

        existing.append(record)
        seen.add(key)
        appended += 1

    with open(path, "w", encoding="utf-8") as file:
        json.dump(existing, file, indent=2)

    return appended


def normalize_iso_utc(value):
    if not value:
        return ""

    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    except ValueError:
        return value


def get_transcript_start_time(transcript):
    attendance = transcript.get("meeting_attendance") or []
    timestamps = []
    for entry in attendance:
        parsed = parse_iso_utc(entry.get("join_time", ""))
        if parsed:
            timestamps.append(parsed)

    if timestamps:
        return min(timestamps)

    return None


def get_participants(transcript):
    speakers = transcript.get("speakers") or []
    names = [speaker.get("name", "") for speaker in speakers if speaker.get("name")]

    if names:
        return names

    attendance = transcript.get("meeting_attendance") or []
    return [entry.get("name", "") for entry in attendance if entry.get("name")]


def get_questions_by_speaker(transcript):
    analytics_speakers = ((transcript.get("analytics") or {}).get("speakers")) or []
    return {speaker.get("name", ""): speaker.get("questions", 0) or 0 for speaker in analytics_speakers}


def get_duration_by_speaker(transcript):
    analytics_speakers = ((transcript.get("analytics") or {}).get("speakers")) or []
    return {speaker.get("name", ""): speaker.get("duration", 0) or 0 for speaker in analytics_speakers}


def get_meeting_audience_type(participant_details):
    if not participant_details:
        return "external"

    only_staff = all(participant.get("type") == "staff" for participant in participant_details)
    return "staff" if only_staff else "external"


def lookup_user_group(user_id, config):
    user_groups = config.get("user-groups", {})
    return user_groups.get(user_id, "")


def build_participant_details(transcript, company_domains, my_email):
    questions_by_name = get_questions_by_speaker(transcript)
    duration_by_name = get_duration_by_speaker(transcript)
    transcript_duration = transcript.get("duration") or 0

    attendees = transcript.get("meeting_attendees") or []
    attendance = transcript.get("meeting_attendance") or []
    details = []

    for idx, attendee in enumerate(attendees):
        attendee_email = (attendee.get("email") or "").strip().lower()
        if attendee_email and attendee_email == my_email:
            continue

        # Prefer attendee-provided names, then attendance name by index, then email local-part.
        name = resolve_attendee_name(attendee, attendance, idx)

        email = attendee.get("email", "")
        domain = extract_domain(email)
        minutes_consumed = duration_by_name.get(name, 0)
        talkative_score = 0

        if transcript_duration:
            talkative_score = (minutes_consumed / transcript_duration) * 100

        details.append(
            {
                "name": name,
                "type": "staff" if is_staff_email(email, company_domains) else "external",
                "company": domain,
                "isExecutive": False,
                "talkativeScore": round(talkative_score, 2),
                "minutesConsumed": minutes_consumed,
                "inquisitiveScore": questions_by_name.get(name, 0),
            }
        )

    return details


def get_my_talk_time(transcript, my_email):
    transcript_duration = transcript.get("duration") or 0
    if not transcript_duration:
        return 0.0

    duration_by_name = get_duration_by_speaker(transcript)
    attendees = transcript.get("meeting_attendees") or []
    attendance = transcript.get("meeting_attendance") or []

    my_minutes = 0
    for idx, attendee in enumerate(attendees):
        attendee_email = (attendee.get("email") or "").strip().lower()
        if not attendee_email or attendee_email != my_email:
            continue

        name = resolve_attendee_name(attendee, attendance, idx)
        my_minutes += duration_by_name.get(name, 0) or 0

    return round((my_minutes / transcript_duration) * 100, 2)


def map_transcript(transcript, config):
    my_email = (config.get("my-email") or "").lower()
    company_domains = {domain.strip().lower() for domain in config.get("company-domains", []) if domain}
    host_email = (transcript.get("host_email") or "").lower()

    transcript_start_time = get_transcript_start_time(transcript)
    first_join_time = format_iso_utc(transcript_start_time) if transcript_start_time else ""

    participant_details = build_participant_details(transcript, company_domains, my_email)
    participants = [participant.get("name", "") for participant in participant_details if participant.get("name")]

    user = transcript.get("user") or {}
    user_id = user.get("user_id") or ""

    return {
        "title": transcript.get("title", ""),
        "department": lookup_user_group(user_id, config),
        "campaign": "",
        "ownerCategory": "by-you" if host_email == my_email else "by-other-staff",
        "ownerName": "",
        "jacquesRole": "attendee" if host_email == my_email else "host",
        "meetingSizeType": "1:1" if len(participants) == 2 else "1:M",
        "meetingAudienceType": get_meeting_audience_type(participant_details),
        "startTime": first_join_time,
        "scheduledDurationMinutes": transcript.get("duration", 0),
        "actualDurationMinutes": transcript.get("duration", 0),
        "myTalkTime": get_my_talk_time(transcript, my_email),
        "participants": participants,
        "participantDetails": participant_details,
        "outcome": "undertime",
    }


def fetch_transcripts(api_key, from_date, to_date):
    query_payload = {
        "query": """
        query Transcripts($fromDate: DateTime, $toDate: DateTime) {
          transcripts(fromDate: $fromDate, toDate: $toDate) {
            id
            title
            host_email
            duration
            speakers {
              name
            }
            user {
              user_id
            }
            meeting_attendance {
              name
              join_time
              leave_time
            }
            meeting_attendees {
              displayName
              email
              name
            }
            analytics {
              speakers {
                name
                duration
                questions
              }
            }
          }
        }
        """,
        "variables": {
            "fromDate": format_iso_utc(from_date),
            "toDate": format_iso_utc(to_date),
        },
    }

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }

    response = requests.post(FIREFLIES_URL, json=query_payload, headers=headers, timeout=45)
    response.raise_for_status()
    return response.json()


def split_window(start_date, end_date):
    midpoint = start_date + (end_date - start_date) / 2
    second_start = midpoint + timedelta(milliseconds=1)
    if second_start > end_date:
        second_start = end_date
    return (start_date, midpoint), (second_start, end_date)


def subtract_months(value, months):
    year = value.year
    month = value.month - months

    while month <= 0:
        month += 12
        year -= 1

    day = min(value.day, monthrange(year, month)[1])
    return value.replace(year=year, month=month, day=day)


def begin_update_job(start_date, end_date, status_message):
    with UPDATE_LOCK:
        if UPDATE_STATUS.get("running"):
            return False

        UPDATE_STATUS.update(
            {
                "running": True,
                "startedAt": format_iso_utc(datetime.now(timezone.utc)),
                "completedAt": "",
                "startDate": format_iso_utc(start_date),
                "endDate": format_iso_utc(end_date),
                "completedBatches": 0,
                "queuedBatches": 1,
                "fetchedTranscripts": 0,
                "mappedTranscripts": 0,
                "appendedTranscripts": 0,
                "skippedDuplicates": 0,
                "currentWindow": {"from": format_iso_utc(start_date), "to": format_iso_utc(end_date)},
                "message": status_message,
                "error": "",
            }
        )

    worker = Thread(target=run_update_job, args=(start_date, end_date), daemon=True)
    worker.start()
    return True


def run_scheduler_forever():
    last_started_at = None

    while True:
        try:
            with CONFIG_LOCK:
                config = load_config(CONFIG_PATH)

            live_dashboard = bool(config.get("live-dashboard", False))
            if not live_dashboard:
                last_started_at = None
                time.sleep(SCHEDULER_POLL_SECONDS)
                continue

            interval_seconds = PAID_PLAN_INTERVAL_SECONDS if config.get("paid-plan") else FREE_PLAN_INTERVAL_SECONDS
            now_utc = datetime.now(timezone.utc)

            if last_started_at and (now_utc - last_started_at).total_seconds() < interval_seconds:
                time.sleep(SCHEDULER_POLL_SECONDS)
                continue

            range_start = subtract_months(now_utc, 3)
            started = begin_update_job(range_start, now_utc, "scheduled-started")
            if started:
                last_started_at = now_utc

        except Exception:
            # Keep scheduler alive even if a transient config/read/network issue occurs.
            pass

        time.sleep(SCHEDULER_POLL_SECONDS)


def update_status(**updates):
    with UPDATE_LOCK:
        UPDATE_STATUS.update(updates)


def get_status_snapshot():
    with UPDATE_LOCK:
        return dict(UPDATE_STATUS)


def collect_transcripts_for_range(api_key, start_date, end_date):
    queue = [(start_date, end_date)]
    collected = []
    completed_batches = 0

    while queue:
        window_start, window_end = queue.pop(0)
        update_status(
            completedBatches=completed_batches,
            queuedBatches=len(queue) + 1,
            currentWindow={"from": format_iso_utc(window_start), "to": format_iso_utc(window_end)},
            message="fetching",
        )

        api_response = fetch_transcripts(api_key, window_start, window_end)
        graphql_errors = api_response.get("errors")
        if graphql_errors:
            raise RuntimeError(f"GraphQL returned errors: {graphql_errors}")

        transcripts = (api_response.get("data") or {}).get("transcripts") or []
        completed_batches += 1

        # Fireflies caps transcript results per request; split windows that hit cap.
        if (
            len(transcripts) >= TRANSCRIPT_CAP
            and (window_end - window_start).total_seconds() > MIN_SPLIT_WINDOW_SECONDS
        ):
            first_half, second_half = split_window(window_start, window_end)
            queue.insert(0, second_half)
            queue.insert(0, first_half)
            update_status(
                completedBatches=completed_batches,
                queuedBatches=len(queue),
                message="splitting-window",
            )
            continue

        for transcript in transcripts:
            transcript_start = get_transcript_start_time(transcript)
            if not transcript_start:
                continue
            if start_date <= transcript_start <= end_date:
                collected.append(transcript)

        update_status(
            completedBatches=completed_batches,
            queuedBatches=len(queue),
            fetchedTranscripts=len(collected),
            message="fetching",
        )

    return collected, completed_batches


def run_update_job(start_date, end_date):
    try:
        load_dotenv()
        config = load_config(CONFIG_PATH)
        api_key = os.getenv("FIREFLIES_KEY") or config.get("fireflies-api-key")
        if not api_key:
            raise ValueError("Missing Fireflies API key. Set FIREFLIES_KEY or config.json fireflies-api-key.")

        transcripts, completed_batches = collect_transcripts_for_range(api_key, start_date, end_date)
        mapped_records = [map_transcript(transcript, config) for transcript in transcripts]
        appended_count = append_json_records_unique(DATABASE_PATH, mapped_records)

        update_status(
            running=False,
            completedAt=format_iso_utc(datetime.now(timezone.utc)),
            completedBatches=completed_batches,
            queuedBatches=0,
            fetchedTranscripts=len(transcripts),
            mappedTranscripts=len(mapped_records),
            appendedTranscripts=appended_count,
            skippedDuplicates=max(0, len(mapped_records) - appended_count),
            currentWindow={"from": "", "to": ""},
            message="completed",
            error="",
        )
    except Exception as exc:
        update_status(
            running=False,
            completedAt=format_iso_utc(datetime.now(timezone.utc)),
            queuedBatches=0,
            currentWindow={"from": "", "to": ""},
            message="failed",
            error=str(exc),
        )


@app.get("/database")
def get_database():
    return jsonify(safe_load_json_array(DATABASE_PATH))


@app.get("/config")
def get_config():
    return jsonify(load_config(CONFIG_PATH))


@app.patch("/config")
def update_config():
    payload = request.get_json(silent=True) or {}
    allowed_fields = {
        "my-email",
        "fireflies-api-key",
        "paid-plan",
        "startup",
        "live-dashboard",
        "live-dashbaord",
        "company-domains",
    }
    unknown_fields = [key for key in payload.keys() if key not in allowed_fields]

    if unknown_fields:
        return jsonify({"error": f"Unsupported config fields: {', '.join(unknown_fields)}"}), 400

    if not payload:
        return jsonify({"error": "Request body is required."}), 400

    try:
        with CONFIG_LOCK:
            existing = load_config(CONFIG_PATH)
            updated = apply_config_updates(existing, payload)
            save_config(CONFIG_PATH, updated)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    return jsonify(updated)


@app.post("/update")
def start_update():
    payload = request.get_json(silent=True) or {}
    start_raw = payload.get("startDate") or request.args.get("startDate")
    end_raw = payload.get("endDate") or request.args.get("endDate")

    try:
        start_date = parse_client_date(start_raw, is_end=False)
        end_date = parse_client_date(end_raw, is_end=True)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    if end_date < start_date:
        return jsonify({"error": "endDate must be greater than or equal to startDate."}), 400

    if not begin_update_job(start_date, end_date, "started"):
        return jsonify({"error": "An update is already running.", "progress": get_status_snapshot()}), 409

    return jsonify({"message": "Update started.", "progress": get_status_snapshot()}), 202


@app.get("/progress")
def get_progress():
    return jsonify(get_status_snapshot())


def main():
    scheduler = Thread(target=run_scheduler_forever, daemon=True)
    scheduler.start()
    app.run(host="0.0.0.0", port=8000, debug=False)


if __name__ == "__main__":
    main()
