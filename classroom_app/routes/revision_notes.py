"""Revision notes listing, upload, download, preview, and deletion routes."""

import os
import re
import time
import uuid
from collections import Counter

from flask import flash, jsonify, make_response, redirect, render_template, request, send_from_directory, session, url_for
from werkzeug.utils import secure_filename

from classroom_app.auth_utils import login_required
from classroom_app.config import resolve_upload_folder
from classroom_app.database import get_db
from classroom_app.router import Router
from classroom_app.services.classroom_service import check_revision_note_access

router = Router("revision_notes")


@router.route("/revision-notes")
@login_required
def revision_notes():
    uid = session["user_id"]
    user_type = session.get("user_type", "student")
    selected_subject = request.args.get("subject", "all").strip()
    selected_type = request.args.get("type", "all").strip()
    selected_content_type = request.args.get("content_type", "all").strip().lower()
    selected_classroom = request.args.get("classroom", "all").strip()
    search_query = request.args.get("q", "").strip()
    sort_by = request.args.get("sort", "newest").strip().lower()

    conn = get_db()

    if user_type == "faculty":
        user_classrooms = conn.execute(
            "SELECT id, class_name, class_code FROM classrooms WHERE faculty_id=? ORDER BY class_name ASC",
            (uid,),
        ).fetchall()
    else:
        user_classrooms = conn.execute(
            """SELECT c.id, c.class_name, c.class_code
               FROM classrooms c
               JOIN classroom_members cm ON cm.classroom_id = c.id
               WHERE cm.student_id=?
               ORDER BY c.class_name ASC""",
            (uid,),
        ).fetchall()

    all_notes = conn.execute(
        """SELECT rn.*, u.name AS uploader_name, u.user_type AS uploader_user_type,
                  c.class_name, c.faculty_id AS class_faculty_id
           FROM revision_notes rn
           JOIN users u ON u.id = rn.uploader_id
           LEFT JOIN classrooms c ON c.id = rn.classroom_id
           WHERE rn.uploader_id = ?
              OR (rn.classroom_id IS NOT NULL AND rn.classroom_id IN (
                    SELECT classroom_id FROM classroom_members WHERE student_id = ?
                    UNION
                    SELECT id FROM classrooms WHERE faculty_id = ?
                 ))
           ORDER BY rn.created_at DESC""",
        (uid, uid, uid),
    ).fetchall()

    db_subjects = [r[0] for r in conn.execute("SELECT DISTINCT subject_name FROM subjects WHERE user_id=? AND subject_name != ''", (uid,)).fetchall()]
    note_subjects = [n["subject_name"] for n in all_notes if n["subject_name"]]

    all_subject_names = sorted(
        list({s.strip() for s in (db_subjects + note_subjects) if s and s.strip()}),
        key=lambda s: s.lower(),
    )

    subject_counts = Counter()
    manual_notes_count = 0
    file_notes_count = 0
    shared_notes_count = 0
    private_notes_count = 0
    total_downloads = 0

    for n in all_notes:
        subj = n["subject_name"]
        subject_counts[subj] += 1
        if n["content_type"] == "manual":
            manual_notes_count += 1
        else:
            file_notes_count += 1
        if n["classroom_id"]:
            shared_notes_count += 1
        else:
            private_notes_count += 1
        total_downloads += (n["downloads_count"] or 0)

    filtered_notes = []
    for n in all_notes:
        if selected_subject != "all" and n["subject_name"].lower() != selected_subject.lower():
            continue
        if selected_type != "all" and n["note_type"].lower() != selected_type.lower():
            continue
        if selected_content_type in ["manual", "file"] and n["content_type"].lower() != selected_content_type:
            continue
        if selected_classroom != "all":
            if selected_classroom == "private" and n["classroom_id"]:
                continue
            elif selected_classroom == "shared" and not n["classroom_id"]:
                continue
            elif selected_classroom.isdigit() and n["classroom_id"] != int(selected_classroom):
                continue
        if search_query:
            q_lower = search_query.lower()
            text_to_search = f"{n['title']} {n['description']} {n['subject_name']} {n['uploader_name']} {n['class_name'] or ''} {n['note_type']} {n['note_content']}".lower()
            if q_lower not in text_to_search:
                continue
        filtered_notes.append(n)

    if sort_by == "downloads":
        filtered_notes.sort(key=lambda x: (x["downloads_count"] or 0), reverse=True)
    elif sort_by == "title":
        filtered_notes.sort(key=lambda x: (x["title"] or "").lower())
    elif sort_by == "oldest":
        filtered_notes.sort(key=lambda x: (x["created_at"] or ""))
    else:
        filtered_notes.sort(key=lambda x: (x["created_at"] or ""), reverse=True)

    stats = {
        "total_notes": len(all_notes),
        "total_subjects": len(all_subject_names),
        "active_subjects_count": len([s for s in all_subject_names if subject_counts[s] > 0]),
        "manual_notes_count": manual_notes_count,
        "file_notes_count": file_notes_count,
        "shared_notes_count": shared_notes_count,
        "private_notes_count": private_notes_count,
        "total_downloads": total_downloads,
    }

    conn.close()
    return render_template(
        "revision_notes.html",
        revision_notes=filtered_notes,
        all_notes=all_notes,
        subjects=all_subject_names,
        subject_counts=subject_counts,
        stats=stats,
        user_classrooms=user_classrooms,
        selected_subject=selected_subject,
        selected_type=selected_type,
        selected_content_type=selected_content_type,
        selected_classroom=selected_classroom,
        search_query=search_query,
        sort_by=sort_by,
    )


