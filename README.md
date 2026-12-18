# Alcovia tool service

A small HTTP service for the eight assistant tools in `ASSIGNMENT.md`. It uses Python 3.10+ standard library modules and the supplied JSON files; no package installation is needed.

## Run

Requires Python 3.10+ (standard library only, no dependencies to install).

```bash
python app.py
```

- **Address**: `http://127.0.0.1:8000` (override with `HOST` and `PORT`)
- **Endpoints**:
  - `GET /tools` — tool descriptions and JSON argument schemas
  - `POST /tools/<tool_name>` — body: `{ "caller_id": "...", "role": "teen|parent|coach", "args": {} }`
  - `POST /reset` — restore baseline data and clear `actions_log.jsonl`

## Data and decisions

- The fixed current time is read from `data/meta.json`; the system clock is never used for tool rules.
- Errors use `forbidden` for access denial, `not_found` only for records that are unavailable to the caller, `invalid_request` for malformed or unsafe arguments, and `needs_clarification` for ambiguous input such as a timezone-less date-time or stop-word-only FAQ query.
- FAQ queries are bounded to keep search work predictable. A torn or malformed action-log line is ignored on startup, while valid reschedules are replayed only after their replacement timestamp passes validation.
- Access is checked against both sides of the student-parent and student-coach relationships. Teens can access themselves, parents their linked children, and coaches their assigned students. Student listings omit contact details. Session responses expose family summaries and never internal notes.
- Progress dates accept the source's `YYYY-MM-DD` and `DD/MM/YYYY` formats. Student IDs are matched case-insensitively. The exact duplicate S057 session is returned once. ST015 has no roadmap; the service reports that absence instead of inventing one.
- Session timestamps are compared as timezone-aware instants; for example, S007's `06:00Z` is later than `meta.now` at `10:00+05:30`.
- FAQ searches prefer the latest entry for a duplicate question (F017 over F002, F018 over F003). FAQs marked `internal` are available only to coaches.
- Upcoming/past filters use each session's start time compared with `meta.now`; cancelled sessions are excluded from those filtered views. The source lifecycle status is preserved in the response.
- Rescheduling requires a future scheduled session with 12 hours' notice, a replacement time at least 12 hours from `meta.now`, no overlap, no winter-break intersection (December 30 through January 3, including the session's end), and fewer than three successful reschedules for that student in the current month. Paused students cannot reschedule. These choices follow the newest matching FAQs. Actions are appended to `actions_log.jsonl` with the actor identity; reschedules replay on service restart. Reset clears the log and restores the baseline.

## Tests

```bash
python -m unittest discover -s tests -v
```

Covers the supplied sample calls, access control, data anomalies, date/timezone boundaries, FAQ visibility, action refusals, multi-step sequences, restart replay, and reset.
