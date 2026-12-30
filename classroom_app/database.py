"""SQLite connection helpers, schema initialization, and incremental migrations."""

import sqlite3
from classroom_app.config import resolve_database_path


def get_db() -> sqlite3.Connection:
    """Open a database connection with sqlite3.Row enabled."""
    conn = sqlite3.connect(resolve_database_path())
    conn.row_factory = sqlite3.Row
    return conn


def safe_get(row, key, default=None):
    """Safely read a key from a dict-like object or sqlite3.Row."""
    if row is None:
        return default
    try:
        return row.get(key, default)
    except Exception:
        try:
            return row[key]
        except Exception:
            return default


def ensure_password_resets_table() -> None:
    """Create the password_resets table if it does not already exist."""
    conn = get_db()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS password_resets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            token TEXT NOT NULL UNIQUE,
            expires_at DATETIME NOT NULL,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        );
    """)
    conn.commit()
    conn.close()


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    """Add a column to an existing table if it is missing."""
    cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
    if cols and column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def init_db() -> None:
    """Create all tables and indexes, and apply backward-compatible column migrations."""
    ensure_password_resets_table()
    conn = get_db()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            name       TEXT    NOT NULL,
            email      TEXT    UNIQUE NOT NULL,
            password   TEXT    NOT NULL,
            user_type  TEXT    NOT NULL DEFAULT 'student',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS subjects (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id        INTEGER NOT NULL,
            subject_name   TEXT    NOT NULL,
            difficulty     TEXT    NOT NULL,
            exam_date      DATE    NOT NULL,
            required_hours REAL    NOT NULL,
            daily_hours    REAL    NOT NULL,
            FOREIGN KEY (user_id) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS tasks (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id    INTEGER NOT NULL,
            task_name  TEXT    NOT NULL,
            subject    TEXT    NOT NULL,
            deadline   DATE    NOT NULL,
            status     TEXT    DEFAULT 'Pending',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS study_sessions (
            id      INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            subject TEXT    NOT NULL,
            hours   REAL    NOT NULL,
            date    DATE    NOT NULL,
            FOREIGN KEY (user_id) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS schedules (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id     INTEGER NOT NULL,
            date        DATE    NOT NULL,
            subject     TEXT    NOT NULL,
            study_hours REAL    NOT NULL,
            scheduled_time TEXT,
            completed   INTEGER DEFAULT 0,
            FOREIGN KEY (user_id) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS quiz_attempts (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id         INTEGER NOT NULL,
            source_name     TEXT    DEFAULT '',
            total_questions INTEGER NOT NULL,
            correct_answers INTEGER NOT NULL,
            score           INTEGER NOT NULL,
            quiz_data       TEXT    NOT NULL,
            quiz_results    TEXT    NOT NULL,
            created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS classrooms (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            faculty_id  INTEGER NOT NULL,
            class_name  TEXT    NOT NULL,
            class_code  TEXT    NOT NULL UNIQUE,
            created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (faculty_id) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS classroom_members (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            classroom_id  INTEGER NOT NULL,
            student_id    INTEGER NOT NULL,
            joined_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(classroom_id, student_id),
            FOREIGN KEY (classroom_id) REFERENCES classrooms(id),
            FOREIGN KEY (student_id) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS classroom_assignments (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            classroom_id    INTEGER NOT NULL,
            faculty_id      INTEGER NOT NULL,
            student_id      INTEGER NOT NULL,
            task_name       TEXT    NOT NULL,
            subject         TEXT    NOT NULL,
            deadline        DATE    NOT NULL,
            instructions    TEXT    DEFAULT '',
            status          TEXT    DEFAULT 'Assigned',
            borrowed        INTEGER DEFAULT 0,
            started         INTEGER DEFAULT 0,
            borrowed_task_id INTEGER DEFAULT NULL,
            attachment_path TEXT DEFAULT '',
            attachment_name TEXT DEFAULT '',
            attachment_mime TEXT DEFAULT '',
            created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (classroom_id) REFERENCES classrooms(id),
            FOREIGN KEY (faculty_id) REFERENCES users(id),
            FOREIGN KEY (student_id) REFERENCES users(id),
            FOREIGN KEY (borrowed_task_id) REFERENCES tasks(id)
        );

        CREATE TABLE IF NOT EXISTS classroom_messages (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            classroom_id  INTEGER NOT NULL,
            faculty_id    INTEGER NOT NULL,
            student_id    INTEGER NOT NULL,
            sender_id     INTEGER NOT NULL,
            message       TEXT    NOT NULL,
            read_by_faculty INTEGER DEFAULT 0,
            read_by_student INTEGER DEFAULT 0,
            attachment_path TEXT DEFAULT '',
            attachment_name TEXT DEFAULT '',
            attachment_mime TEXT DEFAULT '',
            created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (classroom_id) REFERENCES classrooms(id),
            FOREIGN KEY (faculty_id) REFERENCES users(id),
            FOREIGN KEY (student_id) REFERENCES users(id),
            FOREIGN KEY (sender_id) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS classroom_resources (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            classroom_id  INTEGER NOT NULL,
            uploader_id   INTEGER NOT NULL,
            title         TEXT    NOT NULL,
            description   TEXT    DEFAULT '',
            resource_type TEXT    DEFAULT 'file',
            file_path     TEXT    DEFAULT '',
            file_name     TEXT    DEFAULT '',
            file_size     INTEGER DEFAULT 0,
            file_mime     TEXT    DEFAULT '',
            external_url  TEXT    DEFAULT '',
            created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (classroom_id) REFERENCES classrooms(id),
            FOREIGN KEY (uploader_id) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS classroom_submissions (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            assignment_id   INTEGER NOT NULL,
            classroom_id    INTEGER NOT NULL,
            student_id      INTEGER NOT NULL,
            submission_text TEXT    DEFAULT '',
            file_path       TEXT    DEFAULT '',
            file_name       TEXT    DEFAULT '',
            file_size       INTEGER DEFAULT 0,
            file_mime       TEXT    DEFAULT '',
            submitted_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            status          TEXT    DEFAULT 'Submitted',
            grade           TEXT    DEFAULT '',
            feedback        TEXT    DEFAULT '',
            graded_at       TIMESTAMP NULL,
            FOREIGN KEY (assignment_id) REFERENCES classroom_assignments(id) ON DELETE CASCADE,
            FOREIGN KEY (classroom_id) REFERENCES classrooms(id) ON DELETE CASCADE,
            FOREIGN KEY (student_id) REFERENCES users(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS notification_reads (
            user_id     INTEGER NOT NULL,
            notif_id    TEXT NOT NULL,
            read_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (user_id, notif_id),
            FOREIGN KEY (user_id) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS revision_notes (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            uploader_id     INTEGER NOT NULL,
            uploader_role   TEXT    NOT NULL DEFAULT 'student',
            subject_name    TEXT    NOT NULL,
            title           TEXT    NOT NULL,
            description     TEXT    DEFAULT '',
            content_type    TEXT    NOT NULL DEFAULT 'file',
            note_content    TEXT    DEFAULT '',
            note_type       TEXT    DEFAULT 'Lecture Notes',
            file_path       TEXT    DEFAULT '',
            file_name       TEXT    DEFAULT '',
            file_size       INTEGER DEFAULT 0,
            file_mime       TEXT    DEFAULT '',
            classroom_id    INTEGER DEFAULT NULL,
            downloads_count INTEGER DEFAULT 0,
            created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (uploader_id) REFERENCES users(id),
            FOREIGN KEY (classroom_id) REFERENCES classrooms(id) ON DELETE SET NULL
        );

        CREATE TABLE IF NOT EXISTS quizzes (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            faculty_id       INTEGER NOT NULL,
            classroom_id     INTEGER DEFAULT NULL,
            title            TEXT    NOT NULL,
            subject          TEXT    DEFAULT '',
            description      TEXT    DEFAULT '',
            duration_minutes INTEGER DEFAULT 0,
            status           TEXT    DEFAULT 'draft',
            quiz_data        TEXT    NOT NULL,
            started_at       TIMESTAMP DEFAULT NULL,
            created_at       TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (faculty_id) REFERENCES users(id),
            FOREIGN KEY (classroom_id) REFERENCES classrooms(id) ON DELETE SET NULL
        );

        CREATE TABLE IF NOT EXISTS quiz_submissions (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            quiz_id         INTEGER NOT NULL,
            student_id      INTEGER NOT NULL,
            student_name    TEXT    NOT NULL,
            student_email   TEXT    DEFAULT '',
            classroom_id    INTEGER DEFAULT NULL,
            score           INTEGER NOT NULL,
            correct_answers INTEGER NOT NULL,
            total_questions INTEGER NOT NULL,
            answers_json    TEXT    NOT NULL,
            results_json    TEXT    NOT NULL,
            submitted_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (quiz_id) REFERENCES quizzes(id) ON DELETE CASCADE,
            FOREIGN KEY (student_id) REFERENCES users(id) ON DELETE CASCADE,
            FOREIGN KEY (classroom_id) REFERENCES classrooms(id) ON DELETE SET NULL
        );

        CREATE INDEX IF NOT EXISTS idx_revnotes_subject ON revision_notes(subject_name);
        CREATE INDEX IF NOT EXISTS idx_revnotes_role ON revision_notes(uploader_role);
        CREATE INDEX IF NOT EXISTS idx_quizzes_faculty ON quizzes(faculty_id);
        CREATE INDEX IF NOT EXISTS idx_quizzes_class ON quizzes(classroom_id);
        CREATE INDEX IF NOT EXISTS idx_quizzes_status ON quizzes(status);
        CREATE INDEX IF NOT EXISTS idx_quiz_subs_quiz ON quiz_submissions(quiz_id);
        CREATE INDEX IF NOT EXISTS idx_quiz_subs_student ON quiz_submissions(student_id);

        CREATE TABLE IF NOT EXISTS tests (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            faculty_id          INTEGER NOT NULL,
            classroom_id        INTEGER DEFAULT NULL,
            title               TEXT    NOT NULL,
            subject             TEXT    DEFAULT '',
            description         TEXT    DEFAULT '',
            instructions        TEXT    DEFAULT '',
            duration_minutes    INTEGER NOT NULL DEFAULT 30,
            total_marks         REAL    NOT NULL DEFAULT 0,
            start_date          TEXT    DEFAULT '',
            deadline            TEXT    DEFAULT '',
            assignment_scope    TEXT    NOT NULL DEFAULT 'classroom',
            proctoring_enabled  INTEGER NOT NULL DEFAULT 1,
            require_camera      INTEGER NOT NULL DEFAULT 1,
            require_fullscreen  INTEGER NOT NULL DEFAULT 1,
            max_warnings        INTEGER NOT NULL DEFAULT 5,
            results_published   INTEGER NOT NULL DEFAULT 0,
            manual_status       TEXT    DEFAULT '',
            created_at          TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at          TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (faculty_id) REFERENCES users(id),
            FOREIGN KEY (classroom_id) REFERENCES classrooms(id) ON DELETE SET NULL
        );

        CREATE TABLE IF NOT EXISTS test_questions (
            id                   INTEGER PRIMARY KEY AUTOINCREMENT,
            test_id              INTEGER NOT NULL,
            question_order       INTEGER NOT NULL DEFAULT 0,
            question_type        TEXT    NOT NULL,
            question_text        TEXT    NOT NULL,
            marks                REAL    NOT NULL DEFAULT 1,
            mcq_multiple         INTEGER NOT NULL DEFAULT 0,
            options_json         TEXT    DEFAULT '[]',
            correct_answers_json TEXT    DEFAULT '[]',
            qa_expected_answer   TEXT    DEFAULT '',
            coding_problem_json  TEXT    DEFAULT '{}',
            FOREIGN KEY (test_id) REFERENCES tests(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS test_assignments (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            test_id      INTEGER NOT NULL,
            student_id   INTEGER NOT NULL,
            classroom_id INTEGER DEFAULT NULL,
            assigned_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(test_id, student_id),
            FOREIGN KEY (test_id) REFERENCES tests(id) ON DELETE CASCADE,
            FOREIGN KEY (student_id) REFERENCES users(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS test_attempts (
            id                     INTEGER PRIMARY KEY AUTOINCREMENT,
            test_id                INTEGER NOT NULL,
            student_id             INTEGER NOT NULL,
            status                 TEXT    NOT NULL DEFAULT 'Upcoming',
            enrolled_at            TIMESTAMP DEFAULT NULL,
            started_at             TIMESTAMP DEFAULT NULL,
            ended_at               TIMESTAMP DEFAULT NULL,
            last_heartbeat_at      TIMESTAMP DEFAULT NULL,
            time_remaining_seconds INTEGER DEFAULT NULL,
            camera_permission      TEXT    DEFAULT 'pending',
            camera_connected       INTEGER DEFAULT 0,
            fullscreen_active      INTEGER DEFAULT 0,
            warning_count          INTEGER NOT NULL DEFAULT 0,
            max_warnings           INTEGER NOT NULL DEFAULT 5,
            termination_reason     TEXT    DEFAULT '',
            auto_score             REAL    DEFAULT 0,
            manual_score           REAL    DEFAULT 0,
            total_score            REAL    DEFAULT 0,
            max_marks              REAL    DEFAULT 0,
            faculty_feedback       TEXT    DEFAULT '',
            evaluated_by           INTEGER DEFAULT NULL,
            evaluated_at           TIMESTAMP DEFAULT NULL,
            results_published      INTEGER NOT NULL DEFAULT 0,
            paused_seconds         INTEGER NOT NULL DEFAULT 0,
            pause_started_at       TIMESTAMP DEFAULT NULL,
            UNIQUE(test_id, student_id),
            FOREIGN KEY (test_id) REFERENCES tests(id) ON DELETE CASCADE,
            FOREIGN KEY (student_id) REFERENCES users(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS test_answers (
            id                    INTEGER PRIMARY KEY AUTOINCREMENT,
            attempt_id            INTEGER NOT NULL,
            test_id               INTEGER NOT NULL,
            question_id           INTEGER NOT NULL,
            student_id            INTEGER NOT NULL,
            answer_text           TEXT    DEFAULT '',
            selected_options_json TEXT    DEFAULT '[]',
            code_submission       TEXT    DEFAULT '',
            code_language         TEXT    DEFAULT 'python',
            code_output_json      TEXT    DEFAULT '{}',
            is_auto_evaluated     INTEGER DEFAULT 0,
            marks_awarded         REAL    DEFAULT NULL,
            max_marks             REAL    DEFAULT 0,
            evaluator_comment     TEXT    DEFAULT '',
            updated_at            TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(attempt_id, question_id),
            FOREIGN KEY (attempt_id) REFERENCES test_attempts(id) ON DELETE CASCADE,
            FOREIGN KEY (question_id) REFERENCES test_questions(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS test_violations (
            id                 INTEGER PRIMARY KEY AUTOINCREMENT,
            attempt_id         INTEGER NOT NULL,
            test_id            INTEGER NOT NULL,
            student_id         INTEGER NOT NULL,
            violation_type     TEXT    NOT NULL,
            warning_number     INTEGER NOT NULL DEFAULT 0,
            message            TEXT    NOT NULL,
            details            TEXT    DEFAULT '',
            counted_as_warning INTEGER NOT NULL DEFAULT 1,
            created_at         TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (attempt_id) REFERENCES test_attempts(id) ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_tests_faculty ON tests(faculty_id);
        CREATE INDEX IF NOT EXISTS idx_tests_classroom ON tests(classroom_id);
        CREATE INDEX IF NOT EXISTS idx_test_questions_test ON test_questions(test_id);
        CREATE INDEX IF NOT EXISTS idx_test_assign_test ON test_assignments(test_id);
        CREATE INDEX IF NOT EXISTS idx_test_assign_student ON test_assignments(student_id);
        CREATE INDEX IF NOT EXISTS idx_test_attempts_test ON test_attempts(test_id);
        CREATE INDEX IF NOT EXISTS idx_test_attempts_student ON test_attempts(student_id);
        CREATE INDEX IF NOT EXISTS idx_test_violations_attempt ON test_violations(attempt_id);

        CREATE TABLE IF NOT EXISTS vclass_sessions (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            classroom_id  INTEGER NOT NULL,
            faculty_id    INTEGER NOT NULL,
            class_code    TEXT    NOT NULL,
            title         TEXT    NOT NULL,
            room_name     TEXT    NOT NULL UNIQUE,
            proctored     INTEGER NOT NULL DEFAULT 0,
            is_live       INTEGER NOT NULL DEFAULT 1,
            started_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            ended_at      TIMESTAMP DEFAULT NULL,
            FOREIGN KEY (classroom_id) REFERENCES classrooms(id) ON DELETE CASCADE,
            FOREIGN KEY (faculty_id) REFERENCES users(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS vclass_attendance (
            id                    INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id            INTEGER NOT NULL,
            student_id            INTEGER NOT NULL,
            status                TEXT    NOT NULL DEFAULT 'Absent',
            joined_at             TIMESTAMP DEFAULT NULL,
            left_at               TIMESTAMP DEFAULT NULL,
            last_heartbeat_at     TIMESTAMP DEFAULT NULL,
            warning_count         INTEGER NOT NULL DEFAULT 0,
            removed_for_violation INTEGER NOT NULL DEFAULT 0,
            notes                 TEXT    DEFAULT '',
            UNIQUE(session_id, student_id),
            FOREIGN KEY (session_id) REFERENCES vclass_sessions(id) ON DELETE CASCADE,
            FOREIGN KEY (student_id) REFERENCES users(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS vclass_warnings (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id     INTEGER NOT NULL,
            student_id     INTEGER NOT NULL,
            warning_number INTEGER NOT NULL DEFAULT 1,
            reason         TEXT    NOT NULL,
            created_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (session_id) REFERENCES vclass_sessions(id) ON DELETE CASCADE,
            FOREIGN KEY (student_id) REFERENCES users(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS notifications (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id      INTEGER NOT NULL,
            notif_type   TEXT    NOT NULL DEFAULT 'info',
            title        TEXT    NOT NULL,
            message      TEXT    NOT NULL,
            link_url     TEXT    DEFAULT '',
            reference_id INTEGER DEFAULT NULL,
            is_read      INTEGER NOT NULL DEFAULT 0,
            created_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_vclass_sessions_class ON vclass_sessions(classroom_id);
        CREATE INDEX IF NOT EXISTS idx_vclass_sessions_faculty ON vclass_sessions(faculty_id);
        CREATE INDEX IF NOT EXISTS idx_vclass_sessions_live ON vclass_sessions(is_live);
        CREATE INDEX IF NOT EXISTS idx_vclass_att_session ON vclass_attendance(session_id);
        CREATE INDEX IF NOT EXISTS idx_vclass_att_student ON vclass_attendance(student_id);
        CREATE INDEX IF NOT EXISTS idx_vclass_warn_session ON vclass_warnings(session_id);
        CREATE INDEX IF NOT EXISTS idx_notifications_user ON notifications(user_id, is_read);

        CREATE TABLE IF NOT EXISTS user_activities (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id         INTEGER NOT NULL,
            role            TEXT    NOT NULL DEFAULT 'student',
            activity_type   TEXT    NOT NULL,
            category        TEXT    NOT NULL DEFAULT 'learning',
            title           TEXT    DEFAULT '',
            duration_hours  REAL    NOT NULL DEFAULT 0.25,
            weight          REAL    NOT NULL DEFAULT 1.0,
            reference_table TEXT    DEFAULT '',
            reference_id    INTEGER DEFAULT NULL,
            activity_date   DATE    NOT NULL,
            created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_user_activities_user_date ON user_activities(user_id, activity_date);
        CREATE INDEX IF NOT EXISTS idx_user_activities_type ON user_activities(activity_type);

        CREATE TABLE IF NOT EXISTS resource_views (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            classroom_id INTEGER NOT NULL,
            resource_id  INTEGER NOT NULL,
            student_id   INTEGER NOT NULL,
            viewed_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(resource_id, student_id),
            FOREIGN KEY (classroom_id) REFERENCES classrooms(id) ON DELETE CASCADE,
            FOREIGN KEY (resource_id) REFERENCES classroom_resources(id) ON DELETE CASCADE,
            FOREIGN KEY (student_id) REFERENCES users(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_resource_views_cls_student ON resource_views(classroom_id, student_id);
    """)

    # Incremental column migrations for existing databases
    for col, definition in (
        ("user_type", "TEXT NOT NULL DEFAULT 'student'"),
        ("daily_hours_allowed", "REAL DEFAULT 6.0"),
        ("timer_focus", "INTEGER DEFAULT 25"),
        ("timer_short", "INTEGER DEFAULT 5"),
        ("timer_long", "INTEGER DEFAULT 15"),
        ("timer_sessions_before_long", "INTEGER DEFAULT 4"),
        ("timer_expanded", "INTEGER DEFAULT 0"),
        ("class_name", "TEXT DEFAULT ''"),
        ("age", "INTEGER DEFAULT NULL"),
        ("avatar", "TEXT DEFAULT ''"),
        ("receive_emails", "INTEGER DEFAULT 1"),
        ("current_streak", "INTEGER DEFAULT 0"),
        ("longest_streak", "INTEGER DEFAULT 0"),
        ("last_activity_date", "TEXT DEFAULT ''"),
        ("streak_broken_alert", "INTEGER DEFAULT 0"),
        ("previous_streak", "INTEGER DEFAULT 0"),
        ("notif_vclass", "INTEGER DEFAULT 1"),
        ("notif_assignments_tests", "INTEGER DEFAULT 1"),
        ("notif_streak", "INTEGER DEFAULT 1"),
    ):
        _ensure_column(conn, "users", col, definition)

    _ensure_column(conn, "schedules", "scheduled_time", "TEXT")

    for col, definition in (
        ("is_announcement", "INTEGER DEFAULT 0"),
        ("read_by_faculty", "INTEGER DEFAULT 0"),
        ("read_by_student", "INTEGER DEFAULT 0"),
        ("attachment_path", "TEXT DEFAULT ''"),
        ("attachment_name", "TEXT DEFAULT ''"),
        ("attachment_mime", "TEXT DEFAULT ''"),
    ):
        _ensure_column(conn, "classroom_messages", col, definition)

    for col, definition in (
        ("attachment_path", "TEXT DEFAULT ''"),
        ("attachment_name", "TEXT DEFAULT ''"),
        ("attachment_mime", "TEXT DEFAULT ''"),
    ):
        _ensure_column(conn, "classroom_assignments", col, definition)
        _ensure_column(conn, "tasks", col, definition)
    _ensure_column(conn, "tasks", "completed_at", "TEXT DEFAULT ''")

    for col, definition in (
        ("grade", "TEXT DEFAULT ''"),
        ("feedback", "TEXT DEFAULT ''"),
        ("graded_at", "TIMESTAMP NULL"),
        ("is_late", "INTEGER DEFAULT 0"),
    ):
        _ensure_column(conn, "classroom_submissions", col, definition)

    _ensure_column(conn, "classroom_members", "last_viewed_resources_at", "TIMESTAMP DEFAULT NULL")

    for col, definition in (
        ("content_type", "TEXT NOT NULL DEFAULT 'file'"),
        ("note_content", "TEXT DEFAULT ''"),
    ):
        _ensure_column(conn, "revision_notes", col, definition)

    _ensure_column(conn, "tests", "manual_status", "TEXT DEFAULT ''")

    for col, definition in (
        ("paused_seconds", "INTEGER NOT NULL DEFAULT 0"),
        ("pause_started_at", "TIMESTAMP DEFAULT NULL"),
    ):
        _ensure_column(conn, "test_attempts", col, definition)

    conn.commit()
    conn.close()
