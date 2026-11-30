"""
QuickRead AI Overlay — Stealth blurred floating question & reading assistant.
"""
import sys
import os
import ctypes
from typing import Optional

# Line 1: PerMonitorV2 DPI awareness BEFORE QApplication or mss
import re
user32 = ctypes.windll.user32
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)
user32.SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)
os.environ.setdefault(
    "QTWEBENGINE_CHROMIUM_FLAGS",
    "--no-sandbox --disable-blink-features=AutomationControlled"
)

from PyQt6.QtWidgets import (
    QApplication, QSystemTrayIcon, QMenu
)
from PyQt6.QtCore import Qt, QLockFile, QTimer, QPoint
from PyQt6.QtGui import QIcon, QPixmap, QColor, QPainter, QCursor, QScreen
from PIL import Image

from src.config import (
    APP_DATA_DIR, DEFAULT_IMAGE_PROMPT, DOT_SPARE_LIVES, MAX_SNIP_IMAGES,
    PASTE_ARM_TIMEOUT_MS, PASTE_DELAY_MS, TYPE_CHAR_INTERVAL_MS,
)
from src.capture import capture_active_monitor, get_cursor_phys_pos, hide_and_grab
from src.ai_backend import create_backend, AIBackend, extract_answer_only
from src.floating_ui import (
    FloatingBubble, PopupPanel, StarToggleButton,
    CopyPasteButton, DoneSnipButton, HideDotButton,
    ScopedOutsideClickHook, ScopedEscapeHook, TripleTapKeyHook,
    VK_H, VK_Z, normalize_text_for_typing, send_char,
)
from src.snip_overlay import SnipOverlay


def create_tray_icon_pixmap() -> QPixmap:
    pix = QPixmap(32, 32)
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setBrush(QColor(65, 70, 80))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.drawEllipse(2, 2, 28, 28)
    painter.setPen(QColor(230, 232, 238))
    painter.drawText(pix.rect(), Qt.AlignmentFlag.AlignCenter, "Q")
    painter.end()
    return pix


