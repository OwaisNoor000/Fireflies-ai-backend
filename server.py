import requests
from dotenv import load_dotenv
import os

load_dotenv()

url = 'https://api.fireflies.ai/graphql'
headers = {
    'Content-Type': 'application/json',
    'Authorization': f'Bearer {os.environ["FIREFLIES_KEY"]}'
}
print(os.environ["FIREFLIES_KEY"])

transcription_id = "01KMMY2Y01XZQ6F4Z14PRWJYC9"

# data = f'{{"query": "query Transcript($transcriptId: String!) {{ transcript(id: $transcriptId) {{ title summary {{ short_summary overview action_items outline keywords bullet_gist gist topics_discussed }} }} }}", "variables": {{"transcriptId": "{transcription_id}"}}}}'
data = {
    "query": """
    query Transcripts($fromDate: DateTime, $toDate: DateTime) {
      transcripts(fromDate: $fromDate, toDate: $toDate) {
        id
        title
        date
        transcript_url
        duration
        meeting_attendance {
        join_time
        leave_time
        name
        }
        cal_id,
        summary{
            meeting_type
        },
        analytics{
            speakers {
                speaker_id
                name
                duration
                word_count
                longest_monologue
                monologues_count
                filler_words
                questions
                duration_pct
                words_per_minute
            }
        }
      }
    }
    """,
    "variables": {
        "fromDate": "2026-01-01T00:00:00Z",
        "toDate": "2026-12-31T23:59:59Z"
    }
}
response = requests.post(url, json=data, headers=headers)

data =  response.json()
print(data)

customRecords = []
print(data)
print("======================")
for transcript in data["data"]["transcripts"]:
    customRecord = {
        "id": f"{transcript['id']}",
        "title": f"{transcript['title']}",
        "department": "Operations",
        "campaign": "Enterprise Push",
        "startTime": f"{transcript['meeting_attendance'][0]['join_time']}",
        "scheduledDurationMinutes": f"{transcript['duration']}",
        "actualDurationMinutes": f"{transcript['duration']}",
        "participants": [entry["name"] for entry in transcript['meeting_attendance'] ],
        "outcome": "overtime"
    }
    customRecords.append(customRecord)

print(customRecords)
