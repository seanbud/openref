# This file is part of BeeRef.
#
# BeeRef is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# BeeRef is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with BeeRef.  If not, see <https://www.gnu.org/licenses/>.

"""BeeRef's native file format is using SQLite. Embedded files are
stored in an sqlar table so that they can be extracted using sqlite's
archive command line option.

For more info, see:

https://www.sqlite.org/appfileformat.html
https://www.sqlite.org/sqlar.html
"""

import json
import logging
import os
import pathlib
import shutil
import sqlite3
import tempfile

from PyQt6 import QtCore, QtGui

from beeref import constants
from beeref.items import BeePixmapItem, BeeErrorItem
from .errors import BeeFileIOError, IMG_LOADING_ERROR_MSG
from .schema import (SCHEMA, USER_VERSION, MIGRATIONS, APPLICATION_ID,
                     LEGACY_APPLICATION_ID)

logger = logging.getLogger(__name__)

_READONLY_SNAPSHOT_ERRORS = (
    'disk i/o error',
    'database is locked',
    'locking protocol',
)


def _normalize_windows_extended_path(path_str):
    if path_str[:8].upper() == '\\\\?\\UNC\\':
        return '\\\\' + path_str[8:]
    if (path_str.startswith('\\\\?\\')
            and len(path_str) >= 6
            and path_str[5] == ':'):
        return path_str[4:]
    return path_str


def path_to_sqlite_uri(filename, readonly=False):
    """Convert a filesystem path into a SQLite-compatible file URI."""
    if (isinstance(filename, pathlib.PurePath)
            and not isinstance(filename, pathlib.Path)):
        raw = _normalize_windows_extended_path(str(filename))
        path = type(filename)(raw)
    else:
        raw = _normalize_windows_extended_path(os.fspath(filename))
        path = pathlib.Path(os.path.abspath(raw))

    uri = path.as_uri()
    if uri.startswith('file://') and not uri.startswith('file:///'):
        # SQLite rejects non-empty URI authorities (such as UNC hosts from
        # Path.as_uri()) and treats //localhost/... as a local path. Four
        # slashes provide an empty authority with a //server/share/... path.
        uri = f'file:////{uri[len("file://"):]}'
    if readonly:
        uri = f'{uri}?mode=ro'
    return uri


def _is_readonly_snapshot_error(error):
    message = str(error).lower()
    return any(marker in message for marker in _READONLY_SNAPSHOT_ERRORS)


def is_bee_file(path):
    """Check whether the file at the given path is a bee file."""

    return os.path.splitext(path)[1].lower() in ('.bee', '.openref')


def is_legacy_board(path):
    return os.path.splitext(path)[1].lower() == '.bee'


def handle_sqlite_errors(func):
    def wrapper(self, *args, **kwargs):
        try:
            func(self, *args, **kwargs)
        except Exception as e:
            logger.exception(f'Error while reading/writing {self.filename}')
            try:
                # Try to roll back transaction if there is any
                if (hasattr(self, '_connection')
                        and self._connection.in_transaction):
                    self.ex('ROLLBACK')
                    logger.debug('Transaction rolled back')
            except sqlite3.Error:
                pass
            self._close_connection()
            if self.worker:
                self.worker.finished.emit(self.filename, [str(e)])
            else:
                raise BeeFileIOError(msg=str(e), filename=self.filename) from e

    return wrapper


