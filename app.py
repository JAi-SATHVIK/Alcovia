"""Small, dependency-free HTTP tool layer for the Alcovia take-home."""

from __future__ import annotations

import copy
import json
import os
import re
import socket
import threading
import time
import unicodedata
from datetime import date, datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit


ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
ACTION_LOG = ROOT / "actions_log.jsonl"
MAX_REQUEST_BYTES = 1_048_576
MAX_FAQ_QUERY_CHARS = 4096
MAX_FAQ_TOKENS = 512
MAX_TEXT_CHARS = 10_000
MAX_ACTION_LINE_BYTES = 2_000_000
MAX_CONCURRENT_REQUESTS = 64


class ToolError(Exception):
    """An expected request or authorization failure in the public contract."""

    def __init__(self, code: str, message: str, status: int) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _bad_request(message: str) -> ToolError:
    return ToolError("invalid_request", message, HTTPStatus.BAD_REQUEST)


def _not_found(message: str) -> ToolError:
    return ToolError("not_found", message, HTTPStatus.NOT_FOUND)


def _forbidden(message: str = "This caller is not allowed to access that student.") -> ToolError:
    return ToolError("forbidden", message, HTTPStatus.FORBIDDEN)


def _needs_clarification(message: str) -> ToolError:
    return ToolError("needs_clarification", message, HTTPStatus.BAD_REQUEST)


def _key(value: Any) -> str:
    return value.strip().casefold() if isinstance(value, str) else ""


def _required_text(args: dict[str, Any], name: str) -> str:
    value = args.get(name)
    if not isinstance(value, str) or not value.strip():
        raise _bad_request(f"'{name}' must be a non-empty string.")
    cleaned = value.strip()
    if len(cleaned) > MAX_TEXT_CHARS:
        raise _bad_request(f"'{name}' is too long.")
    if any(ord(char) == 0 or 0xD800 <= ord(char) <= 0xDFFF for char in cleaned):
        raise _bad_request(f"'{name}' contains unsupported control characters.")
    return cleaned


def _parse_iso_datetime(value: Any, field: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise _bad_request(f"'{field}' must be an ISO 8601 date-time with a timezone.")
    normalized = value.strip()
    if re.fullmatch(r"(?:\d{4}-\d{2}-\d{2}|\d{8}|\d{4}-?W\d{2}-?\d)", normalized, flags=re.ASCII):
        raise _bad_request(f"'{field}' must include a time and timezone.")
    if normalized.endswith(("z", "Z")):
        normalized = normalized[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise _bad_request(f"'{field}' must be a valid ISO 8601 date-time.") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise _needs_clarification(f"'{field}' needs a timezone so the appointment time is unambiguous.")
    return parsed


def _parse_source_date(value: Any) -> date:
    """Read the two date formats found in the supplied progress data."""
    if not isinstance(value, str):
        raise ValueError("date is not text")
    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"unsupported source date: {value}")


def _parse_argument_date(value: Any, field: str) -> date:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value.strip(), flags=re.ASCII):
        raise _bad_request(f"'{field}' must use YYYY-MM-DD format.")
    try:
        return date.fromisoformat(value.strip())
    except ValueError as exc:
        raise _bad_request(f"'{field}' must be a valid calendar date.") from exc


def _timezone_from_metadata(name: str, fallback: timedelta | None) -> timezone:
    fixed_offsets = {
        "UTC": timedelta(0),
        "Etc/UTC": timedelta(0),
        "Asia/Kolkata": timedelta(hours=5, minutes=30),
        "Asia/Calcutta": timedelta(hours=5, minutes=30),
    }
    offset = fixed_offsets.get(name, fallback)
    if offset is None:
        raise RuntimeError("meta.json timezone cannot be resolved.")
    return timezone(offset, name)


def _tokens(value: str) -> list[str]:
    value = "".join(
        char for char in unicodedata.normalize("NFKD", value)
        if not unicodedata.combining(char)
    ).casefold()
    value = re.sub(r"\b(?:1|one)[\s-]+on[\s-]+(?:1|one)\b", "oneonone", value)
    value = value.replace("pro-rata", "prorata").replace("prorata", "pro rata")
    value = re.sub(r"[’']", "", value)
    words = re.findall(r"[^\W_]+", value, flags=re.UNICODE)
    stop_words = {
        "a", "an", "and", "are", "as", "at", "can", "do", "does", "for", "how",
        "i", "in", "is", "it", "me", "of", "on", "or", "the", "to", "we", "what",
        "when", "where", "which", "who", "why", "with", "you", "your", "no", "not", "there",
    }
    result: list[str] = []
    for word in words:
        if word in stop_words:
            continue
        # Fold common plurals without a search dependency.
        if len(word) > 4 and word.endswith("ies"):
            word = word[:-3] + "y"
        elif len(word) > 5 and word.endswith(("ches", "shes", "xes", "zes")):
            word = word[:-2]
        elif len(word) > 4 and word.endswith("ing"):
            word = word[:-3]
            if word.endswith("schedul"):
                word += "e"
        elif len(word) > 3 and word.endswith("s"):
            word = word[:-1]
        result.append(word)
    return result


