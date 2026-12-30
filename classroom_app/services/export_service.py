"""Analytics dataset export helpers."""

from classroom_app.utils.mongo_helpers import to_object_id


def build_export_dataframe(uid, dataset: str, db):
    """Return a pandas DataFrame for a supported export dataset."""
    import pandas as pd
    user_oid = to_object_id(uid)
    if not user_oid:
        return pd.DataFrame()

    if dataset == "sessions":
        rows = list(
            db.study_sessions.find(
                {"user_id": user_oid},
                {"_id": 0, "date": 1, "subject": 1, "hours": 1},
            ).sort("date", 1)
        )
        return pd.DataFrame(rows, columns=["date", "subject", "hours"]) if rows else pd.DataFrame(columns=["date", "subject", "hours"])

    if dataset == "tasks":
        rows = list(
            db.tasks.find(
                {"user_id": user_oid},
                {"_id": 0, "task_name": 1, "subject": 1, "deadline": 1, "status": 1, "created_at": 1},
            ).sort("deadline", 1)
        )
        cols = ["task_name", "subject", "deadline", "status", "created_at"]
        return pd.DataFrame(rows, columns=cols) if rows else pd.DataFrame(columns=cols)

    if dataset == "schedules":
        rows = list(
            db.schedules.find(
                {"user_id": user_oid},
                {"_id": 0, "date": 1, "subject": 1, "study_hours": 1, "completed": 1},
            ).sort("date", 1)
        )
        cols = ["date", "subject", "study_hours", "completed"]
        return pd.DataFrame(rows, columns=cols) if rows else pd.DataFrame(columns=cols)

    pipeline = [
        {"$match": {"user_id": user_oid}},
        {"$group": {"_id": "$date", "total_hours": {"$sum": {"$ifNull": ["$hours", 0]}}}},
        {"$sort": {"_id": 1}},
        {"$project": {"_id": 0, "date": "$_id", "total_hours": {"$round": ["$total_hours", 2]}}},
    ]
    rows = list(db.study_sessions.aggregate(pipeline))
    return pd.DataFrame(rows, columns=["date", "total_hours"]) if rows else pd.DataFrame(columns=["date", "total_hours"])
