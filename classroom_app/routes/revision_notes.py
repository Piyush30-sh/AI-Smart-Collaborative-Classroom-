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
from classroom_app.database import get_db, now_str
from classroom_app.router import Router
from classroom_app.services.classroom_service import check_revision_note_access
from classroom_app.utils.mongo_helpers import serialize_doc, serialize_list, to_object_id

router = Router("revision_notes")


@router.route("/revision-notes")
@login_required
def revision_notes():
    uid = to_object_id(session["user_id"])
    user_type = session.get("user_type", "student")
    selected_subject = request.args.get("subject", "all").strip()
    selected_type = request.args.get("type", "all").strip()
    selected_content_type = request.args.get("content_type", "all").strip().lower()
    selected_classroom = request.args.get("classroom", "all").strip()
    search_query = request.args.get("q", "").strip()
    sort_by = request.args.get("sort", "newest").strip().lower()

    db = get_db()

    if user_type == "faculty":
        user_classes_raw = list(db.classrooms.find({"faculty_id": uid}).sort("class_name", 1))
    else:
        my_cids = [m["classroom_id"] for m in db.classroom_members.find({"student_id": uid}, {"classroom_id": 1})]
        user_classes_raw = list(db.classrooms.find({"_id": {"$in": my_cids}}).sort("class_name", 1)) if my_cids else []

    user_classrooms = serialize_list(user_classes_raw)
    accessible_cids = [c["_id"] for c in user_classes_raw]

    notes_query = {
        "$or": [
            {"uploader_id": uid},
            *([{"classroom_id": {"$in": accessible_cids}}] if accessible_cids else []),
        ]
    }
    raw_notes = list(db.revision_notes.find(notes_query).sort("created_at", -1))

    uploader_ids = list({n["uploader_id"] for n in raw_notes if n.get("uploader_id")})
    note_cids = list({n["classroom_id"] for n in raw_notes if n.get("classroom_id")})
    users_map = {
        u["_id"]: u
        for u in db.users.find({"_id": {"$in": uploader_ids}}, {"name": 1, "user_type": 1})
    } if uploader_ids else {}
    classes_map = {
        c["_id"]: c
        for c in db.classrooms.find({"_id": {"$in": note_cids}}, {"class_name": 1, "faculty_id": 1})
    } if note_cids else {}

    all_notes = []
    for n in raw_notes:
        doc = serialize_doc(n)
        u = users_map.get(n.get("uploader_id"), {})
        c = classes_map.get(n.get("classroom_id"), {})
        doc["uploader_name"] = u.get("name", "")
        doc["uploader_user_type"] = u.get("user_type", "")
        doc["class_name"] = c.get("class_name")
        doc["class_faculty_id"] = str(c["faculty_id"]) if c.get("faculty_id") else None
        all_notes.append(doc)

    db_subjects = [
        s["subject_name"]
        for s in db.subjects.find({"user_id": uid, "subject_name": {"$nin": ["", None]}}, {"subject_name": 1})
    ]
    note_subjects = [n["subject_name"] for n in all_notes if n.get("subject_name")]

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
        subj = n.get("subject_name", "")
        subject_counts[subj] += 1
        if n.get("content_type") == "manual":
            manual_notes_count += 1
        else:
            file_notes_count += 1
        if n.get("classroom_id"):
            shared_notes_count += 1
        else:
            private_notes_count += 1
        total_downloads += (n.get("downloads_count") or 0)

    filtered_notes = []
    for n in all_notes:
        if selected_subject != "all" and (n.get("subject_name") or "").lower() != selected_subject.lower():
            continue
        if selected_type != "all" and (n.get("note_type") or "").lower() != selected_type.lower():
            continue
        if selected_content_type in ["manual", "file"] and (n.get("content_type") or "").lower() != selected_content_type:
            continue
        if selected_classroom != "all":
            if selected_classroom == "private" and n.get("classroom_id"):
                continue
            elif selected_classroom == "shared" and not n.get("classroom_id"):
                continue
            elif selected_classroom not in ("private", "shared") and str(n.get("classroom_id") or "") != selected_classroom:
                continue
        if search_query:
            q_lower = search_query.lower()
            text_to_search = f"{n.get('title','')} {n.get('description','')} {n.get('subject_name','')} {n.get('uploader_name','')} {n.get('class_name') or ''} {n.get('note_type','')} {n.get('note_content','')}".lower()
            if q_lower not in text_to_search:
                continue
        filtered_notes.append(n)

    if sort_by == "downloads":
        filtered_notes.sort(key=lambda x: (x.get("downloads_count") or 0), reverse=True)
    elif sort_by == "title":
        filtered_notes.sort(key=lambda x: (x.get("title") or "").lower())
    elif sort_by == "oldest":
        filtered_notes.sort(key=lambda x: (x.get("created_at") or ""))
    else:
        filtered_notes.sort(key=lambda x: (x.get("created_at") or ""), reverse=True)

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