def _token_overlap(query: set[str], candidate: set[str]) -> set[str]:
    """Return bounded exact-token matches."""
    return query & candidate


class ToolService:
    """Loads the fixture data and applies the shared access and action rules."""

    def __init__(self, data_dir: Path = DATA_DIR, action_log_path: Path = ACTION_LOG) -> None:
        self.data_dir = Path(data_dir)
        self.action_log_path = Path(action_log_path)
        self.lock = threading.RLock()
        self._load_baseline()
        self.events = self._read_action_log()
        self._replay_reschedules()

    def _read_json(self, filename: str) -> Any:
        path = self.data_dir / filename
        try:
            with path.open("r", encoding="utf-8") as handle:
                return json.load(handle)
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Could not load {path}: {exc}") from exc

    def _load_baseline(self) -> None:
        self.students = self._read_json("students.json")
        self.parents = self._read_json("parents.json")
        self.coaches = self._read_json("coaches.json")
        self.roadmaps = self._read_json("roadmaps.json")
        self._original_sessions = self._read_json("sessions.json")
        self.progress_logs = self._read_json("progress_logs.json")
        self.faqs = self._read_json("faqs.json")
        for filename, records in (
            ("students.json", self.students), ("parents.json", self.parents),
            ("coaches.json", self.coaches), ("roadmaps.json", self.roadmaps),
            ("sessions.json", self._original_sessions), ("progress_logs.json", self.progress_logs),
            ("faqs.json", self.faqs),
        ):
            if not isinstance(records, list) or any(not isinstance(record, dict) for record in records):
                raise RuntimeError(f"{filename} must contain a JSON array of objects.")
        meta = self._read_json("meta.json")
        if not isinstance(meta, dict) or not isinstance(meta.get("now"), str):
            raise RuntimeError("meta.json must contain an ISO 8601 'now' value.")
        try:
            meta_now = meta["now"].strip()
            if meta_now.endswith(("z", "Z")):
                meta_now = meta_now[:-1] + "+00:00"
            self.now = datetime.fromisoformat(meta_now)
        except ValueError as exc:
            raise RuntimeError("meta.json contains an invalid 'now' value.") from exc
        if self.now.tzinfo is None or self.now.utcoffset() is None:
            raise RuntimeError("meta.json 'now' must include a timezone.")
        timezone_name = meta.get("timezone", "Asia/Kolkata")
        if not isinstance(timezone_name, str) or not timezone_name:
            raise RuntimeError("meta.json contains an invalid 'timezone'.")
        self.program_timezone = _timezone_from_metadata(timezone_name, self.now.utcoffset())

        self.sessions = self._deduplicate_exact_sessions(copy.deepcopy(self._original_sessions))
        self.students_by_id = self._index(self.students, "student_id")
        self.parents_by_id = self._index(self.parents, "parent_id")
        self.coaches_by_id = self._index(self.coaches, "coach_id")
        self.roadmaps_by_student = self._index(self.roadmaps, "student_id")

    @staticmethod
    def _index(records: Any, field: str) -> dict[str, dict[str, Any]]:
        if not isinstance(records, list):
            raise RuntimeError(f"Expected a list while indexing {field}.")
        result: dict[str, dict[str, Any]] = {}
        for record in records:
            if not isinstance(record, dict) or not isinstance(record.get(field), str):
                raise RuntimeError(f"Every record must have a string {field}.")
            key = _key(record[field])
            if key in result:
                raise RuntimeError(f"Duplicate {field}: {record[field]}")
            result[key] = record
        return result

    @staticmethod
    def _deduplicate_exact_sessions(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        seen: set[str] = set()
        result: list[dict[str, Any]] = []
        for record in records:
            marker = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            if marker not in seen:
                seen.add(marker)
                result.append(record)
        return result

    def _read_action_log(self) -> list[dict[str, Any]]:
        if not self.action_log_path.exists():
            return []
        events: list[dict[str, Any]] = []
        try:
            content = self.action_log_path.read_text(encoding="utf-8")
            if content and not content.endswith("\n"):
                # Drop a torn final record before the next append.
                content = content[: content.rfind("\n") + 1]
                self.action_log_path.write_text(content, encoding="utf-8", newline="\n")
            for line in content.splitlines():
                if not line.strip():
                    continue
                if len(line.encode("utf-8")) > MAX_ACTION_LINE_BYTES:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(event, dict):
                    events.append(event)
        except OSError as exc:
            raise RuntimeError(f"Could not read action log: {exc}") from exc
        return events

    def _replay_reschedules(self) -> None:
        for event in self.events:
            if event.get("action") != "reschedule_session":
                continue
            session_key = _key(event.get("session_id"))
            new_datetime = event.get("new_datetime")
            if not session_key or not isinstance(new_datetime, str):
                continue
            try:
                _parse_iso_datetime(new_datetime, "new_datetime")
            except ToolError:
                continue
            for session in self.sessions:
                if _key(session.get("session_id")) == session_key:
                    session["start"] = new_datetime

    def _append_event(self, event: dict[str, Any]) -> None:
        self.action_log_path.parent.mkdir(parents=True, exist_ok=True)
        serialized = json.dumps(event, ensure_ascii=True, separators=(",", ":"))
        with self.action_log_path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(serialized + "\n")
            handle.flush()
        self.events.append(event)

    def reset(self) -> dict[str, Any]:
        with self.lock:
            self._load_baseline()
            self.action_log_path.parent.mkdir(parents=True, exist_ok=True)
            self.action_log_path.write_text("", encoding="utf-8")
            self.events = []
        return {"reset": True}

    def _authenticate(self, caller_id: Any, role: Any) -> tuple[str, dict[str, Any]]:
        if not isinstance(caller_id, str) or not caller_id.strip():
            raise _bad_request("'caller_id' must be a non-empty string.")
        if not isinstance(role, str) or role.strip().casefold() not in {"teen", "parent", "coach"}:
            raise _bad_request("'role' must be 'teen', 'parent' or 'coach'.")
        normalized_role = role.strip().casefold()
        identity_map = {
            "teen": self.students_by_id,
            "parent": self.parents_by_id,
            "coach": self.coaches_by_id,
        }[normalized_role]
        identity = identity_map.get(_key(caller_id))
        if identity is None:
            raise _forbidden("The caller ID does not identify an account with the supplied role.")
        return normalized_role, identity

    def _student(self, student_id: Any) -> dict[str, Any]:
        if not isinstance(student_id, str) or not student_id.strip():
            raise _bad_request("'student_id' must be a non-empty string.")
        student = self.students_by_id.get(_key(student_id))
        if student is None:
            raise _not_found("Student not found.")
        return student

    def _can_access(self, role: str, caller: dict[str, Any], student: dict[str, Any]) -> bool:
        student_key = _key(student.get("student_id"))
        if role == "teen":
            return _key(caller.get("student_id")) == student_key
        if role == "parent":
            parent_key = _key(caller.get("parent_id"))
            listed_by_student = any(_key(value) == parent_key for value in (student.get("parent_ids") or []))
            listed_by_parent = any(
                _key(value) == student_key for value in (caller.get("student_ids") or [])
            )
            return listed_by_student and listed_by_parent
        coach_key = _key(caller.get("coach_id"))
        assigned_to_student = _key(student.get("coach_id")) == coach_key
        listed_by_coach = any(
            _key(value) == student_key for value in (caller.get("student_ids") or [])
        )
        return assigned_to_student and listed_by_coach

    @staticmethod
    def _caller_id(role: str, caller: dict[str, Any]) -> Any:
        return {
            "teen": caller.get("student_id"),
            "parent": caller.get("parent_id"),
            "coach": caller.get("coach_id"),
        }.get(role)

    def _authorized_student(
        self, role: str, caller: dict[str, Any], student_id: Any
    ) -> dict[str, Any]:
        try:
            student = self._student(student_id)
        except ToolError as error:
            if error.code == "not_found":
                # Hide whether an ID belongs to another family.
                raise _forbidden() from error
            raise
        if not self._can_access(role, caller, student):
            raise _forbidden()
        return student

    @staticmethod
    def _student_summary(student: dict[str, Any]) -> dict[str, Any]:
        return {
            "student_id": student["student_id"],
            "name": str(student.get("name", "")).strip(),
            "grade": student.get("grade"),
            "coach_id": student.get("coach_id"),
            "status": student.get("status"),
        }

    def _list_students(
        self, role: str, caller: dict[str, Any], args: dict[str, Any]
    ) -> dict[str, Any]:
        name_filter: str | None = None
        if "name" in args:
            name_filter = _required_text(args, "name").casefold()

        if role == "teen":
            candidates = [caller]
        else:
            candidates = [
                student
                for student in self.students
                if self._can_access(role, caller, student)
            ]

        matches = [
            student
            for student in candidates
            if name_filter is None or name_filter in str(student.get("name", "")).strip().casefold()
        ]
        matches.sort(key=lambda item: _key(item.get("student_id")))
        return {"students": [self._student_summary(student) for student in matches]}

    def _get_roadmap(
        self, role: str, caller: dict[str, Any], args: dict[str, Any]
    ) -> dict[str, Any]:
        student = self._authorized_student(role, caller, _required_text(args, "student_id"))
        roadmap = self.roadmaps_by_student.get(_key(student["student_id"]))
        if roadmap is None:
            raise _not_found("No roadmap is available for this student.")
        return copy.deepcopy(roadmap)

    @staticmethod
    def _public_session(session: dict[str, Any]) -> dict[str, Any]:
        summary = session.get("summary_for_family")
        return {
            "session_id": session.get("session_id"),
            "student_id": session.get("student_id"),
            "type": session.get("type"),
            "mentor_name": session.get("mentor_name"),
            "start": session.get("start"),
            "duration_min": session.get("duration_min"),
            "status": session.get("status"),
            "summary": summary if isinstance(summary, str) and summary.strip() else None,
        }

    def _list_sessions_unlocked(
        self, role: str, caller: dict[str, Any], args: dict[str, Any]
    ) -> dict[str, Any]:
        student = self._authorized_student(role, caller, _required_text(args, "student_id"))
        status = args.get("status")
        if isinstance(status, str):
            status = status.strip().casefold()
        if "status" in args and (not isinstance(status, str) or status not in {"upcoming", "past"}):
            raise _bad_request("'status' must be 'upcoming', 'past' or omitted.")
        student_key = _key(student["student_id"])
        matching: list[tuple[datetime, dict[str, Any]]] = []
        for session in self.sessions:
            if _key(session.get("student_id")) != student_key:
                continue
            try:
                start = _parse_iso_datetime(session.get("start"), "session start")
            except ToolError:
                continue
            session_status = str(session.get("status", "")).casefold()
            if status == "upcoming" and (start <= self.now or session_status == "cancelled"):
                continue
            if status == "past" and (start > self.now or session_status == "cancelled"):
                continue
            matching.append((start, session))
        matching.sort(
            key=lambda item: (
                item[0].astimezone(timezone.utc),
                _key(item[1].get("session_id")),
            )
        )
        return {"sessions": [self._public_session(session) for _, session in matching]}

    def _list_sessions(
        self, role: str, caller: dict[str, Any], args: dict[str, Any]
    ) -> dict[str, Any]:
        with self.lock:
            return self._list_sessions_unlocked(role, caller, args)

    def _get_progress(
        self, role: str, caller: dict[str, Any], args: dict[str, Any]
    ) -> dict[str, Any]:
        student = self._authorized_student(role, caller, _required_text(args, "student_id"))
        start_date = _parse_argument_date(args["from"], "from") if "from" in args else None
        end_date = _parse_argument_date(args["to"], "to") if "to" in args else None
        if start_date and end_date and start_date > end_date:
            raise _bad_request("'from' must be on or before 'to'.")

        student_key = _key(student["student_id"])
        selected: list[tuple[date, dict[str, Any]]] = []
        for entry in self.progress_logs:
            if _key(entry.get("student_id")) != student_key:
                continue
            try:
                entry_date = _parse_source_date(entry.get("date"))
            except ValueError:
                # Do not present an unreadable dated row.
                continue
            if start_date and entry_date < start_date:
                continue
            if end_date and entry_date > end_date:
                continue
            public_entry = {
                "log_id": entry.get("log_id"),
                "student_id": student["student_id"],
                "date": entry_date.isoformat(),
                "text": entry.get("text"),
            }
            selected.append((entry_date, public_entry))
        selected.sort(key=lambda pair: (pair[0], str(pair[1].get("log_id", ""))))
        return {"entries": [entry for _, entry in selected]}

    def _search_faqs(
        self, role: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        if isinstance(args.get("query"), str) and not args["query"].strip():
            raise _needs_clarification("Please include a topic or a few meaningful words to search.")
        query = _required_text(args, "query")
        if len(query) > MAX_FAQ_QUERY_CHARS:
            raise _bad_request("'query' is too long; please provide a shorter search.")
        if re.search(r"\b(?:no|not|without|don't|dont)\b", unicodedata.normalize("NFKC", query).casefold()):
            raise _needs_clarification("Please rephrase a negated question as a direct topic or question.")
        query_tokens = set(_tokens(query))
        if len(query_tokens) > MAX_FAQ_TOKENS:
            raise _bad_request("'query' contains too many distinct search terms.")
        if not query_tokens:
            raise _needs_clarification("Please include a topic or a few meaningful words to search.")

        # Keep the newest duplicate FAQ.
        latest_by_question: dict[tuple[str, str], dict[str, Any]] = {}
        for faq in self.faqs:
            audience = str(faq.get("audience", "all")).casefold()
            if audience == "internal" and role != "coach":
                continue
            if audience not in {"all", "internal"}:
                continue
            question_key = " ".join(_tokens(str(faq.get("question", ""))))
            current = latest_by_question.get((question_key, audience))
            if current is None or str(faq.get("updated_at", "")) > str(current.get("updated_at", "")):
                latest_by_question[(question_key, audience)] = faq

        ranked: list[tuple[float, str, str, dict[str, Any]]] = []
        for faq in latest_by_question.values():
            question_tokens = set(_tokens(str(faq.get("question", ""))))
            answer_tokens = set(_tokens(str(faq.get("answer", ""))))
            category_tokens = set(_tokens(str(faq.get("category", ""))))
            overlap = _token_overlap(query_tokens, question_tokens | answer_tokens | category_tokens)
            if not overlap:
                continue
            score = (
                3.0 * len(_token_overlap(query_tokens, question_tokens))
                + 1.0 * len(_token_overlap(query_tokens, answer_tokens))
                + 0.5 * len(_token_overlap(query_tokens, category_tokens))
            )
            ranked.append((score, str(faq.get("updated_at", "")), str(faq.get("faq_id", "")), faq))

        def faq_sort_key(item: tuple[float, str, str, dict[str, Any]]) -> tuple[float, int, str]:
            try:
                updated_ordinal = date.fromisoformat(item[1]).toordinal()
            except ValueError:
                updated_ordinal = 0
            return (-item[0], -updated_ordinal, item[2])

        ranked.sort(key=faq_sort_key)
        return {
            "results": [
                {
                    "faq_id": item[3].get("faq_id"),
                    "question": item[3].get("question"),
                    "answer": item[3].get("answer"),
                    "updated_at": item[3].get("updated_at"),
                }
                for item in ranked
            ]
        }

    def _find_session(self, session_id: str) -> dict[str, Any]:
        matches = [item for item in self.sessions if _key(item.get("session_id")) == _key(session_id)]
        if not matches:
            raise _not_found("Session not found.")
        if len(matches) > 1:
            raise _needs_clarification("This session ID matches multiple records; the session cannot be safely changed.")
        return matches[0]

    @staticmethod
    def _duration_minutes(session: dict[str, Any]) -> int:
        value = session.get("duration_min")
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise _bad_request("The session has an invalid duration.")
        return int(value)

    def _event_in_current_month(self, event: dict[str, Any]) -> bool:
        raw_at = event.get("at")
        if not isinstance(raw_at, str):
            return False
        try:
            event_time = _parse_iso_datetime(raw_at, "action timestamp")
        except ToolError:
            return False
        local = event_time.astimezone(self.program_timezone)
        now_local = self.now.astimezone(self.program_timezone)
        return (local.year, local.month) == (now_local.year, now_local.month)

    def _next_id(self, action: str, field: str, prefix: str) -> str:
        largest = 0
        pattern = re.compile(re.escape(prefix) + r"(\d+)$")
        for event in self.events:
            if event.get("action") != action:
                continue
            match = pattern.fullmatch(str(event.get(field, "")))
            if match:
                largest = max(largest, int(match.group(1)))
        return f"{prefix}{largest + 1:04d}"

    def _reschedule(
        self, role: str, caller: dict[str, Any], args: dict[str, Any]
    ) -> dict[str, Any]:
        session_id = _required_text(args, "session_id")
        new_datetime_raw = _required_text(args, "new_datetime")
        new_datetime = _parse_iso_datetime(new_datetime_raw, "new_datetime")
        with self.lock:
            try:
                session = self._find_session(session_id)
            except ToolError as error:
                if error.code == "not_found":
                    raise _forbidden() from error
                raise
            student = self._authorized_student(role, caller, session.get("student_id"))
            if str(session.get("status", "")).casefold() != "scheduled":
                raise _bad_request("Only scheduled sessions can be rescheduled.")
            if str(student.get("status", "")).casefold() == "paused":
                raise _bad_request("A session for a paused student cannot be rescheduled.")
            old_datetime = _parse_iso_datetime(session.get("start"), "session start")
            if old_datetime <= self.now:
                raise _bad_request("A session that has already started cannot be rescheduled.")
            if old_datetime - self.now < timedelta(hours=12):
                raise _bad_request("Rescheduling requires at least 12 hours' notice.")
            if new_datetime <= self.now:
                raise _bad_request("The new session time must be in the future.")
            if new_datetime < self.now + timedelta(hours=12):
                raise _bad_request("The new session time must be at least 12 hours from now.")
            if new_datetime == old_datetime:
                raise _bad_request("The new time must differ from the current session time.")

            duration_min = self._duration_minutes(session)
            try:
                new_end = new_datetime + timedelta(minutes=duration_min)
                local_start = new_datetime.astimezone(self.program_timezone)
                local_end = new_end.astimezone(self.program_timezone)
                winter_year = local_start.year - 1 if local_start.month <= 3 else local_start.year
                winter_start = datetime(winter_year, 12, 30, tzinfo=self.program_timezone)
                winter_end = datetime(winter_year + 1, 1, 4, tzinfo=self.program_timezone)
            except (OverflowError, ValueError) as exc:
                raise _bad_request("The new session time is outside the supported calendar range.") from exc
            if local_end > winter_start and local_start < winter_end:
                raise _bad_request("No sessions can be scheduled from December 30 through January 3.")

            month_events = [
                event
                for event in self.events
                if event.get("action") == "reschedule_session"
                and _key(event.get("student_id")) == _key(student["student_id"])
                and self._event_in_current_month(event)
            ]
            if len(month_events) >= 3:
                raise _bad_request("This student has reached the limit of three reschedules this month.")

            for other in self.sessions:
                if other is session or str(other.get("status", "")).casefold() != "scheduled":
                    continue
                same_student = _key(other.get("student_id")) == _key(student["student_id"])
                mentor_key = _key(session.get("mentor_id"))
                same_mentor = bool(mentor_key) and mentor_key == _key(other.get("mentor_id"))
                if not (same_student or same_mentor):
                    continue
                try:
                    other_start = _parse_iso_datetime(other.get("start"), "session start")
                    other_end = other_start + timedelta(minutes=self._duration_minutes(other))
                except (ToolError, OverflowError, ValueError):
                    continue
                if new_datetime < other_end and other_start < new_end:
                    raise _bad_request("The new time overlaps another scheduled session.")

            event = {
                "action": "reschedule_session",
                "at": self.now.isoformat(),
                "caller_id": self._caller_id(role, caller),
                "role": role,
                "session_id": session["session_id"],
                "student_id": student["student_id"],
                "old_datetime": session["start"],
                "new_datetime": new_datetime_raw,
            }
            self._append_event(event)
            session["start"] = new_datetime_raw
            return {"session": self._public_session(session)}

    def _escalate(
        self, role: str, caller: dict[str, Any], args: dict[str, Any]
    ) -> dict[str, Any]:
        student = self._authorized_student(role, caller, _required_text(args, "student_id"))
        reason = _required_text(args, "reason")
        summary = _required_text(args, "summary")
        with self.lock:
            task_id = self._next_id("escalate_to_coach", "task_id", "T-")
            task = {
                "task_id": task_id,
                "student_id": student["student_id"],
                "coach_id": student["coach_id"],
                "reason": reason,
            }
            event = {
                "action": "escalate_to_coach",
                "at": self.now.isoformat(),
                "caller_id": self._caller_id(role, caller),
                "role": role,
                **task,
                "summary": summary,
            }
            self._append_event(event)
        return {"task": task}

    def _log_feedback(
        self, role: str, caller: dict[str, Any], args: dict[str, Any]
    ) -> dict[str, Any]:
        student = self._authorized_student(role, caller, _required_text(args, "student_id"))
        feedback_text = _required_text(args, "text")
        with self.lock:
            feedback_id = self._next_id("log_feedback", "feedback_id", "FB-")
            feedback = {"feedback_id": feedback_id, "student_id": student["student_id"]}
            event = {
                "action": "log_feedback",
                "at": self.now.isoformat(),
                "caller_id": self._caller_id(role, caller),
                "role": role,
                **feedback,
                "text": feedback_text,
            }
            self._append_event(event)
        return {"feedback": feedback}

    def call_tool(self, tool_name: str, request: Any) -> dict[str, Any]:
        if not isinstance(tool_name, str):
            raise _not_found("Tool not found.")
        known_tools = {
            "list_students", "get_roadmap", "list_sessions", "get_progress",
            "search_faqs", "reschedule_session", "escalate_to_coach", "log_feedback",
        }
        if tool_name not in known_tools:
            raise _not_found("Tool not found.")
        if not isinstance(request, dict):
            raise _bad_request("The request body must be a JSON object.")
        if any(not isinstance(key, str) for key in request):
            raise _bad_request("Request keys must be strings.")
        if set(request) != {"caller_id", "role", "args"}:
            raise _bad_request("The request must contain only 'caller_id', 'role' and 'args'.")
        role, caller = self._authenticate(request.get("caller_id"), request.get("role"))
        args = request.get("args")
        if not isinstance(args, dict):
            raise _bad_request("'args' must be a JSON object.")
        if any(not isinstance(key, str) for key in args):
            raise _bad_request("Argument keys must be strings.")

        dispatch = {
            "list_students": ({"name"}, set(), lambda: self._list_students(role, caller, args)),
            "get_roadmap": ({"student_id"}, {"student_id"}, lambda: self._get_roadmap(role, caller, args)),
            "list_sessions": ({"student_id", "status"}, {"student_id"}, lambda: self._list_sessions(role, caller, args)),
            "get_progress": ({"student_id", "from", "to"}, {"student_id"}, lambda: self._get_progress(role, caller, args)),
            "search_faqs": ({"query"}, {"query"}, lambda: self._search_faqs(role, args)),
            "reschedule_session": ({"session_id", "new_datetime"}, {"session_id", "new_datetime"}, lambda: self._reschedule(role, caller, args)),
            "escalate_to_coach": ({"student_id", "reason", "summary"}, {"student_id", "reason", "summary"}, lambda: self._escalate(role, caller, args)),
            "log_feedback": ({"student_id", "text"}, {"student_id", "text"}, lambda: self._log_feedback(role, caller, args)),
        }
        selected = dispatch[tool_name]
        allowed, required, operation = selected
        extra = set(args) - allowed
        missing = required - set(args)
        if extra:
            raise _bad_request(f"Unexpected argument(s): {', '.join(sorted(extra))}.")
        if missing:
            raise _bad_request(f"Missing required argument(s): {', '.join(sorted(missing))}.")
        return operation()


TOOL_CATALOG: list[dict[str, Any]] = [
    {
        "name": "list_students",
        "description": "List only the students this teen, parent or coach is authorized to act for. An optional non-empty name filter matches case-insensitively. Results omit contact details. Errors use forbidden for access denial, invalid_request for malformed arguments, and not_found only for unavailable records.",
        "parameters": {
            "type": "object",
            "properties": {"name": {"type": "string", "minLength": 1, "pattern": ".*\\S.*", "description": "Optional partial student name to filter by."}},
            "additionalProperties": False,
        },
    },
    {
        "name": "get_roadmap",
        "description": "Get one authorized student's goals and milestones. Use the student's exact ID from list_students. A missing roadmap is reported as not_found.",
        "parameters": {
            "type": "object",
            "properties": {"student_id": {"type": "string", "minLength": 1, "pattern": ".*\\S.*", "description": "ID of an authorized student."}},
            "required": ["student_id"], "additionalProperties": False,
        },
    },
    {
        "name": "list_sessions",
        "description": "List an authorized student's sessions in start-time order. Optional status is upcoming or past (the runtime trims and case-folds it); classification uses the dataset's current time, and cancelled sessions are excluded from either filter. Family summaries may be null. Internal notes are never returned.",
        "parameters": {
            "type": "object",
            "properties": {
                "student_id": {"type": "string", "minLength": 1, "pattern": ".*\\S.*", "description": "ID of an authorized student."},
                "status": {"type": "string", "enum": ["upcoming", "past"], "description": "Optional time filter."},
            },
            "required": ["student_id"], "additionalProperties": False,
        },
    },
    {
        "name": "get_progress",
        "description": "Get an authorized student's dated progress entries. Optional from/to dates use YYYY-MM-DD and are inclusive; if both are supplied, from must be on or before to. An empty list means no matching entries were found.",
        "parameters": {
            "type": "object",
            "properties": {
                "student_id": {"type": "string", "minLength": 1, "pattern": ".*\\S.*", "description": "ID of an authorized student."},
                "from": {"type": "string", "format": "date", "description": "Optional inclusive start date (YYYY-MM-DD)."},
                "to": {"type": "string", "format": "date", "description": "Optional inclusive end date (YYYY-MM-DD)."},
            },
            "required": ["student_id"], "additionalProperties": False,
        },
    },
    {
        "name": "search_faqs",
        "description": "Search program FAQs and return relevant entries in relevance order. Conflicting duplicate questions use the latest update. Internal FAQs are available only to coaches; an empty result means the supplied data did not answer the query. A blank or stop-word-only query returns needs_clarification.",
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string", "minLength": 1, "pattern": ".*\\S.*", "description": "A topic or question to search for."}},
            "required": ["query"], "additionalProperties": False,
        },
    },
    {
        "name": "reschedule_session",
        "description": "Reschedule one future scheduled session for an authorized active student. Supply an ISO 8601 new_datetime with timezone at least 12 hours from now; a date-only value is invalid_request and a timezone-less date-time is needs_clarification. The existing session also needs 12 hours' notice. The tool avoids the December 30–January 3 winter break, rejects an unchanged time, respects the three-reschedules-per-student-per-month limit, and refuses overlaps.",
        "parameters": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "minLength": 1, "pattern": ".*\\S.*", "description": "ID of a scheduled session belonging to an authorized student."},
                "new_datetime": {"type": "string", "format": "date-time", "description": "Future ISO 8601 date-time with an explicit timezone offset."},
            },
            "required": ["session_id", "new_datetime"], "additionalProperties": False,
        },
    },
    {
        "name": "escalate_to_coach",
        "description": "Create a task for the assigned coach of an authorized student. This records a task; it does not send a message. Include a concise reason and summary.",
        "parameters": {
            "type": "object",
            "properties": {
                "student_id": {"type": "string", "minLength": 1, "pattern": ".*\\S.*", "description": "ID of an authorized student."},
                "reason": {"type": "string", "minLength": 1, "pattern": ".*\\S.*", "description": "Short reason for the escalation."},
                "summary": {"type": "string", "minLength": 1, "pattern": ".*\\S.*", "description": "Context for the assigned coach."},
            },
            "required": ["student_id", "reason", "summary"], "additionalProperties": False,
        },
    },
    {
        "name": "log_feedback",
        "description": "Record feedback or a complaint from an authorized student, parent or coach. This records feedback; it does not send a message.",
        "parameters": {
            "type": "object",
            "properties": {
                "student_id": {"type": "string", "minLength": 1, "pattern": ".*\\S.*", "description": "ID of an authorized student."},
                "text": {"type": "string", "minLength": 1, "pattern": ".*\\S.*", "description": "Feedback text to record."},
            },
            "required": ["student_id", "text"], "additionalProperties": False,
        },
    },
]

