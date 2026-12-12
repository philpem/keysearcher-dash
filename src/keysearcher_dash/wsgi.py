"""Gunicorn entry point for the production application image."""

from keysearcher_dash import create_app

application = create_app()