class SQLiteIO:

    def __init__(self, filename, scene, create_new=False, readonly=False,
                 worker=None):
        self.scene = scene
        self.create_new = create_new
        self.filename = filename
        self.readonly = readonly
        self.worker = worker
        self.retry = False
        self._using_local_snapshot = False

    def __del__(self):
        self._close_connection()

    def _close_connection(self):
        if hasattr(self, '_connection'):
            self._connection.close()
            delattr(self, '_connection')
        if hasattr(self, '_cursor'):
            delattr(self, '_cursor')
        if hasattr(self, '_tmpdir'):
            self._tmpdir.cleanup()
            delattr(self, '_tmpdir')
        self._using_local_snapshot = False

    def _open_local_snapshot(self):
        """Copy a readonly board to a local temp directory and open it."""
        self._close_connection()
        self._tmpdir = tempfile.TemporaryDirectory(prefix=constants.APPNAME)
        tmpname = os.path.join(self._tmpdir.name, 'import.openref')
        shutil.copyfile(self.filename, tmpname)
        self._using_local_snapshot = True
        self._connection = sqlite3.connect(
            path_to_sqlite_uri(tmpname, readonly=False), uri=True)
        self._cursor = self._connection.cursor()

    def _establish_connection(self):
        if not os.path.exists(self.filename) and not self.readonly:
            self.create_new = True
        if (self.create_new
                and not self.readonly
                and os.path.exists(self.filename)):
            os.remove(self.filename)

        if self.create_new:
            self.scene.clear_save_ids()

        uri = path_to_sqlite_uri(self.filename, readonly=self.readonly)
        try:
            self._connection = sqlite3.connect(uri, uri=True)
            self._cursor = self._connection.cursor()
            if not self.create_new:
                self._migrate()
        except sqlite3.OperationalError as error:
            if (self.readonly
                    and not self._using_local_snapshot
                    and _is_readonly_snapshot_error(error)
                    and os.path.isfile(self.filename)):
                logger.warning(
                    'SQLite locking/IO error opening %s directly (%s); '
                    'retrying via local temporary snapshot',
                    self.filename, error)
                self._open_local_snapshot()
                if not self.create_new:
                    self._migrate()
            else:
                raise

    def _migrate(self):
        """Migrate database if necessary."""

        version = self.fetchone('PRAGMA user_version')[0]
        application_id = self.fetchone('PRAGMA application_id')[0]
        if application_id not in (0, APPLICATION_ID, LEGACY_APPLICATION_ID):
            raise ValueError('This is not an OpenRef or BeeRef board.')
        logger.debug(f'Found bee file version: {version}')
        if version > USER_VERSION:
            raise ValueError(
                'This board requires a newer version of OpenRef. '
                'Please update OpenRef to open it.')
        if version == USER_VERSION:
            logger.debug('Version ok; no migrations necessary')
            return

        if self.readonly and not self._using_local_snapshot:
            # Import/migrate a snapshot, never the user's original board.
            self._tmpdir = tempfile.TemporaryDirectory(
                prefix=constants.APPNAME)
            tmpname = os.path.join(self._tmpdir.name, 'import.openref')
            migrated = sqlite3.connect(tmpname)
            try:
                self._connection.backup(migrated)
            except Exception:
                migrated.close()
                raise
            self._connection.close()
            self._connection = migrated
            self._cursor = migrated.cursor()
            self._using_local_snapshot = True

        self.ex('BEGIN TRANSACTION')
        for i in range(version, USER_VERSION):
            logger.debug(f'Migrating from version {i} to {i + 1}...')
            for migration in MIGRATIONS[i + 1]:
                self.ex(migration)
        self.write_meta()
        self.connection.commit()
        logger.debug('Migration finished')

    @property
    def connection(self):
        if not hasattr(self, '_connection'):
            self._establish_connection()
        return self._connection

    @property
    def cursor(self):
        if not hasattr(self, '_cursor'):
            self._establish_connection()
        return self._cursor

    def ex(self, *args, **kwargs):
        return self.cursor.execute(*args, **kwargs)

    def exmany(self, *args, **kwargs):
        return self.cursor.executemany(*args, **kwargs)

    def fetchone(self, *args, **kwargs):
        self.ex(*args, **kwargs)
        return self.cursor.fetchone()

    def fetchall(self, *args, **kwargs):
        self.ex(*args, **kwargs)
        return self.cursor.fetchall()

    def write_meta(self):
        self.ex('PRAGMA application_id=%s' % APPLICATION_ID)
        self.ex('PRAGMA user_version=%s' % USER_VERSION)
        self.ex('PRAGMA foreign_keys=ON')

    def create_schema_on_new(self):
        if self.create_new:
            self.write_meta()
            for schema in SCHEMA:
                self.ex(schema)

    @handle_sqlite_errors
    def read(self):
        canvas = self.fetchone(
            'SELECT used_x, used_y, used_width, used_height '
            'FROM canvas WHERE id=1')
        if canvas and hasattr(self.scene, 'set_used_space_rect'):
            self.scene.set_used_space_rect(QtCore.QRectF(*canvas))
        rows = self.fetchall(
            'SELECT items.id, type, x, y, z, scale, rotation, flip, '
            'items.data, sqlar.data '
            'FROM sqlar JOIN items on sqlar.item_id = items.id')
        # Avoid OUTER JOIN for performance reasons; fetch text items
        # separately instead
        rows.extend(self.fetchall(
            'SELECT items.id, type, x, y, z, scale, rotation, flip, '
            ' items.data, null as data '
            'FROM items '
            'WHERE items.type IN ("text", "path", "group")'))
        if self.worker:
            self.worker.begin_processing.emit(len(rows))

        for i, row in enumerate(rows):
            data = {
                'save_id': row[0],
                'type': row[1],
                'x': row[2],
                'y': row[3],
                'z': row[4],
                'scale': row[5],
                'rotation': row[6],
                'flip': row[7],
                'data': json.loads(row[8]),
            }

            if data['type'] == 'pixmap':
                item = BeePixmapItem(QtGui.QImage())
                item.pixmap_from_bytes(row[9])
                if item.pixmap().isNull():
                    item = data['data']['text'] = (
                        f'Image could not be loaded: {item.filename}\n'
                        + IMG_LOADING_ERROR_MSG)
                    data['type'] = BeeErrorItem.TYPE
                data['item'] = item

            self.scene.add_item_later(data)

            if self.worker:
                logger.trace(f'Emit progress: {i}')
                self.worker.progress.emit(i)
                if self.worker.canceled:
                    self.worker.finished.emit('', [])
                    return
                # Give main thread time to process items:
                self.worker.msleep(10)
        if self.worker:
            self.worker.finished.emit(self.filename, [])

    @handle_sqlite_errors
    def write(self):
        if self.readonly:
            raise sqlite3.OperationalError(
                'Attempt to write to a readonly database')
        previous_ids = [(item, item.save_id)
                        for item in self.scene.items_for_save()]
        try:
            if (not self.create_new and not self.readonly
                    and not os.path.exists(self.filename)):
                self.create_new = True
            self.create_schema_on_new()
            self.write_data()
        except Exception:
            for item, save_id in previous_ids:
                item.save_id = save_id
            raise

    def write_data(self):
        if hasattr(self.scene, 'used_space_rect'):
            rect = self.scene.used_space_rect
            self.ex(
                'INSERT INTO canvas '
                '(id, used_x, used_y, used_width, used_height) '
                'VALUES (1, ?, ?, ?, ?) '
                'ON CONFLICT(id) DO UPDATE SET '
                'used_x=excluded.used_x, used_y=excluded.used_y, '
                'used_width=excluded.used_width, '
                'used_height=excluded.used_height',
                (rect.x(), rect.y(), rect.width(), rect.height()))
        to_delete = {row[0] for row in self.fetchall('SELECT id from ITEMS')}
        # We don't want to touch existing items that are displayed as errors:
        keep = {item.original_save_id
                for item in self.scene.items_by_type(BeeErrorItem.TYPE)}
        logger.debug(f'Not saving error items: {keep}')
        to_delete = to_delete - keep

        to_save = list(self.scene.items_for_save())
        if self.worker:
            self.worker.begin_processing.emit(len(to_save))
        for i, item in enumerate(to_save):
            logger.debug(f'Saving {item} with id {item.save_id}')
            if item.save_id:
                self.update_item(item)
                to_delete.remove(item.save_id)
            else:
                self.insert_item(item)
            if self.worker:
                self.worker.progress.emit(i)
                if self.worker.canceled:
                    break
        num_deleted = len(to_delete)
        self.delete_items(to_delete)
        self.connection.commit()
        if num_deleted > 10:
            self.ex('VACUUM')
        if self.worker:
            self.worker.finished.emit(self.filename, [])

    def delete_items(self, to_delete):
        to_delete = [(pk,) for pk in to_delete]
        self.exmany('DELETE FROM items WHERE id=?', to_delete)
        self.exmany('DELETE FROM sqlar WHERE item_id=?', to_delete)

    def insert_item(self, item):
        data = item.get_extra_save_data()
        if getattr(item, 'group_id', None):
            data['group_id'] = item.group_id
        self.ex(
            'INSERT INTO items (type, x, y, z, scale, rotation, flip, '
            'data) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
            (item.TYPE, item.pos().x(), item.pos().y(), item.zValue(),
             item.scale(), item.rotation(), item.flip(),
             json.dumps(data)))
        item.save_id = self.cursor.lastrowid

        if hasattr(item, 'pixmap_to_bytes'):
            pixmap, imgformat = item.pixmap_to_bytes()
            name = item.get_filename_for_export(imgformat)
            self.ex(
                'INSERT INTO sqlar (item_id, name, mode, sz, data) '
                'VALUES (?, ?, ?, ?, ?)',
                (item.save_id, name, 0o644, len(pixmap), pixmap))

    def update_item(self, item):
        """Update item data.

        We only update the item data, not the pixmap data, as pixmap
        data never changes and is also time-consuming to save.
        """
        data = item.get_extra_save_data()
        if getattr(item, 'group_id', None):
            data['group_id'] = item.group_id
        self.ex(
            'UPDATE items SET x=?, y=?, z=?, scale=?, rotation=?, flip=?, '
            'data=? '
            'WHERE id=?',
            (item.pos().x(), item.pos().y(), item.zValue(), item.scale(),
             item.rotation(), item.flip(),
             json.dumps(data),
             item.save_id))
