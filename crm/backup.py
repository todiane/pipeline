# crm/backup.py
"""Builds the "Download backup" zip: the whole database plus uploaded screenshots.

The folders inside match the data folder, so restoring means closing Pipeline and
copying them back over it. secret_key.txt is left out: it is not needed to
restore, and leaving it out means everyone is simply asked to log in again.
"""
import sqlite3
import tempfile
import zipfile
from pathlib import Path

from django.conf import settings
from django.db import connection


def build_backup():
    """Return an open temporary file holding the zip. It deletes itself on close."""
    out = tempfile.TemporaryFile()
    try:
        with tempfile.TemporaryDirectory() as tmp, zipfile.ZipFile(
            out, "w", zipfile.ZIP_DEFLATED
        ) as archive:
            # SQLite's own backup, not a file copy: it is safe while Pipeline or
            # the Claude connector is writing.
            snapshot = Path(tmp) / "db.sqlite3"
            target = sqlite3.connect(snapshot)
            try:
                connection.ensure_connection()
                connection.connection.backup(target)
            finally:
                target.close()
            archive.write(snapshot, "db/db.sqlite3")

            media = Path(settings.MEDIA_ROOT)
            for path in sorted(media.rglob("*")):
                if path.is_file():
                    archive.write(path, Path("media") / path.relative_to(media))
        out.seek(0)
        return out
    except BaseException:
        out.close()
        raise
