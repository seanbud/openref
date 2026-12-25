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

import logging
import os.path
import sys

from PyQt6 import QtCore, QtGui
from PyQt6.QtCore import Qt

from beeref import commands, widgets
from beeref import fileio
from beeref.items import BeePixmapItem

logger = logging.getLogger(__name__)


class MainControlsMixin:
    """Basic controls shared by the main view and the welcome overlay:

    * Right-click menu
    * Dropping files
    * Moving the window without title bar
    """

    def init_main_controls(self, main_window):
        self.main_window = main_window
        # Native context-menu events fire on press on some macOS input
        # devices. Mouse release below is the single source of truth so a
        # right-drag can never be interrupted by a menu.
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
        self.setAcceptDrops(True)
        self.movewin_active = False
        self.right_window_drag_active = False
        self.right_window_dragged = False
        self.right_click_pending = False
        self._right_restore_on_drag = False

    def on_action_movewin_mode(self):
        if self.movewin_active:
            # Pressing the same shortcut again should end the action
            self.exit_movewin_mode()
        else:
            self.enter_movewin_mode()

    @property
    def viewport_or_self(self):
        if hasattr(self, 'viewport'):
            return self.viewport()
        return self

    def enter_movewin_mode(self):
        logger.debug('Entering movewin mode')
        self.setMouseTracking(True)
        self.movewin_active = True
        self.viewport_or_self.setCursor(Qt.CursorShape.SizeAllCursor)
        self.event_start = QtCore.QPointF(self.cursor().pos())
        if hasattr(self, 'disable_mouse_events'):
            self.disable_mouse_events()

    def exit_movewin_mode(self):
        logger.debug('Exiting movewin mode')
        self.setMouseTracking(False)
        self.movewin_active = False
        self.viewport_or_self.unsetCursor()
        if hasattr(self, 'enable_mouse_events'):
            self.enable_mouse_events()

    def dragEnterEvent(self, event):
        mimedata = event.mimeData()
        logger.debug(f'Drag enter event: {mimedata.formats()}')
        if mimedata.hasUrls():
            event.acceptProposedAction()
        elif mimedata.hasImage():
            event.acceptProposedAction()
        else:
            msg = 'Attempted drop not an image or image too big'
            logger.info(msg)
            if hasattr(self.control_target, 'show_feedback'):
                self.control_target.show_feedback(msg, '!', duration=2400)
            else:
                widgets.BeeNotification(self.control_target, msg)

    def dragMoveEvent(self, event):
        event.acceptProposedAction()

    def dropEvent(self, event):
        mimedata = event.mimeData()
        logger.debug(f'Handling file drop: {mimedata.formats()}')
        pos = QtCore.QPoint(round(event.position().x()),
                            round(event.position().y()))
        if mimedata.hasUrls():
            logger.debug(f'Found dropped urls: {mimedata.urls()}')
            if not self.control_target.scene.items():
                # Check if we have a bee file we can open directly
                path = mimedata.urls()[0]
                if path.isLocalFile():
                    local_path = os.path.normpath(path.toLocalFile())
                    if fileio.is_bee_file(local_path):
                        self.control_target.open_from_file(local_path)
                        return
            self.control_target.do_insert_images(mimedata.urls(), pos)
        elif mimedata.hasImage():
            img = QtGui.QImage(mimedata.imageData())
            item = BeePixmapItem(img)
            prepare = getattr(
                self.control_target, 'prepare_pasted_image', None)
            if prepare is not None:
                prepare(item)
            pos = self.control_target.mapToScene(pos)
            self.control_target.undo_stack.push(
                commands.InsertItems(self.control_target.scene, [item], pos))
        else:
            logger.info('Drop not an image')

    def mousePressEventMainControls(self, event):
        if self.movewin_active:
            self.exit_movewin_mode()
            event.accept()
            return True

        target = self.control_target
        fullscreen = bool(target.parent.isFullScreen())
        locked = getattr(target, 'window_position_locked', False)
        if event.button() == Qt.MouseButton.RightButton:
            # A right click is only resolved after release. It becomes a
            # window drag after a deliberate movement, otherwise it opens the
            # context menu. This also avoids tearing Windows fullscreen down
            # for a simple context-menu click.
            self.right_click_pending = True
            self._right_restore_on_drag = (
                fullscreen and not locked and sys.platform.startswith('win'))
            self.right_window_drag_active = not fullscreen and not locked
            self.right_window_dragged = False
            self.event_start = event.globalPosition()
            self._right_window_origin = self.main_window.pos()
            event.accept()
            return True

        action, inverted =\
            self.control_target.keyboard_settings.mouse_action_for_event(event)
        if action == 'movewindow':
            self.enter_movewin_mode()
            event.accept()
            return True

    def mouseMoveEventMainControls(self, event):
        if self.right_click_pending:
            current = event.globalPosition().toPoint()
            delta = current - self.event_start.toPoint()
            if delta.manhattanLength() >= 4:
                self.right_window_dragged = True
                if self._right_restore_on_drag:
                    from beeref.actions import actions

                    target = self.control_target
                    cursor_global = current
                    canvas_point = target.mapToScene(
                        target.viewport().mapFromGlobal(cursor_global))
                    fullscreen_action = actions.actions['fullscreen'].qaction
                    target._fullscreen_drag_restore = True
                    try:
                        if (fullscreen_action
                                and fullscreen_action.isChecked()):
                            fullscreen_action.setChecked(False)
                        else:
                            target.parent.showNormal()
                    finally:
                        target._fullscreen_drag_restore = False
                    target._fullscreen_anchor = (canvas_point,
                                                 cursor_global)
                    target._fullscreen_anchor_timer.start(450)
                    centered = cursor_global - self.main_window.rect().center()
                    self.main_window.move(centered)
                    target._restore_global_canvas_anchor(
                        canvas_point, cursor_global)
                    QtCore.QTimer.singleShot(
                        0, lambda: target._restore_global_canvas_anchor(
                            canvas_point, cursor_global))
                    self._right_restore_on_drag = False
                    self.right_window_drag_active = True
                    self._right_window_origin = self.main_window.pos()
                    self.event_start = event.globalPosition()
                    delta = QtCore.QPoint()
                if self.right_window_drag_active:
                    self.viewport_or_self.setCursor(
                        Qt.CursorShape.SizeAllCursor)
            if self.right_window_drag_active and self.right_window_dragged:
                self.main_window.move(self._right_window_origin + delta)
            event.accept()
            return True
        if self.movewin_active:
            pos = self.mapToGlobal(event.position())
            delta = pos - self.event_start
            self.event_start = pos
            self.main_window.move(self.main_window.x() + int(delta.x()),
                                  self.main_window.y() + int(delta.y()))
            event.accept()
            return True

    def contextMenuEvent(self, event):
        """Suppress platform-native press-time context-menu dispatch."""

        event.accept()

    def mouseReleaseEventMainControls(self, event):
        if self.right_click_pending:
            was_dragged = self.right_window_dragged
            self.right_click_pending = False
            self.right_window_drag_active = False
            self.right_window_dragged = False
            self._right_restore_on_drag = False
            self.viewport_or_self.unsetCursor()
            if not was_dragged:
                point = event.position().toPoint()
                if self is not self.control_target:
                    point = self.mapTo(self.control_target, point)
                self.control_target.on_context_menu(point)
            event.accept()
            return True
        if self.movewin_active:
            self.exit_movewin_mode()
            event.accept()
            return True

    def keyPressEventMainControls(self, event):
        if self.movewin_active:
            self.exit_movewin_mode()
            event.accept()
            return True