class QuickReadApp:
    def __init__(self, is_smoke_test: bool = False, backend: Optional[AIBackend] = None):
        self.is_smoke_test = is_smoke_test
        self.backend = backend if backend is not None else create_backend()
        self.card = PopupPanel(self.backend.widget())

        saved_pos = None
        if "dot_x" in self.card._state and "dot_y" in self.card._state:
            saved_pos = (self.card._state["dot_x"], self.card._state["dot_y"])

        self.bubble = FloatingBubble(init_pos=saved_pos)
        self.star_btn = StarToggleButton()
        self.copy_btn = CopyPasteButton()
        self.done_btn = DoneSnipButton()
        self.hide_btn = HideDotButton()
        self.card.set_anchor_bubble(self.bubble)
        self.card.set_star_button(self.star_btn)
        self.card.set_copy_button(self.copy_btn)
        self.card.set_hide_button(self.hide_btn)
        self.star_btn.toggled.connect(self._on_star_toggled)
        self.copy_btn.clicked.connect(self._on_copy_clicked)
        self.done_btn.clicked.connect(self.on_done_clicked)
        self.hide_btn.clicked.connect(self.hide_dot)
        self.bubble.moved.connect(lambda _x, _y: self._reposition_bubble_accessories())
        self.bubble.position_changed.connect(self._on_bubble_moved)

        self._active_snip: Optional[SnipOverlay] = None
        self._pending_snips: list[Image.Image] = []
        self._has_captured_once: bool = False
        self._reopen_lives: int = 0
        self._keep_answer_forever: bool = False
        self._dot_hidden: bool = False
        self._paste_armed: bool = False
        self._pending_type_text: str = ""
        self._typing_text: str = ""
        self._typing_index: int = 0
        self._typing_active: bool = False
        self._paste_timeout_timer = QTimer(self.bubble)
        self._paste_timeout_timer.setSingleShot(True)
        self._paste_timeout_timer.timeout.connect(self._cancel_armed_paste)
        self._paste_delay_timer = QTimer(self.bubble)
        self._paste_delay_timer.setSingleShot(True)
        self._paste_delay_timer.timeout.connect(self._perform_armed_paste)
        self._type_char_timer = QTimer(self.bubble)
        self._type_char_timer.setSingleShot(True)
        self._type_char_timer.timeout.connect(self._type_next_char)
        self._last_snip_image: Optional[Image.Image] = None
        self._last_snip_images: list[Image.Image] = []
        self._cached_answer: Optional[str] = None
        self._cleaned_up: bool = False
        # Snip stays locked until the startup login window is closed (web backend only).
        self._login_pending: bool = self.backend.requires_login and not is_smoke_test

        # Connect signals:
        # 1st dot click -> Snip (grants DOT_SPARE_LIVES); dot toggles card while lives > 0,
        # then clears answer and starts a new snip when lives == 0.
        self.bubble.clicked.connect(self.on_dot_clicked)
        self.backend.status_changed.connect(self.card.set_status)
        self.backend.answer_ready.connect(self._on_answer_ready)

        self._setup_tray()

        if not self.is_smoke_test:
            if not self._login_pending:
                self.backend.prewarm()

    def begin_login(self):
        if not self._login_pending:
            return
        self.card.set_status("Please log in to Google")
        self.backend.login_finished.connect(self._on_login_finished)
        self.backend.open_login_helper(modal=False)

    def _on_login_finished(self):
        if not self._login_pending:
            return
        self._login_pending = False
        self.backend.prewarm()
        self.card.set_status("Ready" if self.backend.is_logged_in() else "Not logged in - uploads may fail")

    def _reposition_bubble_accessories(self):
        self.star_btn.reposition_near_bubble(self.bubble)
        self.copy_btn.reposition_near_bubble(self.bubble)
        self.done_btn.reposition_near_bubble(self.bubble)
        self.hide_btn.reposition_near_bubble(
            self.bubble, copy_btn=self.copy_btn, done_btn=self.done_btn, star_btn=self.star_btn
        )

    def _current_answer_text(self) -> str:
        raw = (self.card.last_answer_text or "").strip()
        if not raw:
            area = self.card._find_scroll_area()
            if area is not None and hasattr(area, "toPlainText"):
                live = area.toPlainText().strip()
                if live and not live.startswith(("Sending ", "Thinking...")):
                    raw = live
        return extract_answer_only(raw)

    def _on_copy_clicked(self):
        if self._paste_armed or self._typing_active:
            self._cancel_armed_paste()
            return
        answer_only = normalize_text_for_typing(self._current_answer_text())
        if not answer_only:
            return
        self._pending_type_text = answer_only
        self._paste_armed = True
        self.copy_btn.set_armed(True)
        ScopedOutsideClickHook.register_mouseup_callback(self._on_global_mouse_up)
        self._paste_timeout_timer.start(PASTE_ARM_TIMEOUT_MS)

    def _cancel_armed_paste(self):
        self._paste_timeout_timer.stop()
        self._paste_delay_timer.stop()
        self._type_char_timer.stop()
        was_active = self._paste_armed or self._typing_active
        self._paste_armed = False
        self._typing_active = False
        self._pending_type_text = ""
        self._typing_text = ""
        self._typing_index = 0
        ScopedOutsideClickHook.unregister_mouseup_callback(self._on_global_mouse_up)
        ScopedEscapeHook.unregister_callback(self._cancel_armed_paste)
        if was_active:
            self.copy_btn.set_armed(False)

    def _on_global_mouse_up(self, global_pos: Optional[QPoint] = None):
        if not self._paste_armed:
            return
        pt = global_pos if global_pos is not None else QCursor.pos()
        if self.bubble.isVisible() and self.bubble.frameGeometry().contains(pt):
            self._cancel_armed_paste()
            return
        for ctrl in (self.copy_btn, self.star_btn, self.done_btn, self.hide_btn):
            if ctrl.isVisible() and ctrl.frameGeometry().contains(pt):
                return
        self._paste_armed = False
        self._paste_timeout_timer.stop()
        ScopedOutsideClickHook.unregister_mouseup_callback(self._on_global_mouse_up)
        if not self._pending_type_text:
            self.copy_btn.set_armed(False)
            return
        self._typing_text = self._pending_type_text
        self._pending_type_text = ""
        self._typing_index = 0
        self._typing_active = True
        ScopedEscapeHook.register_callback(self._cancel_armed_paste)
        self._paste_delay_timer.start(PASTE_DELAY_MS)

    def _perform_armed_paste(self):
        self._type_next_char()

    def _type_next_char(self):
        if not self._typing_active or self._typing_index >= len(self._typing_text):
            self._finish_typing()
            return
        ch = self._typing_text[self._typing_index]
        self._typing_index += 1
        send_char(ch)
        if not self._typing_active:
            return
        if self._typing_index >= len(self._typing_text):
            self._finish_typing()
        else:
            self._type_char_timer.start(TYPE_CHAR_INTERVAL_MS)

    def _finish_typing(self):
        self._type_char_timer.stop()
        if not self._typing_active:
            return
        self._typing_active = False
        self._typing_text = ""
        self._typing_index = 0
        ScopedEscapeHook.unregister_callback(self._cancel_armed_paste)
        self.copy_btn.flash_pasted()

    def _on_star_toggled(self, keep: bool):
        self._keep_answer_forever = bool(keep)
        if self._has_captured_once:
            self.card.set_lives(self._reopen_lives, DOT_SPARE_LIVES, keep_forever=self._keep_answer_forever)

    def _on_bubble_moved(self, x: int, y: int):
        self.card._state["dot_x"] = x
        self.card._state["dot_y"] = y
        self.card._save_state()
        self._reposition_bubble_accessories()

    def _setup_tray(self):
        app = QApplication.instance()
        self.tray = QSystemTrayIcon(QIcon(create_tray_icon_pixmap()), app)
        self.tray_menu = QMenu()

        locate_act = self.tray_menu.addAction("Show / Locate Dot")
        locate_act.triggered.connect(self._locate_dot)

        login_act = self.tray_menu.addAction("Google Login / Verify...")
        login_act.triggered.connect(lambda: self.backend.open_login_helper())

        self.tray_menu.addSeparator()
        quit_act = self.tray_menu.addAction("Quit")
        quit_act.triggered.connect(self.quit)

        self.tray.setContextMenu(self.tray_menu)
        if not self.is_smoke_test:
            self.tray.show()

    def _locate_dot(self):
        if self._dot_hidden:
            return
        screen = QApplication.primaryScreen()
        if screen:
            geo = screen.availableGeometry()
            self.bubble.move(geo.right() - 40, geo.center().y())
        self.bubble.show()
        self.bubble.raise_()
        self._reposition_bubble_accessories()
        self.hide_btn.show()

    def hide_dot(self):
        if self._dot_hidden:
            return
        self._cancel_armed_paste()
        if self._active_snip is not None:
            self._active_snip.hide()
            self._active_snip.deleteLater()
            self._active_snip = None
        self._dot_hidden = True
        self.card.hide()
        self.star_btn.hide()
        self.copy_btn.hide()
        self.done_btn.hide()
        self.hide_btn.hide()
        self.bubble.hide()
        TripleTapKeyHook.unregister_callback(VK_H, self.hide_dot)
        TripleTapKeyHook.register_callback(VK_Z, self.show_dot)

    def show_dot(self):
        if not self._dot_hidden:
            return
        TripleTapKeyHook.unregister_callback(VK_Z, self.show_dot)
        self._dot_hidden = False
        self.bubble.show()
        self.bubble.raise_()
        if self._pending_snips:
            self.done_btn.set_count(len(self._pending_snips), MAX_SNIP_IMAGES)
            self.done_btn.reposition_near_bubble(self.bubble)
            self.done_btn.show()
        self._reposition_bubble_accessories()
        self.hide_btn.show()
        self.hide_btn.raise_()
        TripleTapKeyHook.register_callback(VK_H, self.hide_dot)

    def _position_card_near_bubble(self):
        screen = self.bubble.screen() or QApplication.primaryScreen()
        if not screen:
            return
        avail = screen.availableGeometry()
        bx = self.bubble.x()
        by = self.bubble.y()
        card_w = self.card.width()
        card_h = self.card.height()

        if bx > avail.center().x():
            cx = bx - card_w - 10
        else:
            cx = bx + self.bubble.width() + 10

        cy = max(avail.top() + 8, min(by - 20, avail.bottom() - card_h - 8))
        cx = max(avail.left() + 8, min(cx, avail.right() - card_w - 8))
        self.card.move(cx, cy)

    def show_card(self):
        if not self.card.isVisible():
            self._position_card_near_bubble()
        self.card.show()

    def _clear_answer(self):
        self._cached_answer = None
        self.card.last_answer_text = ""
        self.card.set_lives(0, DOT_SPARE_LIVES)
        self.backend.display_cached("")

    def on_dot_clicked(self):
        self._cancel_armed_paste()
        if self._pending_snips:
            self.start_manual_snip()
            return

        if self._keep_answer_forever and self._has_captured_once:
            if self.card.isVisible():
                self.card.hide()
            else:
                self.show_card()
            return

        if not self._has_captured_once or self._reopen_lives <= 0:
            self._clear_answer()
            self.start_manual_snip()
            return

        self._reopen_lives -= 1
        self.card.set_lives(self._reopen_lives, DOT_SPARE_LIVES, keep_forever=self._keep_answer_forever)
        if self.card.isVisible():
            self.card.hide()
        else:
            self.show_card()

    def toggle_snip(self):
        self.on_dot_clicked()

    def start_manual_snip(self):
        self._cancel_armed_paste()
        if self._login_pending:
            self.backend.open_login_helper(modal=False)
            return

        if self._active_snip is not None and self._active_snip.isVisible():
            self._active_snip.cancel()

        if self.card.isVisible():
            self.card.hide()

        if self.done_btn.isVisible():
            self.done_btn.hide()

        if self.hide_btn.isVisible():
            self.hide_btn.hide()

        cursor_qpos = QCursor.pos()
        screen = QApplication.screenAt(cursor_qpos) or self.bubble.screen() or QApplication.primaryScreen()
        if not screen:
            return

        cursor_phys = get_cursor_phys_pos()

        def grab_active():
            return capture_active_monitor(cursor_phys=cursor_phys)

        full_img, mon_bounds = hide_and_grab(
            [self.bubble, self.star_btn, self.copy_btn, self.done_btn, self.hide_btn],
            grab_active,
        )
        origin_phys = (mon_bounds[0], mon_bounds[1])
        self._open_snip_overlay(full_img, origin_phys, screen)

    def _open_snip_overlay(self, image: Image.Image, origin_phys: tuple[int, int], screen: QScreen):
        self._active_snip = SnipOverlay(image, origin_phys, screen)
        self._active_snip.snip_completed.connect(self._on_snip_completed)
        self._active_snip.snip_cancelled.connect(self._on_snip_cancelled)
        self._active_snip.show()

    def _on_snip_cancelled(self):
        self._active_snip = None
        if self._pending_snips:
            self.done_btn.set_count(len(self._pending_snips), MAX_SNIP_IMAGES)
            self.done_btn.reposition_near_bubble(self.bubble)
            self.done_btn.show()
        else:
            self.done_btn.hide()
            self.card.set_status("Snip cancelled")
        if not self._dot_hidden and self.bubble.isVisible():
            self._reposition_bubble_accessories()
            self.hide_btn.show()

    def _on_snip_completed(self, cropped_img: Image.Image):
        self._active_snip = None
        self._pending_snips.append(cropped_img)
        count = len(self._pending_snips)
        if count >= MAX_SNIP_IMAGES:
            self.on_done_clicked()
            return
        self.done_btn.set_count(count, MAX_SNIP_IMAGES)
        self.done_btn.reposition_near_bubble(self.bubble)
        self.done_btn.show()
        if not self._dot_hidden and self.bubble.isVisible():
            self._reposition_bubble_accessories()
            self.hide_btn.show()

    def on_done_clicked(self):
        if not self._pending_snips:
            return
        if self._active_snip is not None and self._active_snip.isVisible():
            self._active_snip.hide()
            self._active_snip.deleteLater()
            self._active_snip = None

        images = list(self._pending_snips)
        self._pending_snips.clear()
        self.done_btn.hide()

        self._has_captured_once = True
        self._reopen_lives = DOT_SPARE_LIVES
        self._last_snip_images = images
        self._last_snip_image = images[-1]
        self._cached_answer = None
        self.card.set_lives(self._reopen_lives, DOT_SPARE_LIVES, keep_forever=self._keep_answer_forever)
        status = "Sending image..." if len(images) == 1 else f"Sending {len(images)} images..."
        self.card.set_status(status)
        self.backend.submit_images(images, DEFAULT_IMAGE_PROMPT)
        self.show_card()
        if not self._dot_hidden and self.bubble.isVisible():
            self._reposition_bubble_accessories()
            self.hide_btn.show()

    def _on_answer_ready(self, answer_text: str):
        if answer_text.strip():
            self._cached_answer = answer_text
            self.card.last_answer_text = answer_text

    def show(self):
        if self._dot_hidden:
            return
        self.bubble.show()
        self._reposition_bubble_accessories()
        self.hide_btn.show()
        TripleTapKeyHook.register_callback(VK_H, self.hide_dot)

    def cleanup(self):
        if self._cleaned_up:
            return
        self._cleaned_up = True
        self._cancel_armed_paste()
        TripleTapKeyHook.unregister_callback(VK_H, self.hide_dot)
        TripleTapKeyHook.unregister_callback(VK_Z, self.show_dot)
        if self._active_snip is not None:
            self._active_snip.hide()
            self._active_snip.deleteLater()
            self._active_snip = None
        self._pending_snips.clear()
        self.card.hide()
        self.card.deleteLater()
        self.star_btn.hide()
        self.star_btn.deleteLater()
        self.copy_btn.hide()
        self.copy_btn.deleteLater()
        self.done_btn.hide()
        self.done_btn.deleteLater()
        self.hide_btn.hide()
        self.hide_btn.deleteLater()
        self.bubble.hide()
        self.bubble.deleteLater()
        self.tray.hide()
        self.tray.setContextMenu(None)
        self.tray_menu.deleteLater()
        self.tray.deleteLater()
        self.backend.cleanup()
        app = QApplication.instance()
        if app is not None:
            app.processEvents()

    def quit(self):
        self.cleanup()
        QApplication.quit()


