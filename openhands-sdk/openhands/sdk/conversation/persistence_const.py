import re


BASE_STATE = "base_state.json"
EVENTS_DIR = "events"
# Accept 5+ digits: the writer pads to a 5-digit minimum but does not cap width.
# Keep legacy hex IDs and accept ULIDs (26 Crockford Base32 digits, 128 bits).
EVENT_NAME_RE = re.compile(
    r"^event-(?P<idx>\d{5,})-"
    r"(?P<event_id>[0-9a-fA-F\-]{8,}|(?ai:[0-7][0-9A-HJKMNP-TV-Z]{25}))\.json$"
)
EVENT_FILE_PATTERN = "event-{idx:05d}-{event_id}.json"
