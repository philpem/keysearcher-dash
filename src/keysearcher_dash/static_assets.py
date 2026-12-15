"""Content-versioned URLs for the dashboard's public static assets.

Static files are hashed once when the application starts. Templates append the
short content digest as a query parameter, so browsers can retain an immutable
asset for a long period without serving stale CSS after a deployment.
"""

import hashlib
from pathlib import Path

from flask import Flask, current_app, request, url_for

_DIGEST_HEX_LENGTH = 16
_EXTENSION_KEY = "keysearcher_static_asset_versions"


def init_static_asset_urls(app: Flask) -> None:
    """Install a Jinja helper which emits content-versioned static URLs."""

    if app.static_folder is None:
        raise RuntimeError("application static folder is not configured")

    static_root = Path(app.static_folder)
    versions = {
        path.relative_to(static_root).as_posix(): hashlib.sha256(
            path.read_bytes()
        ).hexdigest()[:_DIGEST_HEX_LENGTH]
        for path in static_root.rglob("*")
        if path.is_file()
    }
    app.extensions[_EXTENSION_KEY] = versions

    def static_asset_url(filename: str) -> str:
        """Return the static URL for one startup-indexed asset."""

        try:
            version = versions[filename]
        except KeyError as error:
            raise RuntimeError(f"unknown static asset: {filename}") from error
        return url_for("static", filename=filename, v=version)

    app.jinja_env.globals["static_asset_url"] = static_asset_url


def request_has_current_static_version() -> bool:
    """Return whether this static request carries its exact content digest."""

    if request.endpoint != "static" or request.view_args is None:
        return False
    filename = request.view_args.get("filename")
    if not isinstance(filename, str):
        return False
    versions: dict[str, str] = current_app.extensions[_EXTENSION_KEY]
    return request.args.get("v") == versions.get(filename)