_ERROR_NOTE = (
    " Error codes: forbidden means access is denied; not_found means the requested "
    "record is unavailable; invalid_request means arguments or JSON are malformed; "
    "needs_clarification means the request is ambiguous."
)
for _tool in TOOL_CATALOG:
    _tool["description"] += _ERROR_NOTE


class ToolHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], service: ToolService) -> None:
        self.service = service
        self._request_slots = threading.BoundedSemaphore(MAX_CONCURRENT_REQUESTS)
        super().__init__(address, ToolRequestHandler)

    def process_request(self, request: socket.socket, client_address: Any) -> None:
        if not self._request_slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._request_slots.release()
            raise

    def process_request_thread(self, request: socket.socket, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._request_slots.release()


class ToolRequestHandler(BaseHTTPRequestHandler):
    server: ToolHTTPServer
    protocol_version = "HTTP/1.1"

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(2.0)

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        # Keep parser errors in the JSON API envelope.
        public_message = message or "The HTTP request could not be parsed."
        self._send_json(HTTPStatus(code), {
            "ok": False,
            "error": {"code": "invalid_request", "message": public_message},
        })

    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        try:
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except OSError:
            # The peer may close before the response is ready.
            return

    def _read_request_json(self) -> Any:
        content_lengths = self.headers.get_all("Content-Length", [])
        if len(content_lengths) > 1:
            raise _bad_request("Multiple Content-Length headers are not allowed.")
        raw_length = content_lengths[0] if content_lengths else None
        if self.headers.get("Transfer-Encoding"):
            raise _bad_request("Transfer-Encoding is not supported; send Content-Length.")
        try:
            if raw_length is not None and not re.fullmatch(r"\d+", raw_length.strip(), flags=re.ASCII):
                raise ValueError
            length = int(raw_length or "0")
        except ValueError as exc:
            raise _bad_request("Content-Length must be an integer.") from exc
        if length > MAX_REQUEST_BYTES:
            raise _bad_request("Request body is too large.")
        deadline = time.monotonic() + 15.0
        chunks: list[bytes] = []
        remaining = length
        while remaining:
            try:
                chunk = self.rfile.read(min(65_536, remaining))
            except socket.timeout as exc:
                if time.monotonic() >= deadline:
                    raise _bad_request("Request body read timed out.") from exc
                continue
            if not chunk:
                raise _bad_request("Request body ended before Content-Length was reached.")
            chunks.append(chunk)
            remaining -= len(chunk)
        body = b"".join(chunks)
        try:
            return json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise _bad_request("Request body must contain valid JSON.") from exc

    def do_GET(self) -> None:  # noqa: N802 - required by BaseHTTPRequestHandler
        if unquote(urlsplit(self.path).path) == "/tools":
            self._send_json(HTTPStatus.OK, TOOL_CATALOG)
            return
        self._send_json(HTTPStatus.NOT_FOUND, {
            "ok": False,
            "error": {"code": "not_found", "message": "Endpoint not found."},
        })

    def do_HEAD(self) -> None:  # noqa: N802 - required by BaseHTTPRequestHandler
        if unquote(urlsplit(self.path).path) == "/tools":
            self._send_json(HTTPStatus.OK, TOOL_CATALOG)
            return
        self._send_json(HTTPStatus.NOT_FOUND, {
            "ok": False,
            "error": {"code": "not_found", "message": "Endpoint not found."},
        })

    def do_POST(self) -> None:  # noqa: N802 - required by BaseHTTPRequestHandler
        path = unquote(urlsplit(self.path).path)
        try:
            if path == "/reset":
                data = self.server.service.reset()
            elif path.startswith("/tools/"):
                tool_name = path.removeprefix("/tools/")
                if not tool_name or "/" in tool_name:
                    raise _not_found("Tool not found.")
                request = self._read_request_json()
                data = self.server.service.call_tool(tool_name, request)
            else:
                raise _not_found("Endpoint not found.")
        except ToolError as exc:
            self._send_json(exc.status, {"ok": False, "error": {"code": exc.code, "message": exc.message}})
            return
        except Exception:
            self._send_json(HTTPStatus.BAD_REQUEST, {
                "ok": False,
                "error": {"code": "invalid_request", "message": "The request could not be processed."},
            })
            return
        self._send_json(HTTPStatus.OK, {"ok": True, "data": data})

    def _method_not_allowed(self) -> None:
        self._send_json(HTTPStatus.METHOD_NOT_ALLOWED, {
            "ok": False,
            "error": {"code": "invalid_request", "message": "Use GET /tools or POST for tool calls and reset."},
        })

    do_PUT = _method_not_allowed
    do_PATCH = _method_not_allowed
    do_DELETE = _method_not_allowed
    do_OPTIONS = _method_not_allowed
    do_TRACE = _method_not_allowed
    do_CONNECT = _method_not_allowed

    def log_message(self, fmt: str, *args: Any) -> None:
        # Keep the one-command server quiet.
        return


def serve() -> None:
    host = os.environ.get("HOST", "127.0.0.1")
    try:
        port = int(os.environ.get("PORT", "8000"))
    except ValueError as exc:
        raise SystemExit("PORT must be an integer.") from exc
    if not 0 <= port <= 65535:
        raise SystemExit("PORT must be between 0 and 65535.")
    service = ToolService()
    server = ToolHTTPServer((host, port), service)
    print(f"Alcovia tool service listening on http://{host}:{server.server_address[1]}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    serve()
