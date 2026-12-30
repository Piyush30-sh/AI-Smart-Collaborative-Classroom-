"""MongoDB ObjectId conversion, document serialization, and index setup helpers."""

from __future__ import annotations

from typing import Any, Iterable, Mapping, Optional
from bson import ObjectId
from pymongo import ASCENDING, DESCENDING


def is_valid_object_id(value: Any) -> bool:
    """Return True if value is an ObjectId or a valid 24-char hex ObjectId string."""
    if isinstance(value, ObjectId):
        return True
    if isinstance(value, str):
        return ObjectId.is_valid(value.strip())
    return False


def to_object_id(value: Any) -> Optional[ObjectId]:
    """Safely convert a string or ObjectId to ObjectId, returning None if invalid."""
    if isinstance(value, ObjectId):
        return value
    if isinstance(value, str):
        cleaned = value.strip()
        if ObjectId.is_valid(cleaned):
            return ObjectId(cleaned)
    return None


def _serialize_value(value: Any) -> Any:
    """Recursively convert ObjectIds inside nested structures to strings."""
    if isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, list):
        return [_serialize_value(item) for item in value]
    if isinstance(value, dict):
        return serialize_doc(value)
    return value


def serialize_doc(
    doc: Optional[Mapping[str, Any]],
    include_underscore_id: bool = False,
) -> Optional[dict[str, Any]]:
    """Convert a MongoDB document into a JSON/template-safe dict with string `id`."""
    if doc is None:
        return None

    result: dict[str, Any] = {}
    for key, value in doc.items():
        if key == "_id":
            result["id"] = str(value)
            if include_underscore_id:
                result["_id"] = str(value)
            continue
        result[key] = _serialize_value(value)

    return result


def serialize_list(
    docs: Iterable[Mapping[str, Any]],
    include_underscore_id: bool = False,
) -> list[dict[str, Any]]:
    """Convert an iterable/cursor of MongoDB documents into serialized dicts."""
    return [
        serialized
        for doc in docs
        if (serialized := serialize_doc(doc, include_underscore_id=include_underscore_id)) is not None
    ]