ALLOWED_NOTE_EXTENSIONS = {
    ".pdf", ".doc", ".docx", ".odt", ".rtf", ".txt", ".md",
    ".ppt", ".pptx", ".xls", ".xlsx", ".csv",
    ".png", ".jpg", ".jpeg", ".gif", ".webp",
    ".zip", ".rar", ".7z", ".tar", ".gz",
}


def _resolve_validated_classroom_id(conn, uid: int, user_type: str, raw_classroom_id: str):
    """Return (classroom_id_or_None, class_name_or_None). Returns (-1, None) on unauthorized classroom."""
    raw = str(raw_classroom_id or "").strip()
    if not raw or raw.lower() == "private":
        return None, None
    if not raw.isdigit():
        return -1, None
    cid = int(raw)
    if user_type == "faculty":
        row = conn.execute(
            "SELECT id, class_name FROM classrooms WHERE id=? AND faculty_id=?",
            (cid, uid),
        ).fetchone()
    else:
        row = conn.execute(
            """SELECT c.id, c.class_name
               FROM classrooms c
               JOIN classroom_members cm ON cm.classroom_id = c.id
               WHERE c.id=? AND cm.student_id=?""",
            (cid, uid),
        ).fetchone()
    if not row:
        return -1, None
    return row["id"], row["class_name"]


def _save_revision_note_file(file):
    """Validate and save an uploaded revision note file. Returns (ok, error_msg, file_meta)."""
    raw_filename = secure_filename(file.filename) or f"note_{int(time.time())}.pdf"
    ext = os.path.splitext(raw_filename)[1].lower()
    if ext not in ALLOWED_NOTE_EXTENSIONS:
        return False, "Unsupported file format. Please upload PDF, Word, PowerPoint, Text, Image, or Archive files.", {}

    save_dir = os.path.join(resolve_upload_folder(), "revision_notes")
    os.makedirs(save_dir, exist_ok=True)
    unique_name = f"{int(time.time())}_{uuid.uuid4().hex[:8]}_{raw_filename}"
    dest_path = os.path.join(save_dir, unique_name)
    file.save(dest_path)

    file_path = os.path.join("revision_notes", unique_name).replace("\\", "/")
    try:
        file_size = os.path.getsize(dest_path)
    except Exception:
        file_size = 0
    return True, "", {
        "file_path": file_path,
        "file_name": raw_filename,
        "file_size": file_size,
        "file_mime": file.mimetype or "application/octet-stream",
    }


def _remove_note_file_if_present(filepath: str):
    if not filepath or ".." in filepath or filepath.startswith("/") or filepath.startswith("\\"):
        return
    upload_folder = resolve_upload_folder()
    full_path = os.path.join(upload_folder, filepath)
    try:
        if os.path.exists(full_path):
            os.remove(full_path)
    except Exception:
        pass