def _resolve_validated_classroom_id(db, uid, user_type: str, raw_classroom_id: str):
    """Return (classroom_oid_or_None, class_name_or_None). Returns (-1, None) on unauthorized classroom."""
    raw = str(raw_classroom_id or "").strip()
    if not raw or raw.lower() == "private":
        return None, None
    c_oid = to_object_id(raw)
    if not c_oid:
        return -1, None
    if user_type == "faculty":
        row = db.classrooms.find_one({"_id": c_oid, "faculty_id": uid}, {"class_name": 1})
    else:
        is_member = db.classroom_members.find_one({"classroom_id": c_oid, "student_id": uid}, {"_id": 1})
        row = db.classrooms.find_one({"_id": c_oid}, {"class_name": 1}) if is_member else None
    if not row:
        return -1, None
    return row["_id"], row["class_name"]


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
    uid = to_object_id(session["user_id"])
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

    db = get_db()
    c_id, _ = _resolve_validated_classroom_id(db, uid, user_type, classroom_id)
    if c_id == -1:
        c_id = None
    db.revision_notes.insert_one({
        "uploader_id": uid,
        "uploader_role": user_type,
        "subject_name": subject_name,
        "title": title,
        "description": description,
        "content_type": content_type,
        "note_content": note_content,
        "note_type": note_type,
        "file_path": file_meta["file_path"],
        "file_name": file_meta["file_name"],
        "file_size": file_meta["file_size"],
        "file_mime": file_meta["file_mime"],
        "classroom_id": c_id,
        "downloads_count": 0,
        "created_at": now_str(),
    })

    if c_id:
        flash(f'Revision Note "{title}" saved and shared with your classroom! 🏫📚', "success")
    else:
        flash(f'Revision Note "{title}" saved to your private notes! 🔒📚', "success")
    return redirect(url_for("revision_notes", subject=subject_name))


@router.route("/revision-notes/<note_id>/download")
@login_required
def download_revision_note(note_id):
    uid = session["user_id"]
    n_oid = to_object_id(note_id)
    db = get_db()
    has_access, note = check_revision_note_access(db, note_id, uid)
    if not has_access or not note:
        flash("Revision note not found or access denied.", "danger")
        return redirect(url_for("revision_notes"))

    if n_oid:
        db.revision_notes.update_one({"_id": n_oid}, {"$inc": {"downloads_count": 1}})

    upload_folder = resolve_upload_folder()
    filepath = note.get("file_path", "")
    if filepath and not (".." in filepath or filepath.startswith("/") or filepath.startswith("\\")):
        directory = os.path.join(upload_folder, os.path.dirname(filepath))
        filename = os.path.basename(filepath)

        try:
            if os.path.commonpath([os.path.abspath(directory), os.path.abspath(upload_folder)]) == os.path.abspath(upload_folder):
                full_path = os.path.join(directory, filename)
                if os.path.exists(full_path):
                    download_name = note.get("file_name") or filename
                    return send_from_directory(
                        directory,
                        filename,
                        as_attachment=True,
                        download_name=download_name,
                    )
        except Exception:
            pass

    note_body = note.get("note_content") or note.get("description") or "Revision note content."
    file_content = f"{note['title']}\nSubject: {note['subject_name']}\nType: {note['note_type']}\nAuthor: {note['uploader_name']}\nDate: {note['created_at']}\n\n{'='*50}\n\n{note_body}"
    clean_name = re.sub(r"[^a-zA-Z0-9_-]", "_", note["title"])[:40]
    filename = f"{clean_name}_Revision_Notes.txt"
    response = make_response(file_content.encode("utf-8"))
    response.headers["Content-Type"] = "text/plain; charset=utf-8"
    response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


