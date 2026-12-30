"""Shared Flask extensions initialized across the application."""

from flask_pymongo import PyMongo
from flask_socketio import SocketIO

mongo = PyMongo()
socketio = SocketIO(cors_allowed_origins="*", async_mode="threading")
