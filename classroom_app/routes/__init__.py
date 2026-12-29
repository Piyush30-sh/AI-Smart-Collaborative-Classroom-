"""Route registration for all feature domains."""

from classroom_app.routes import (
    auth,
    classrooms,
    dashboard,
    notifications,
    planner,
    quizzes,
    revision_notes,
    settings,
    students,
    tests,
    vclass,
)

ALL_ROUTERS = (
    auth.router,
    dashboard.router,
    students.router,
    revision_notes.router,
    classrooms.router,
    planner.router,
    quizzes.router,
    tests.router,
    vclass.router,
    notifications.router,
    settings.router,
)


def register_routes(app) -> None:
    """Bind all domain routers to the Flask application instance."""
    for router in ALL_ROUTERS:
        router.init_app(app)