@router.route("/revision-notes/upload", methods=["POST"])
@login_required
def upload_revision_note():
    uid = session["user_id"]
    user_type = session.get("user_type", "student")

    title = request.form.get("title", "").strip()
    subject_name = request.form.get("subject_name", "").strip()
    custom_subject = request.form.get("custom_subject", "").strip()
    note_type = request.form.get("note_type", "Lecture Notes").strip()
    content_type = request.form.get("content_type", "").strip().lower()
    note_content = request.form.get("note_content", "").strip()
    description = request.form.get("description", "").strip()
    classroom_id = request.form.get("classroom_id", "").strip()

    if not subject_name or subject_name == "__custom__":
        subject_name = custom_subject

    if not title:
        flash("Please provide a title for the revision note.", "warning")
        return redirect(url_for("revision_notes"))

    if not subject_name:
        flash("Please enter or select a subject for the revision note.", "warning")
        return redirect(url_for("revision_notes"))

    file = request.files.get("file")
    has_file = file is not None and bool(file.filename and file.filename.strip())

    if not content_type or content_type not in ["manual", "file"]:
        content_type = "file" if has_file else "manual"

    if content_type == "manual" and not note_content and not has_file:
        flash("Please write your manual note content or choose a file to upload.", "warning")
        return redirect(url_for("revision_notes"))

    file_meta = {"file_path": "", "file_name": "", "file_size": 0, "file_mime": ""}
    if has_file:
        ok, err_msg, file_meta = _save_revision_note_file(file)
        if not ok:
            flash(err_msg, "danger")
            return redirect(url_for("revision_notes"))

    conn = get_db()
    c_id, _ = _resolve_validated_classroom_id(conn, uid, user_type, classroom_id)
    if c_id == -1:
        c_id = None
    conn.execute(
        """INSERT INTO revision_notes
           (uploader_id, uploader_role, subject_name, title, description, content_type,
            note_content, note_type, file_path, file_name, file_size, file_mime, classroom_id)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (uid, user_type, subject_name, title, description, content_type,
         note_content, note_type, file_meta["file_path"], file_meta["file_name"],
         file_meta["file_size"], file_meta["file_mime"], c_id),
    )
    conn.commit()
    conn.close()

    if c_id:
        flash(f'Revision Note "{title}" saved and shared with your classroom! 🏫📚', "success")
    else:
        flash(f'Revision Note "{title}" saved to your private notes! 🔒📚', "success")
    return redirect(url_for("revision_notes", subject=subject_name))


@router.route("/revision-notes/<int:note_id>/download")
@login_required
def download_revision_note(note_id):
    uid = session["user_id"]
    conn = get_db()
    has_access, note = check_revision_note_access(conn, note_id, uid)
    if not has_access or not note:
        conn.close()
        flash("Revision note not found or access denied.", "danger")
        return redirect(url_for("revision_notes"))

    conn.execute("UPDATE revision_notes SET downloads_count = downloads_count + 1 WHERE id=?", (note_id,))
    conn.commit()
    conn.close()

    upload_folder = resolve_upload_folder()
    filepath = note["file_path"]
    if filepath and not (".." in filepath or filepath.startswith("/") or filepath.startswith("\\")):
        directory = os.path.join(upload_folder, os.path.dirname(filepath))
        filename = os.path.basename(filepath)

        try:
            if os.path.commonpath([os.path.abspath(directory), os.path.abspath(upload_folder)]) == os.path.abspath(upload_folder):
                full_path = os.path.join(directory, filename)
                if os.path.exists(full_path):
                    download_name = note["file_name"] or filename
                    return send_from_directory(
                        directory,
                        filename,
                        as_attachment=True,
                        download_name=download_name,
                    )
        except Exception:
            pass

    note_body = note["note_content"] or note["description"] or "Revision note content."
    file_content = f"{note['title']}\nSubject: {note['subject_name']}\nType: {note['note_type']}\nAuthor: {note['uploader_name']}\nDate: {note['created_at']}\n\n{'='*50}\n\n{note_body}"
    clean_name = re.sub(r"[^a-zA-Z0-9_-]", "_", note["title"])[:40]
    filename = f"{clean_name}_Revision_Notes.txt"
    response = make_response(file_content.encode("utf-8"))
    response.headers["Content-Type"] = "text/plain; charset=utf-8"
    response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


@router.route("/revision-notes/<int:note_id>/preview")
@login_required
def preview_revision_note(note_id):
    uid = session["user_id"]
    conn = get_db()
    has_access, note = check_revision_note_access(conn, note_id, uid)
    conn.close()
    if not has_access or not note:
        flash("Revision note not found or access denied.", "danger")
        return redirect(url_for("revision_notes"))

    upload_folder = resolve_upload_folder()
    filepath = note["file_path"]
    if filepath and not (".." in filepath or filepath.startswith("/") or filepath.startswith("\\")):
        directory = os.path.join(upload_folder, os.path.dirname(filepath))
        filename = os.path.basename(filepath)

        try:
            if os.path.commonpath([os.path.abspath(directory), os.path.abspath(upload_folder)]) == os.path.abspath(upload_folder):
                full_path = os.path.join(directory, filename)
                if os.path.exists(full_path):
                    return send_from_directory(
                        directory,
                        filename,
                        as_attachment=False,
                        mimetype=note["file_mime"] if note["file_mime"] else None,
                    )
        except Exception:
            pass

    note_body = note["note_content"] or note["description"] or "Revision note content."
    file_content = f"Title: {note['title']}\nSubject: {note['subject_name']}\nType: {note['note_type']}\nAuthor: {note['uploader_name']}\n\n{note_body}"
    response = make_response(file_content.encode("utf-8"))
    response.headers["Content-Type"] = "text/plain; charset=utf-8"
    return response


@router.route("/revision-notes/<int:note_id>/view")
@login_required
def view_revision_note_json(note_id):
    uid = session["user_id"]
    conn = get_db()
    has_access, note = check_revision_note_access(conn, note_id, uid)
    conn.close()
    if not has_access or not note:
        return jsonify({"status": "error", "message": "Note not found or access denied."}), 404

    return jsonify({
        "status": "ok",
        "note": {
            "id": note["id"],
            "title": note["title"],
            "subject_name": note["subject_name"],
            "note_type": note["note_type"],
            "content_type": note["content_type"],
            "note_content": note["note_content"],
            "description": note["description"],
            "uploader_name": note["uploader_name"],
            "uploader_role": note["uploader_role"],
            "can_edit": (note["uploader_id"] == uid),
            "class_name": note["class_name"],
            "classroom_id": note["classroom_id"],
            "file_name": note["file_name"],
            "file_size": note["file_size"],
            "created_at": note["created_at"],
            "downloads_count": note["downloads_count"],
        },
    })


@router.route("/revision-notes/<int:note_id>/edit", methods=["POST"])
@login_required
def edit_revision_note(note_id):
    """Allow the uploader to edit a revision note's content, attachment, metadata, and visibility."""
    uid = session["user_id"]
    user_type = session.get("user_type", "student")
    conn = get_db()
    note = conn.execute("SELECT * FROM revision_notes WHERE id=?", (note_id,)).fetchone()
    if not note or note["uploader_id"] != uid:
        conn.close()
        flash("You do not have permission to edit this revision note.", "danger")
        return redirect(url_for("revision_notes"))

    title = request.form.get("title", "").strip()
    subject_name = request.form.get("subject_name", "").strip()
    note_type = request.form.get("note_type", note["note_type"] or "Lecture Notes").strip()
    description = request.form.get("description", "").strip()
    content_type = request.form.get("content_type", note["content_type"] or "manual").strip().lower()
    note_content = request.form.get("note_content", "").strip()
    classroom_id_raw = request.form.get("classroom_id", "").strip()

    if not title or not subject_name:
        conn.close()
        flash("Title and subject name are required.", "warning")
        return redirect(url_for("revision_notes"))

    c_id, _ = _resolve_validated_classroom_id(conn, uid, user_type, classroom_id_raw)
    if c_id == -1:
        conn.close()
        flash("Selected classroom is invalid or you are not a member.", "danger")
        return redirect(url_for("revision_notes"))

    file = request.files.get("file")
    has_new_file = file is not None and bool(file.filename and file.filename.strip())

    file_path = note["file_path"] or ""
    file_name = note["file_name"] or ""
    file_size = note["file_size"] or 0
    file_mime = note["file_mime"] or ""

    if has_new_file:
        ok, err_msg, file_meta = _save_revision_note_file(file)
        if not ok:
            conn.close()
            flash(err_msg, "danger")
            return redirect(url_for("revision_notes"))
        _remove_note_file_if_present(file_path)
        file_path = file_meta["file_path"]
        file_name = file_meta["file_name"]
        file_size = file_meta["file_size"]
        file_mime = file_meta["file_mime"]
        if content_type not in ("manual", "file"):
            content_type = "file"

    if content_type == "manual" and not note_content and not file_path:
        conn.close()
        flash("Please provide note text content or an uploaded file.", "warning")
        return redirect(url_for("revision_notes"))

    conn.execute(
        """UPDATE revision_notes
           SET title=?, subject_name=?, note_type=?, description=?, content_type=?,
               note_content=?, classroom_id=?, file_path=?, file_name=?, file_size=?, file_mime=?
           WHERE id=? AND uploader_id=?""",
        (
            title,
            subject_name,
            note_type,
            description,
            content_type,
            note_content,
            c_id,
            file_path,
            file_name,
            file_size,
            file_mime,
            note_id,
            uid,
        ),
    )
    conn.commit()
    conn.close()

    scope_msg = "shared with classroom" if c_id else "set to Private"
    flash(f'Revision Note "{title}" updated ({scope_msg})! ✨', "success")
    return redirect(url_for("revision_notes", subject=subject_name))


@router.route("/revision-notes/<int:note_id>/visibility", methods=["POST"])
@login_required
def update_revision_note_visibility(note_id):
    """Toggle or change a revision note's visibility between Private and a Classroom."""
    uid = session["user_id"]
    user_type = session.get("user_type", "student")
    is_json = request.is_json or request.headers.get("X-Requested-With") == "fetch"

    conn = get_db()
    note = conn.execute(
        """SELECT rn.*, c.faculty_id AS class_faculty_id
           FROM revision_notes rn
           LEFT JOIN classrooms c ON c.id = rn.classroom_id
           WHERE rn.id=?""",
        (note_id,),
    ).fetchone()

    if not note:
        conn.close()
        if is_json:
            return jsonify({"ok": False, "error": "Revision note not found."}), 404
        flash("Revision note not found.", "danger")
        return redirect(url_for("revision_notes"))

    data = request.get_json(silent=True) if request.is_json else request.form
    raw_cid = str((data or {}).get("classroom_id", "")).strip()

    is_owner = note["uploader_id"] == uid
    is_class_faculty = bool(note["classroom_id"] and note["class_faculty_id"] == uid)

    if not is_owner and not (is_class_faculty and (raw_cid == "" or raw_cid.lower() == "private")):
        conn.close()
        if is_json:
            return jsonify({"ok": False, "error": "Permission denied."}), 403
        flash("You do not have permission to change visibility of this note.", "danger")
        return redirect(url_for("revision_notes"))

    c_id, class_name = _resolve_validated_classroom_id(conn, uid, user_type, raw_cid)
    if c_id == -1:
        conn.close()
        if is_json:
            return jsonify({"ok": False, "error": "Invalid classroom selected."}), 400
        flash("Selected classroom is invalid or unauthorized.", "danger")
        return redirect(url_for("revision_notes"))

    conn.execute("UPDATE revision_notes SET classroom_id=? WHERE id=?", (c_id, note_id))
    conn.commit()
    conn.close()

    if is_json:
        return jsonify({
            "ok": True,
            "note_id": note_id,
            "classroom_id": c_id,
            "class_name": class_name or "",
            "is_private": c_id is None,
        })

    if c_id:
        flash(f'Note visibility updated: shared with {class_name}! 🏫', "success")
    else:
        flash("Note visibility updated: now Private (only visible to you). 🔒", "info")
    return redirect(url_for("revision_notes"))


@router.route("/revision-notes/<int:note_id>/delete", methods=["POST"])
@login_required
def delete_revision_note(note_id):
    uid = session["user_id"]
    conn = get_db()
    note = conn.execute(
        """SELECT rn.*, c.faculty_id AS class_faculty_id
           FROM revision_notes rn
           LEFT JOIN classrooms c ON c.id = rn.classroom_id
           WHERE rn.id=?""",
        (note_id,),
    ).fetchone()
    if not note:
        conn.close()
        flash("Revision note not found.", "danger")
        return redirect(url_for("revision_notes"))

    can_delete = (note["uploader_id"] == uid) or (note["classroom_id"] and note["class_faculty_id"] == uid)
    if not can_delete:
        conn.close()
        flash("You do not have permission to delete this note.", "danger")
        return redirect(url_for("revision_notes"))

    upload_folder = resolve_upload_folder()
    filepath = note["file_path"]
    if filepath and not (".." in filepath or filepath.startswith("/") or filepath.startswith("\\")):
        full_path = os.path.join(upload_folder, filepath)
        try:
            if os.path.exists(full_path):
                os.remove(full_path)
        except Exception:
            pass

    conn.execute("DELETE FROM revision_notes WHERE id=?", (note_id,))
    conn.commit()
    conn.close()

    flash("Revision note removed successfully.", "info")
    return redirect(url_for("revision_notes"))