def ensure_mongo_indexes(db: Any) -> None:
    """Idempotently create required unique and query indexes on all MongoDB collections."""
    # Users & Auth
    db.users.create_index([("email", ASCENDING)], unique=True)
    db.password_resets.create_index([("token", ASCENDING)], unique=True)
    db.password_resets.create_index([("user_id", ASCENDING)])
    db.password_resets.create_index([("expires_at", ASCENDING)])

    # Planner & Productivity
    db.subjects.create_index([("user_id", ASCENDING)])
    db.tasks.create_index([("user_id", ASCENDING), ("deadline", ASCENDING)])
    db.tasks.create_index([("created_at", DESCENDING)])
    db.study_sessions.create_index([("user_id", ASCENDING), ("date", DESCENDING)])
    db.schedules.create_index([("user_id", ASCENDING), ("date", ASCENDING)])
    db.quiz_attempts.create_index([("user_id", ASCENDING), ("created_at", DESCENDING)])
    db.user_activities.create_index([("user_id", ASCENDING), ("activity_date", DESCENDING)])
    db.user_activities.create_index([("activity_type", ASCENDING)])

    # Classrooms & Collaboration
    db.classrooms.create_index([("class_code", ASCENDING)], unique=True)
    db.classrooms.create_index([("faculty_id", ASCENDING)])
    db.classrooms.create_index([("created_at", DESCENDING)])

    db.classroom_members.create_index(
        [("classroom_id", ASCENDING), ("student_id", ASCENDING)],
        unique=True,
    )
    db.classroom_members.create_index([("student_id", ASCENDING)])

    db.classroom_assignments.create_index([("classroom_id", ASCENDING)])
    db.classroom_assignments.create_index([("student_id", ASCENDING)])
    db.classroom_assignments.create_index([("faculty_id", ASCENDING)])
    db.classroom_assignments.create_index([("created_at", DESCENDING)])

    db.classroom_messages.create_index([("classroom_id", ASCENDING), ("created_at", ASCENDING)])
    db.classroom_messages.create_index([("classroom_id", ASCENDING), ("student_id", ASCENDING)])

    db.classroom_resources.create_index([("classroom_id", ASCENDING), ("created_at", DESCENDING)])

    db.classroom_submissions.create_index([("assignment_id", ASCENDING)])
    db.classroom_submissions.create_index([("classroom_id", ASCENDING)])
    db.classroom_submissions.create_index([("student_id", ASCENDING)])

    db.resource_views.create_index(
        [("resource_id", ASCENDING), ("student_id", ASCENDING)],
        unique=True,
    )
    db.resource_views.create_index([("classroom_id", ASCENDING), ("student_id", ASCENDING)])

    # Notifications & Notes
    db.notification_reads.create_index(
        [("user_id", ASCENDING), ("notif_id", ASCENDING)],
        unique=True,
    )
    db.notifications.create_index(
        [("user_id", ASCENDING), ("is_read", ASCENDING), ("created_at", DESCENDING)]
    )

    db.revision_notes.create_index([("subject_name", ASCENDING)])
    db.revision_notes.create_index([("uploader_role", ASCENDING)])
    db.revision_notes.create_index([("classroom_id", ASCENDING)])
    db.revision_notes.create_index([("created_at", DESCENDING)])

    # Quizzes
    db.quizzes.create_index([("faculty_id", ASCENDING)])
    db.quizzes.create_index([("classroom_id", ASCENDING)])
    db.quizzes.create_index([("status", ASCENDING)])
    db.quiz_submissions.create_index([("quiz_id", ASCENDING)])
    db.quiz_submissions.create_index([("student_id", ASCENDING)])
    db.quiz_submissions.create_index([("classroom_id", ASCENDING)])

    # Tests & Proctoring
    db.tests.create_index([("faculty_id", ASCENDING)])
    db.tests.create_index([("classroom_id", ASCENDING)])
    db.tests.create_index([("created_at", DESCENDING)])

    db.test_questions.create_index([("test_id", ASCENDING), ("question_order", ASCENDING)])

    db.test_assignments.create_index(
        [("test_id", ASCENDING), ("student_id", ASCENDING)],
        unique=True,
    )
    db.test_assignments.create_index([("student_id", ASCENDING)])
    db.test_assignments.create_index([("classroom_id", ASCENDING)])

    db.test_attempts.create_index(
        [("test_id", ASCENDING), ("student_id", ASCENDING)],
        unique=True,
    )
    db.test_attempts.create_index([("test_id", ASCENDING)])
    db.test_attempts.create_index([("student_id", ASCENDING)])

    db.test_answers.create_index(
        [("attempt_id", ASCENDING), ("question_id", ASCENDING)],
        unique=True,
    )
    db.test_answers.create_index([("test_id", ASCENDING)])
    db.test_answers.create_index([("student_id", ASCENDING)])

    db.test_violations.create_index([("attempt_id", ASCENDING)])
    db.test_violations.create_index([("test_id", ASCENDING)])
    db.test_violations.create_index([("student_id", ASCENDING)])

    # V-Class
    db.vclass_sessions.create_index([("room_name", ASCENDING)], unique=True)
    db.vclass_sessions.create_index([("classroom_id", ASCENDING)])
    db.vclass_sessions.create_index([("faculty_id", ASCENDING)])
    db.vclass_sessions.create_index([("is_live", ASCENDING)])

    db.vclass_attendance.create_index(
        [("session_id", ASCENDING), ("student_id", ASCENDING)],
        unique=True,
    )
    db.vclass_attendance.create_index([("student_id", ASCENDING)])

    db.vclass_warnings.create_index([("session_id", ASCENDING)])
    db.vclass_warnings.create_index([("student_id", ASCENDING)])