@router.route("/revision-notes/<note_id>/preview")
@login_required
def preview_revision_note(note_id):
    uid = session["user_id"]
    db = get_db()
    has_access, note = check_revision_note_access(db, note_id, uid)
    if not has_access or not note:
        flash("Revision note not found or access denied.", "danger")
        return redirect(url_for("revision_notes"))

    upload_folder = resolve_upload_folder()
    filepath = note.get("file_path", "")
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
                        mimetype=note["file_mime"] if note.get("file_mime") else None,
                    )
        except Exception:
            pass

    note_body = note.get("note_content") or note.get("description") or "Revision note content."
    file_content = f"Title: {note['title']}\nSubject: {note['subject_name']}\nType: {note['note_type']}\nAuthor: {note['uploader_name']}\n\n{note_body}"
    response = make_response(file_content.encode("utf-8"))
    response.headers["Content-Type"] = "text/plain; charset=utf-8"
    return response


@router.route("/revision-notes/<note_id>/view")
@login_required
def view_revision_note_json(note_id):
    uid = str(session["user_id"])
    db = get_db()
    has_access, note = check_revision_note_access(db, note_id, uid)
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
            "can_edit": (str(note["uploader_id"]) == uid),
            "class_name": note["class_name"],
            "classroom_id": note["classroom_id"],
            "file_name": note["file_name"],
            "file_size": note["file_size"],
            "created_at": note["created_at"],
            "downloads_count": note["downloads_count"],
        },
    })


@router.route("/revision-notes/<note_id>/edit", methods=["POST"])
@login_required
def edit_revision_note(note_id):
    """Allow the uploader to edit a revision note's content, attachment, metadata, and visibility."""
    uid = to_object_id(session["user_id"])
    user_type = session.get("user_type", "student")
    n_oid = to_object_id(note_id)
    db = get_db()
    note = db.revision_notes.find_one({"_id": n_oid}) if n_oid else None
    if not note or note.get("uploader_id") != uid:
        flash("You do not have permission to edit this revision note.", "danger")
        return redirect(url_for("revision_notes"))

    title = request.form.get("title", "").strip()
    subject_name = request.form.get("subject_name", "").strip()
    note_type = request.form.get("note_type", note.get("note_type") or "Lecture Notes").strip()
    description = request.form.get("description", "").strip()
    content_type = request.form.get("content_type", note.get("content_type") or "manual").strip().lower()
    note_content = request.form.get("note_content", "").strip()
    classroom_id_raw = request.form.get("classroom_id", "").strip()

    if not title or not subject_name:
        flash("Title and subject name are required.", "warning")
        return redirect(url_for("revision_notes"))

    c_id, _ = _resolve_validated_classroom_id(db, uid, user_type, classroom_id_raw)
    if c_id == -1:
        flash("Selected classroom is invalid or you are not a member.", "danger")
        return redirect(url_for("revision_notes"))

    file = request.files.get("file")
    has_new_file = file is not None and bool(file.filename and file.filename.strip())

    file_path = note.get("file_path") or ""
    file_name = note.get("file_name") or ""
    file_size = note.get("file_size") or 0
    file_mime = note.get("file_mime") or ""

    if has_new_file:
        ok, err_msg, file_meta = _save_revision_note_file(file)
        if not ok:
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
        flash("Please provide note text content or an uploaded file.", "warning")
        return redirect(url_for("revision_notes"))

    db.revision_notes.update_one(
        {"_id": n_oid, "uploader_id": uid},
        {
            "$set": {
                "title": title,
                "subject_name": subject_name,
                "note_type": note_type,
                "description": description,
                "content_type": content_type,
                "note_content": note_content,
                "classroom_id": c_id,
                "file_path": file_path,
                "file_name": file_name,
                "file_size": file_size,
                "file_mime": file_mime,
            }
        },
    )

    scope_msg = "shared with classroom" if c_id else "set to Private"
    flash(f'Revision Note "{title}" updated ({scope_msg})! ✨', "success")
    return redirect(url_for("revision_notes", subject=subject_name))


