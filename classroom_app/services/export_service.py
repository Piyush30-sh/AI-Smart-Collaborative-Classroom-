"""Analytics dataset export helpers."""

import pandas as pd


def build_export_dataframe(uid: int, dataset: str, conn):
    """Return a pandas DataFrame for a supported export dataset."""
    if dataset == "sessions":
        return pd.read_sql_query(
            "SELECT date, subject, hours FROM study_sessions WHERE user_id=? ORDER BY date",
            conn,
            params=(uid,),
        )
    if dataset == "tasks":
        return pd.read_sql_query(
            "SELECT task_name, subject, deadline, status, created_at FROM tasks WHERE user_id=? ORDER BY deadline",
            conn,
            params=(uid,),
        )
    if dataset == "schedules":
        return pd.read_sql_query(
            "SELECT date, subject, study_hours, completed FROM schedules WHERE user_id=? ORDER BY date",
            conn,
            params=(uid,),
        )

    return pd.read_sql_query(
        """SELECT date, ROUND(COALESCE(SUM(hours),0),2) AS total_hours
           FROM study_sessions WHERE user_id=?
           GROUP BY date ORDER BY date""",
        conn,
        params=(uid,),
    )
