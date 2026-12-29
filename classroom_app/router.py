"""Lightweight domain router that preserves exact Flask endpoint names."""

from typing import Callable, List, Tuple, Dict, Any


class Router:
    """Collects Flask routes for a feature domain and binds them to an app."""

    def __init__(self, name: str):
        self.name = name
        self._routes: List[Tuple[str, Callable, Dict[str, Any]]] = []

    def route(self, rule: str, **options: Any) -> Callable:
        """Decorator matching `@app.route(...)` that registers the view on bind."""
        def decorator(func: Callable) -> Callable:
            self._routes.append((rule, func, options))
            return func
        return decorator

    def init_app(self, app) -> None:
        """Attach all collected routes onto the given Flask application."""
        for rule, func, options in self._routes:
            endpoint = options.pop("endpoint", func.__name__) if "endpoint" in options else func.__name__
            app.add_url_rule(rule, endpoint=endpoint, view_func=func, **options)