@router.route("/revision-notes/<note_id>/visibility", methods=["POST"])
@login_required
def update_revision_note_visibility(note_id):
    """Toggle or change a revision note's visibility between Private and a Classroom."""
    uid = to_object_id(session["user_id"])
    user_type = session.get("user_type", "student")
    is_json = request.is_json or request.headers.get("X-Requested-With") == "fetch"
    n_oid = to_object_id(note_id)

    db = get_db()
    note = db.revision_notes.find_one({"_id": n_oid}) if n_oid else None
    if not note:
        if is_json:
            return jsonify({"ok": False, "error": "Revision note not found."}), 404
        flash("Revision note not found.", "danger")
        return redirect(url_for("revision_notes"))

    cls_doc = (
        db.classrooms.find_one({"_id": note.get("classroom_id")}, {"faculty_id": 1})
        if note.get("classroom_id")
        else None
    )

    data = request.get_json(silent=True) if request.is_json else request.form
    raw_cid = str((data or {}).get("classroom_id", "")).strip()

    is_owner = note.get("uploader_id") == uid
    is_class_faculty = bool(cls_doc and cls_doc.get("faculty_id") == uid)

    if not is_owner and not (is_class_faculty and (raw_cid == "" or raw_cid.lower() == "private")):
        if is_json:
            return jsonify({"ok": False, "error": "Permission denied."}), 403
        flash("You do not have permission to change visibility of this note.", "danger")
        return redirect(url_for("revision_notes"))

    c_id, class_name = _resolve_validated_classroom_id(db, uid, user_type, raw_cid)
    if c_id == -1:
        if is_json:
            return jsonify({"ok": False, "error": "Invalid classroom selected."}), 400
        flash("Selected classroom is invalid or unauthorized.", "danger")
        return redirect(url_for("revision_notes"))

    db.revision_notes.update_one({"_id": n_oid}, {"$set": {"classroom_id": c_id}})

    if is_json:
        return jsonify({
            "ok": True,
            "note_id": str(n_oid),
            "classroom_id": str(c_id) if c_id else None,
            "class_name": class_name or "",
            "is_private": c_id is None,
        })

    if c_id:
        flash(f'Note visibility updated: shared with {class_name}! 🏫', "success")
    else:
        flash("Note visibility updated: now Private (only visible to you). 🔒", "info")
    return redirect(url_for("revision_notes"))


@router.route("/revision-notes/<note_id>/delete", methods=["POST"])
@login_required
def delete_revision_note(note_id):
    uid = to_object_id(session["user_id"])
    n_oid = to_object_id(note_id)
    db = get_db()
    note = db.revision_notes.find_one({"_id": n_oid}) if n_oid else None
    if not note:
        flash("Revision note not found.", "danger")
        return redirect(url_for("revision_notes"))

    cls_doc = (
        db.classrooms.find_one({"_id": note.get("classroom_id")}, {"faculty_id": 1})
        if note.get("classroom_id")
        else None
    )
    can_delete = (note.get("uploader_id") == uid) or (cls_doc and cls_doc.get("faculty_id") == uid)
    if not can_delete:
        flash("You do not have permission to delete this note.", "danger")
        return redirect(url_for("revision_notes"))

    _remove_note_file_if_present(note.get("file_path") or "")
    db.revision_notes.delete_one({"_id": n_oid})

    flash("Revision note removed successfully.", "info")
    return redirect(url_for("revision_notes"))