def main():
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)

    try:
        from PyQt6.QtWebEngineCore import QWebEngineProfile
        raw_ua = QWebEngineProfile.defaultProfile().httpUserAgent()
        if "QtWebEngine" in raw_ua:
            clean_ua = re.sub(r"QtWebEngine/\S+\s*", "", raw_ua).strip()
            QWebEngineProfile.defaultProfile().setHttpUserAgent(clean_ua)
    except Exception:
        pass

    if "--login" in sys.argv:
        backend = create_backend("chrome")
        backend.open_login_helper()
        backend.cleanup()
        return 0

    is_smoke = "--smoke-test" in sys.argv

    lock_path = APP_DATA_DIR / "quickread.lock"
    lock_file = QLockFile(str(lock_path))
    if not lock_file.tryLock(100):
        if not is_smoke:
            print("Another instance of QuickRead AI Overlay is already running.")
            return 0

    if is_smoke:
        print("[Smoke Test] Initializing QuickRead AI Overlay...")
        qa_app = QuickReadApp(is_smoke_test=True)
        qa_app.show()
        qa_app.cleanup()
        print("[Smoke Test] Verification completed successfully.")
        lock_file.unlock()
        return 0

    qa_app = QuickReadApp(is_smoke_test=False)
    qa_app.show()
    QTimer.singleShot(0, qa_app.begin_login)
    app.aboutToQuit.connect(qa_app.cleanup)

    try:
        res = app.exec()
    finally:
        qa_app.cleanup()
        lock_file.unlock()
    return res


if __name__ == "__main__":
    sys.exit(main())
