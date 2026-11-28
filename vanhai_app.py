import base64
import ctypes
import ctypes.wintypes
import html
import io
import json
import math
import os
import re
import socket
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

import pyperclip
import requests
from pynput import keyboard, mouse
from PySide6.QtCore import (
    QBuffer,
    QByteArray,
    QIODevice,
    QObject,
    QPoint,
    QRect,
    Qt,
    QThread,
    QTimer,
    Signal,
)
from PySide6.QtGui import QAction, QColor, QCursor, QFont, QIcon, QPainter, QPixmap, QTextDocument
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

try:
    import uiautomation as auto
except ImportError:
    auto = None

try:
    from PIL import Image
    from winocr import recognize_pil_sync
except ImportError:
    Image = None
    recognize_pil_sync = None

CONFIG_PATH = Path.home() / ".vanhai_desktop_config.json"
CRASH_LOG_PATH = Path.home() / ".vanhai_crash.log"


def _log_exception(exc_type, exc_value, exc_tb):
    try:
        with open(CRASH_LOG_PATH, "a", encoding="utf-8") as f:
            f.write("\n--- CRASH ---\n")
            traceback.print_exception(exc_type, exc_value, exc_tb, file=f)
    except Exception:
        pass


sys.excepthook = _log_exception

DEFAULT_CONFIG = {
    "enabled": True,
    "hover_enabled": True,
    "hover_delay": 1.1,
    "triple_right_enabled": True,
    "follow_cursor": True,
    "self_destruct_enabled": True,
    "require_alt": False,
    "mode": "answer_only",       # full | answer_only | translate_only
    "engine": "auto",            # auto | gemini | local_gguf | ollama
    "display_style": "text_only",# text_only | dim_bg
    "text_color": "#1f2937",
    "font_size": 13,
    "opacity": 0.92,
    "gemini_key": "",
    "gemini_model": "gemini-flash-lite-latest",
    "gguf_path": "",
    "ollama_model": "gemma3:4b",
    "ollama_vision_model": "gemma3:4b",
}

SYSTEM_PROMPTS = {
    "full": "Trả lời ngắn gọn, rõ ràng, chính xác bằng tiếng Việt.",
    "answer_only": "Hãy đọc kỹ câu hỏi và CHỈ ghi đúng 1 đáp án chính xác nhất (không giải thích dài dòng).",
    "translate_only": "CHỈ dịch đoạn văn bản sau sang tiếng Việt tự nhiên (nếu đã là tiếng Việt thì dịch sang tiếng Anh).",
}

_LOCAL_LLM_CACHE = {"path": None, "model": None}


def load_config() -> dict:
    if CONFIG_PATH.exists():
        try:
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if "hover_enabled" not in data and data.get("gemini_model") == "gemini-flash-latest":
                data["gemini_model"] = "gemini-flash-lite-latest"
            return {**DEFAULT_CONFIG, **data}
        except Exception:
            pass
    return dict(DEFAULT_CONFIG)


def save_config(cfg: dict):
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def is_online_fast() -> bool:
    # Kiểm tra kết nối thật tới Google trong tối đa 0.45 giây
    try:
        sock = socket.create_connection(("generativelanguage.googleapis.com", 443), timeout=0.45)
        sock.close()
        return True
    except OSError:
        return False


def is_alt_pressed() -> bool:
    if sys.platform == "win32":
        return bool(ctypes.windll.user32.GetAsyncKeyState(0x12) & 0x8000)
    return False


def is_left_mouse_down() -> bool:
    if sys.platform == "win32":
        return bool(ctypes.windll.user32.GetAsyncKeyState(0x01) & 0x8000)
    return False


def get_clipboard_seq() -> int:
    if sys.platform == "win32":
        return ctypes.windll.user32.GetClipboardSequenceNumber()
    return 0


def get_win32_cursor_pos() -> tuple[int, int]:
    if sys.platform == "win32":
        pt = ctypes.wintypes.POINT()
        ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
        return pt.x, pt.y
    return 0, 0


def create_tray_icon() -> QIcon:
    pixmap = QPixmap(64, 64)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setBrush(QColor("#2563eb"))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.drawRoundedRect(4, 4, 56, 56, 14, 14)
    painter.setPen(QColor("#ffffff"))
    painter.setFont(QFont("Segoe UI", 30, QFont.Weight.Bold))
    painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, "V")
    painter.end()
    return QIcon(pixmap)


def format_markdown_to_html(text: str) -> str:
    safe = html.escape(text)
    lines = safe.split("\n")
    formatted = []
    for line in lines:
        while "**" in line:
            first = line.find("**")
            second = line.find("**", first + 2)
            if second == -1:
                break
            line = line[:first] + "<b>" + line[first + 2 : second] + "</b>" + line[second + 2 :]
        formatted.append(line)
    return "<br>".join(formatted)


def pixmap_to_jpeg_b64(pixmap: QPixmap, max_width: int = 1400) -> str:
    if pixmap.width() > max_width:
        pixmap = pixmap.scaledToWidth(max_width, Qt.TransformationMode.SmoothTransformation)
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    pixmap.save(buf, "JPEG", 82)
    return base64.b64encode(bytes(ba)).decode("ascii")


def shrink_b64_for_local_vision(image_b64: str, max_width: int = 900) -> str:
    if Image is None:
        return image_b64
    try:
        img = Image.open(io.BytesIO(base64.b64decode(image_b64)))
        if img.width > max_width:
            new_h = int(img.height * max_width / img.width)
            img = img.resize((max_width, new_h))
        out = io.BytesIO()
        img.convert("RGB").save(out, format="JPEG", quality=80)
        return base64.b64encode(out.getvalue()).decode("ascii")
    except Exception:
        return image_b64


def _run_winocr(img) -> str:
    try:
        res = recognize_pil_sync(img)
    except Exception:
        res = recognize_pil_sync(img, "en")
    txt = (res.get("text") or "").strip()
    return re.sub(r"\s+", " ", txt)


def ocr_image_offline(image_b64: str, cursor_ratio: tuple[float, float] | None = None) -> str:
    if Image is None or recognize_pil_sync is None:
        return ""
    try:
        img = Image.open(io.BytesIO(base64.b64decode(image_b64)))
        if cursor_ratio is not None and img.width > 700 and img.height > 500:
            cx = int(img.width * cursor_ratio[0])
            cy = int(img.height * cursor_ratio[1])
            half_w = min(500, img.width // 2)
            half_h = min(320, img.height // 2)
            left = max(0, min(cx - half_w, img.width - half_w * 2))
            top = max(0, min(cy - half_h, img.height - half_h * 2))
            cropped = img.crop((left, top, min(img.width, left + half_w * 2), min(img.height, top + half_h * 2)))
            txt = _run_winocr(cropped)
            if len(txt) >= 10:
                return txt
        return _run_winocr(img)
    except Exception:
        return ""


def pick_sentence_around_cursor(paragraph: str, anchor_line: str, anchor_word: str) -> str:
    paragraph = re.sub(r"\s+", " ", paragraph).strip()
    if len(paragraph) <= 220:
        return paragraph
    sentences = [s.strip() for s in re.split(r"(?<=[.?!。？！])\s+|\n+", paragraph) if s.strip()]
    if not sentences:
        return anchor_line or paragraph[:300]

    anchor = (anchor_word or anchor_line or "").strip()
    if anchor:
        for s in sentences:
            if anchor in s:
                return s
    if anchor_line:
        snippet = anchor_line.strip()[:25]
        for s in sentences:
            if snippet and snippet in s:
                return s
    return anchor_line or sentences[0]


def get_sentence_under_cursor(px: int, py: int) -> str:
    if auto is None:
        return ""
    try:
        ctrl = auto.ControlFromPoint(px, py)
        if not ctrl:
            return ""
        if ctrl.ControlTypeName in ("PaneControl", "DocumentControl"):
            time.sleep(0.12)
            ctrl = auto.ControlFromPoint(px, py)
            if not ctrl:
                return ""

        if ctrl.ProcessId == os.getpid():
            return ""
        if ctrl.ClassName in ("Shell_TrayWnd", "Progman", "WorkerW", "TaskListThumbnailWnd"):
            return ""

        try:
            tp = ctrl.GetTextPattern()
        except Exception:
            tp = None

        if tp:
            try:
                rng_line = tp.RangeFromPoint(px, py)
                rng_word = tp.RangeFromPoint(px, py)
                rng_para = tp.RangeFromPoint(px, py)

                line_txt = ""
                word_txt = ""
                para_txt = ""

                if rng_word:
                    rng_word.ExpandToEnclosingUnit(auto.TextUnit.Word)
                    word_txt = (rng_word.GetText(100) or "").strip()
                if rng_line:
                    rng_line.ExpandToEnclosingUnit(auto.TextUnit.Line)
                    line_txt = (rng_line.GetText(500) or "").strip()
                if rng_para:
                    rng_para.ExpandToEnclosingUnit(auto.TextUnit.Paragraph)
                    para_txt = (rng_para.GetText(1500) or "").strip()

                result = pick_sentence_around_cursor(para_txt or line_txt, line_txt, word_txt)
                if result:
                    return result
            except Exception:
                pass

        allowed_types = {
            "TextControl",
            "HyperlinkControl",
            "ListItemControl",
            "EditControl",
            "DocumentControl",
            "DataItemControl",
            "TreeItemControl",
            "RadioButtonControl",
            "CheckBoxControl",
            "CustomControl",
        }
        if ctrl.ControlTypeName in allowed_types:
            name = (ctrl.Name or "").strip()
            if not name and ctrl.ControlTypeName == "EditControl":
                try:
                    name = (ctrl.GetValuePattern().Value or "").strip()
                except Exception:
                    name = ""
            if 6 <= len(name) <= 1200:
                return re.sub(r"\s+", " ", name).strip()
    except Exception:
        return ""
    return ""


class AIWorker(QThread):
    chunk_signal = Signal(str)
    done_signal = Signal(str)
    error_signal = Signal(str)

    def __init__(self, text: str, config: dict, image_b64: str | None = None, cursor_ratio: tuple[float, float] | None = None):
        super().__init__()
        self.text = text
        self.config = dict(config)
        self.image_b64 = image_b64
        self.cursor_ratio = cursor_ratio
        self._cancelled = False
        self._active_resp = None

    def cancel(self):
        self._cancelled = True
        resp = self._active_resp
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass

    def run(self):
        mode = self.config.get("mode", "answer_only")
        system_prompt = SYSTEM_PROMPTS.get(mode, SYSTEM_PROMPTS["full"])
        engine = self.config.get("engine", "auto")

        try:
            used_engine = ""
            if engine == "auto":
                if self.config.get("gemini_key") and is_online_fast():
                    try:
                        self._run_gemini(system_prompt)
                        used_engine = "Gemini"
                    except requests.RequestException:
                        if self._cancelled:
                            return
                        used_engine = self._run_local_fallback(system_prompt)
                else:
                    used_engine = self._run_local_fallback(system_prompt)
            elif engine == "gemini":
                self._run_gemini(system_prompt)
                used_engine = "Gemini"
            elif engine == "local_gguf":
                self._run_local_gguf(system_prompt)
                used_engine = "GGUF"
            elif engine == "ollama":
                self._run_ollama(system_prompt)
                used_engine = "Ollama"

            if not self._cancelled:
                self.done_signal.emit(used_engine)
        except Exception as e:
            if not self._cancelled:
                self.error_signal.emit(str(e))

    def _run_local_fallback(self, system_prompt: str) -> str:
        if self.image_b64:
            ocr_txt = ocr_image_offline(self.image_b64, self.cursor_ratio)
            if len(ocr_txt) >= 6:
                prompt = f"Đoạn văn bản chụp từ màn hình:\n\"{ocr_txt[:1200]}\"\n\nHãy trả lời câu hỏi/yêu cầu chính trong đoạn trên."
                self._run_ollama(system_prompt, override_text=prompt, force_text_only=True)
                return "Offline OCR"

        gguf_path = self.config.get("gguf_path", "").strip()
        if not self.image_b64 and gguf_path and os.path.exists(gguf_path):
            self._run_local_gguf(system_prompt)
            return "Offline GGUF"

        self._run_ollama(system_prompt)
        return "Offline Ollama"

    def _run_gemini(self, system_prompt: str):
        api_key = self.config.get("gemini_key", "").strip()
        if not api_key:
            raise RuntimeError("Chưa nhập Gemini API Key.")
        model = self.config.get("gemini_model", "gemini-flash-lite-latest").strip() or "gemini-flash-lite-latest"
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:streamGenerateContent?alt=sse"

        parts = []
        if self.image_b64:
            parts.append({"inline_data": {"mime_type": "image/jpeg", "data": self.image_b64}})
            parts.append({"text": self.text or "Hãy đọc kỹ nội dung trong ảnh và trả lời đúng theo hướng dẫn."})
        else:
            parts.append({"text": self.text})

        payload = {
            "system_instruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": parts}],
        }
        headers = {"Content-Type": "application/json", "x-goog-api-key": api_key}

        with requests.post(url, json=payload, headers=headers, stream=True, timeout=(5.0, 35)) as resp:
            self._active_resp = resp
            resp.encoding = "utf-8"
            if resp.status_code != 200:
                raise RuntimeError(f"Lỗi API ({resp.status_code}): {resp.text[:100]}")
            for raw_bytes in resp.iter_lines():
                if self._cancelled:
                    return
                if not raw_bytes:
                    continue
                raw_line = raw_bytes.decode("utf-8", errors="replace")
                if not raw_line.startswith("data: "):
                    continue
                data_str = raw_line[6:].strip()
                if not data_str or data_str == "[DONE]":
                    continue
                try:
                    data = json.loads(data_str)
                    part = data["candidates"][0]["content"]["parts"][0]["text"]
                    if part:
                        self.chunk_signal.emit(part)
                except Exception:
                    pass
            self._active_resp = None

    def _run_ollama(self, system_prompt: str, override_text: str | None = None, force_text_only: bool = False):
        url = "http://localhost:11434/api/chat"
        mode = self.config.get("mode", "answer_only")
        use_image = bool(self.image_b64) and not force_text_only

        if use_image:
            model = self.config.get("ollama_vision_model", "gemma3:4b").strip() or "gemma3:4b"
            small_img = shrink_b64_for_local_vision(self.image_b64, max_width=900)
            user_msg = {
                "role": "user",
                "content": self.text or "Hãy đọc ảnh này và trả lời theo đúng yêu cầu.",
                "images": [small_img],
            }
        else:
            model = self.config.get("ollama_model", "gemma3:4b").strip() or "gemma3:4b"
            user_msg = {"role": "user", "content": override_text if override_text is not None else self.text}

        payload = {
            "model": model,
            "stream": True,
            "keep_alive": "30m",
            "options": {
                "temperature": 0.1,
                "num_ctx": 1024,
                "num_predict": 80 if mode in ("answer_only", "translate_only") else 350,
            },
            "messages": [
                {"role": "system", "content": system_prompt},
                user_msg,
            ],
        }
        try:
            resp_ctx = requests.post(url, json=payload, stream=True, timeout=(2.5, 120))
        except requests.ConnectionError:
            raise RuntimeError("Chưa bật Ollama! Bấm nút Windows gõ Ollama để mở lên.")

        with resp_ctx as resp:
            self._active_resp = resp
            resp.encoding = "utf-8"
            if resp.status_code != 200:
                if resp.status_code == 404:
                    raise RuntimeError(f"Chưa có model '{model}'. Mở CMD gõ: ollama pull {model}")
                raise RuntimeError(f"Ollama lỗi ({resp.status_code}): {resp.text[:120]}")
            for raw_bytes in resp.iter_lines():
                if self._cancelled:
                    return
                if not raw_bytes:
                    continue
                raw_line = raw_bytes.decode("utf-8", errors="replace")
                try:
                    data = json.loads(raw_line)
                    content = data.get("message", {}).get("content", "")
                    if content:
                        self.chunk_signal.emit(content)
                except Exception:
                    pass
            self._active_resp = None

    def _run_local_gguf(self, system_prompt: str):
        if self.image_b64:
            raise RuntimeError("Model GGUF văn bản không đọc được ảnh.")
        gguf_path = self.config.get("gguf_path", "").strip()
        if not gguf_path or not os.path.exists(gguf_path):
            raise RuntimeError("Không tìm thấy file .gguf.")
        try:
            from llama_cpp import Llama
        except ImportError:
            raise RuntimeError("Chưa cài llama-cpp-python.")

        if _LOCAL_LLM_CACHE["path"] != gguf_path or _LOCAL_LLM_CACHE["model"] is None:
            _LOCAL_LLM_CACHE["model"] = Llama(
                model_path=gguf_path,
                n_ctx=1024,
                n_threads=max(2, (os.cpu_count() or 4) // 2),
                verbose=False,
            )
            _LOCAL_LLM_CACHE["path"] = gguf_path

        llm = _LOCAL_LLM_CACHE["model"]
        stream = llm.create_chat_completion(
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": self.text},
            ],
            stream=True,
            max_tokens=350,
            temperature=0.1,
        )
        for chunk in stream:
            if self._cancelled:
                return
            delta = chunk.get("choices", [{}])[0].get("delta", {}).get("content", "")
            if delta:
                self.chunk_signal.emit(delta)


class SnippingOverlay(QWidget):
    region_captured = Signal(str)
    closed_signal = Signal()

    def __init__(self):
        super().__init__()
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.screen_pixmap: QPixmap | None = None
        self.origin = QPoint()
        self.current = QPoint()
        self.dragging = False

    def start_snip(self):
        screen = QApplication.screenAt(QCursor.pos()) or QApplication.primaryScreen()
        geo = screen.geometry()
        self.screen_pixmap = screen.grabWindow(0)
        self.setGeometry(geo)
        self.dragging = False
        self.origin = QPoint()
        self.current = QPoint()
        self.show()
        self.activateWindow()
        self.raise_()

    def _finish_hide(self):
        self.dragging = False
        self.hide()
        self.closed_signal.emit()

    def paintEvent(self, event):
        if not self.screen_pixmap:
            return
        painter = QPainter(self)
        painter.drawPixmap(self.rect(), self.screen_pixmap)
        painter.fillRect(self.rect(), QColor(0, 0, 0, 35))
        if self.dragging:
            sel = QRect(self.origin, self.current).normalized()
            if sel.width() > 2 and sel.height() > 2:
                dpr = self.screen_pixmap.devicePixelRatio()
                src = QRect(
                    int(sel.x() * dpr),
                    int(sel.y() * dpr),
                    int(sel.width() * dpr),
                    int(sel.height() * dpr),
                )
                painter.drawPixmap(sel, self.screen_pixmap, src)
                painter.setPen(QColor("#3b82f6"))
                painter.drawRect(sel)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.origin = event.position().toPoint()
            self.current = self.origin
            self.dragging = True
            self.update()
        elif event.button() == Qt.MouseButton.RightButton:
            self._finish_hide()

    def mouseMoveEvent(self, event):
        if self.dragging:
            self.current = event.position().toPoint()
            self.update()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.dragging:
            sel = QRect(self.origin, event.position().toPoint()).normalized()
            self._finish_hide()
            if sel.width() > 10 and sel.height() > 10 and self.screen_pixmap:
                dpr = self.screen_pixmap.devicePixelRatio()
                src = QRect(
                    int(sel.x() * dpr),
                    int(sel.y() * dpr),
                    int(sel.width() * dpr),
                    int(sel.height() * dpr),
                )
                cropped = self.screen_pixmap.copy(src)
                self.region_captured.emit(pixmap_to_jpeg_b64(cropped))

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self._finish_hide()


class StealthTextOverlay(QWidget):
    def __init__(self):
        super().__init__()
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setWindowFlags(
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setStyleSheet("background: transparent;")

        self.full_text = ""
        self.current_html = "."
        self.display_style = "text_only"
        self.font_size = 13
        self.follow_cursor = True
        self.is_busy = False
        self.worker: AIWorker | None = None
        self._retired_workers: set[AIWorker] = set()
        self.anchor_pos = None

        self.follow_timer = QTimer(self)
        self.follow_timer.setInterval(20)
        self.follow_timer.timeout.connect(self._on_follow_tick)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 4, 6, 4)

        self.label = QLabel(self)
        self.label.setWordWrap(True)
        self.label.setTextFormat(Qt.TextFormat.RichText)
        self.label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.label.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        layout.addWidget(self.label)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self.display_style == "dim_bg":
            painter.setBrush(QColor(24, 24, 27, 185))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(self.rect(), 6, 6)
        else:
            painter.fillRect(self.rect(), QColor(0, 0, 0, 0))

    def _apply_style(self, config: dict):
        self.display_style = config.get("display_style", "text_only")
        self.follow_cursor = config.get("follow_cursor", True)
        color = config.get("text_color", "#1f2937")
        self.font_size = int(config.get("font_size", 13))
        opacity = float(config.get("opacity", 0.92))

        self.setWindowOpacity(opacity)
        font = QFont("Segoe UI", self.font_size)
        self.label.setFont(font)
        self.label.setStyleSheet(
            f"background: transparent; border: none; color: {color}; font-family: 'Segoe UI'; font-size: {self.font_size}px;"
        )

    def _position_near(self, pos: QPoint):
        screen = QApplication.screenAt(pos) or QApplication.primaryScreen()
        geo = screen.availableGeometry()
        x = min(max(geo.left() + 6, pos.x() + 14), geo.right() - self.width() - 6)
        y = pos.y() + 18
        if y + self.height() > geo.bottom() - 6:
            y = max(geo.top() + 6, pos.y() - self.height() - 12)
        self.move(x, y)

    def _on_follow_tick(self):
        if not self.isVisible() or not self.follow_cursor:
            self.follow_timer.stop()
            return
        self._position_near(QCursor.pos())

    def _fit_to_text(self):
        doc = QTextDocument()
        doc.setDefaultFont(self.label.font())
        doc.setDocumentMargin(0)
        doc.setHtml(self.current_html)
        doc.setTextWidth(-1)
        ideal_w = math.ceil(doc.idealWidth())
        target_w = min(360, max(20, ideal_w + 4))
        doc.setTextWidth(target_w)
        target_h = min(420, max(20, math.ceil(doc.size().height()) + 4))

        self.label.setFixedSize(target_w, target_h)
        self.setFixedSize(target_w + 12, target_h + 8)

        pos = QCursor.pos() if self.follow_cursor else self.anchor_pos
        if pos is not None:
            self._position_near(pos)

    def _retire_current_worker(self):
        if self.worker is not None:
            old = self.worker
            self.worker = None
            old.cancel()
            if old.isRunning():
                self._retired_workers.add(old)
                old.finished.connect(lambda w=old: self._retired_workers.discard(w))

    def close_overlay(self):
        self.is_busy = False
        self.follow_timer.stop()
        self._retire_current_worker()
        self.hide()

    def ask_ai(self, text: str, config: dict, image_b64: str | None = None, cursor_ratio: tuple[float, float] | None = None):
        self._retire_current_worker()
        self.is_busy = True

        self.full_text = ""
        self.current_html = "…"
        self.anchor_pos = QCursor.pos()
        self._apply_style(config)
        self.label.setText(self.current_html)
        self._fit_to_text()
        self.show()
        self.update()
        if self.follow_cursor:
            self.follow_timer.start()

        w = AIWorker(text, config, image_b64=image_b64, cursor_ratio=cursor_ratio)
        self.worker = w
        w.chunk_signal.connect(self._on_chunk)
        w.done_signal.connect(self._on_done)
        w.error_signal.connect(self._on_error)
        w.finished.connect(lambda wrk=w: self._retired_workers.discard(wrk))
        w.start()

    def _on_chunk(self, chunk: str):
        if self.sender() is not self.worker:
            return
        self.full_text += chunk
        self.current_html = format_markdown_to_html(self.full_text)
        self.label.setText(self.current_html)
        self._fit_to_text()

    def _on_done(self, engine_name: str):
        if self.sender() is not self.worker:
            return
        self.is_busy = False

    def _on_error(self, err_msg: str):
        if self.sender() is not self.worker:
            return
        self.is_busy = False
        self.current_html = f"<span style='color:#dc2626'>{html.escape(err_msg)}</span>"
        self.label.setText(self.current_html)
        self._fit_to_text()


class SettingsDialog(QDialog):
    def __init__(self, config: dict, on_save):
        super().__init__()
        self.config = dict(config)
        self.on_save = on_save
        self.setWindowTitle("Cài đặt VanhAI")
        self.setMinimumWidth(450)

        layout = QFormLayout(self)

        self.enabled_cb = QCheckBox("Bật tự động trả lời khi bôi đen")
        self.enabled_cb.setChecked(self.config["enabled"])
        layout.addRow(self.enabled_cb)

        self.hover_cb = QCheckBox("Chạm chuột vào câu (> 1 giây) tự trả lời không cần bôi đen")
        self.hover_cb.setChecked(self.config.get("hover_enabled", True))
        layout.addRow(self.hover_cb)

        self.triple_right_cb = QCheckBox("Ấn chuột phải 3 lần để chụp toàn màn hình & tự giải")
        self.triple_right_cb.setChecked(self.config.get("triple_right_enabled", True))
        layout.addRow(self.triple_right_cb)

        self.follow_cb = QCheckBox("Di chuột tới đâu chữ đáp án chạy theo tới đó")
        self.follow_cb.setChecked(self.config.get("follow_cursor", True))
        layout.addRow(self.follow_cb)

        self.destruct_cb = QCheckBox("Bật phím tự hủy: gõ 'z/' là tự xóa app khỏi máy")
        self.destruct_cb.setChecked(self.config.get("self_destruct_enabled", True))
        layout.addRow(self.destruct_cb)

        self.hover_delay_combo = QComboBox()
        for label, val in [("0.8 giây (Nhanh)", 0.8), ("1.1 giây (Mặc định)", 1.1), ("1.5 giây", 1.5), ("2.0 giây", 2.0)]:
            self.hover_delay_combo.addItem(label, val)
        self.hover_delay_combo.setCurrentIndex(max(0, self.hover_delay_combo.findData(self.config.get("hover_delay", 1.1))))
        layout.addRow("Thời gian chạm chuột:", self.hover_delay_combo)

        self.alt_cb = QCheckBox("Chỉ kích hoạt bôi đen/chạm khi giữ thêm phím Alt")
        self.alt_cb.setChecked(self.config["require_alt"])
        layout.addRow(self.alt_cb)

        self.mode_combo = QComboBox()
        self.mode_combo.addItem("Ngắn gọn: Chỉ đưa đáp án", "answer_only")
        self.mode_combo.addItem("Ngắn gọn: Chỉ dịch thuật", "translate_only")
        self.mode_combo.addItem("Đầy đủ (giải thích như Gemini)", "full")
        self.mode_combo.setCurrentIndex(max(0, self.mode_combo.findData(self.config["mode"])))
        layout.addRow("Chế độ trả lời:", self.mode_combo)

        self.style_combo = QComboBox()
        self.style_combo.addItem("Chỉ hiện mỗi chữ (Trong suốt, siêu kín)", "text_only")
        self.style_combo.addItem("Chữ trên nền mờ nhẹ (không khung tiêu đề)", "dim_bg")
        self.style_combo.setCurrentIndex(max(0, self.style_combo.findData(self.config["display_style"])))
        layout.addRow("Kiểu hiển thị:", self.style_combo)

        self.color_combo = QComboBox()
        self.color_combo.addItem("Xám đen (dễ đọc trên nền sáng/Word/Web)", "#1f2937")
        self.color_combo.addItem("Xám nhạt (siêu kín trên nền sáng)", "#6b7280")
        self.color_combo.addItem("Trắng (hợp nền tối hoặc nền mờ)", "#f4f4f5")
        self.color_combo.setCurrentIndex(max(0, self.color_combo.findData(self.config["text_color"])))
        layout.addRow("Màu chữ:", self.color_combo)

        self.size_combo = QComboBox()
        for sz in [11, 12, 13, 14, 16]:
            self.size_combo.addItem(f"{sz} px", sz)
        self.size_combo.setCurrentIndex(max(0, self.size_combo.findData(self.config["font_size"])))
        layout.addRow("Cỡ chữ:", self.size_combo)

        self.opacity_combo = QComboBox()
        for label, val in [("100% (Rõ nét)", 1.0), ("92%", 0.92), ("75% (Hơi mờ)", 0.75), ("55% (Rất mờ)", 0.55)]:
            self.opacity_combo.addItem(label, val)
        self.opacity_combo.setCurrentIndex(max(0, self.opacity_combo.findData(self.config["opacity"])))
        layout.addRow("Độ rõ chữ:", self.opacity_combo)

        self.engine_combo = QComboBox()
        self.engine_combo.addItem("Auto (Có mạng dùng Cloud, mất mạng dùng Local)", "auto")
        self.engine_combo.addItem("AI Local: File GGUF (Offline)", "local_gguf")
        self.engine_combo.addItem("AI Local: Ollama (Offline)", "ollama")
        self.engine_combo.addItem("AI Cloud: Gemini API", "gemini")
        self.engine_combo.setCurrentIndex(max(0, self.engine_combo.findData(self.config["engine"])))
        layout.addRow("Nguồn AI:", self.engine_combo)

        self.gemini_key_edit = QLineEdit(self.config["gemini_key"])
        self.gemini_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.gemini_key_edit.setPlaceholderText("Dán mã AIza... vào đây")
        layout.addRow("Gemini API Key:", self.gemini_key_edit)

        self.gemini_model_edit = QLineEdit(self.config["gemini_model"])
        layout.addRow("Gemini Model:", self.gemini_model_edit)

        gguf_row = QHBoxLayout()
        self.gguf_edit = QLineEdit(self.config["gguf_path"])
        self.gguf_edit.setPlaceholderText("Chọn file .gguf (nếu dùng offline)")
        browse_btn = QPushButton("Chọn file...")
        browse_btn.clicked.connect(self._browse_gguf)
        gguf_row.addWidget(self.gguf_edit)
        gguf_row.addWidget(browse_btn)
        layout.addRow("Model GGUF Local:", gguf_row)

        self.ollama_edit = QLineEdit(self.config["ollama_model"])
        layout.addRow("Ollama Model (Chữ):", self.ollama_edit)

        self.ollama_vision_edit = QLineEdit(self.config.get("ollama_vision_model", "gemma3:4b"))
        layout.addRow("Ollama Model (Ảnh):", self.ollama_vision_edit)

        save_btn = QPushButton("Lưu cài đặt")
        save_btn.clicked.connect(self._save)
        layout.addRow(save_btn)

    def _browse_gguf(self):
        path, _ = QFileDialog.getOpenFileName(self, "Chọn file AI Model (.gguf)", "", "GGUF Models (*.gguf)")
        if path:
            self.gguf_edit.setText(path)

    def _save(self):
        self.config["enabled"] = self.enabled_cb.isChecked()
        self.config["hover_enabled"] = self.hover_cb.isChecked()
        self.config["triple_right_enabled"] = self.triple_right_cb.isChecked()
        self.config["follow_cursor"] = self.follow_cb.isChecked()
        self.config["self_destruct_enabled"] = self.destruct_cb.isChecked()
        self.config["hover_delay"] = self.hover_delay_combo.currentData()
        self.config["require_alt"] = self.alt_cb.isChecked()
        self.config["mode"] = self.mode_combo.currentData()
        self.config["display_style"] = self.style_combo.currentData()
        self.config["text_color"] = self.color_combo.currentData()
        self.config["font_size"] = self.size_combo.currentData()
        self.config["opacity"] = self.opacity_combo.currentData()
        self.config["engine"] = self.engine_combo.currentData()
        self.config["gemini_key"] = self.gemini_key_edit.text().strip()
        self.config["gemini_model"] = self.gemini_model_edit.text().strip() or "gemini-flash-lite-latest"
        self.config["gguf_path"] = self.gguf_edit.text().strip()
        self.config["ollama_model"] = self.ollama_edit.text().strip() or "gemma3:4b"
        self.config["ollama_vision_model"] = self.ollama_vision_edit.text().strip() or "gemma3:4b"
        self.on_save(self.config)
        self.accept()


class HookBridge(QObject):
    text_selected = Signal(str)
    hide_requested = Signal()
    snip_requested = Signal()
    fullscreen_capture_requested = Signal()
    self_destruct_requested = Signal()


class SelectionMonitor:
    def __init__(self, bridge: HookBridge, get_config_fn, is_snipping_fn, is_busy_fn):
        self.bridge = bridge
        self.get_config = get_config_fn
        self.is_snipping = is_snipping_fn
        self.is_busy = is_busy_fn
        self.kb = keyboard.Controller()

        self.press_pos = (0, 0)
        self.last_release_time = 0.0
        self.last_release_pos = (0, 0)
        self.right_clicks: list[tuple[float, tuple[int, int]]] = []

        self.last_move_pos = (0, 0)
        self.last_move_time = time.time()
        self.hover_triggered_pos = None
        self.hover_triggered_text = ""
        self.last_z_time = 0.0
        self._running = True

        self.mouse_listener = mouse.Listener(on_click=self._on_click, on_move=self._on_move)
        self.key_listener = keyboard.Listener(on_press=self._on_key_press)
        self.hover_thread = threading.Thread(target=self._hover_loop, daemon=True)

    def start(self):
        self.mouse_listener.start()
        self.key_listener.start()
        self.hover_thread.start()

    def stop(self):
        self._running = False
        self.mouse_listener.stop()
        self.key_listener.stop()

    def _on_key_press(self, key):
        if key == keyboard.Key.f8:
            self.bridge.snip_requested.emit()
            return
        if key == keyboard.Key.esc:
            self.bridge.hide_requested.emit()
            return

        ch = getattr(key, "char", None)
        if ch in ("z", "Z"):
            self.last_z_time = time.time()
        elif ch == "/" and (time.time() - self.last_z_time <= 0.6):
            self.last_z_time = 0.0
            if self.get_config().get("self_destruct_enabled", True):
                self.bridge.self_destruct_requested.emit()
        else:
            self.last_z_time = 0.0

    def _on_move(self, x, y):
        if math.hypot(x - self.last_move_pos[0], y - self.last_move_pos[1]) > 6:
            self.last_move_pos = (x, y)
            self.last_move_time = time.time()

    def _trigger_fullscreen_capture(self):
        time.sleep(0.05)
        try:
            self.kb.tap(keyboard.Key.esc)
        except Exception:
            pass
        time.sleep(0.06)
        self.bridge.fullscreen_capture_requested.emit()

    def _on_click(self, x, y, button, pressed):
        if self.is_snipping():
            return

        if button == mouse.Button.right:
            if not pressed and self.get_config().get("triple_right_enabled", True):
                now = time.time()
                self.right_clicks = [(t, p) for t, p in self.right_clicks if now - t <= 0.85]
                self.right_clicks.append((now, (x, y)))
                if len(self.right_clicks) >= 3:
                    p0 = self.right_clicks[0][1]
                    if all(math.hypot(p[0] - p0[0], p[1] - p0[1]) < 35 for _, p in self.right_clicks):
                        self.right_clicks.clear()
                        threading.Thread(target=self._trigger_fullscreen_capture, daemon=True).start()
            return

        if button != mouse.Button.left:
            return

        if pressed:
            self.press_pos = (x, y)
            self.bridge.hide_requested.emit()
            return

        now = time.time()
        dist = math.hypot(x - self.press_pos[0], y - self.press_pos[1])
        is_double = (now - self.last_release_time < 0.45) and (
            math.hypot(x - self.last_release_pos[0], y - self.last_release_pos[1]) < 10
        )
        self.last_release_time = now
        self.last_release_pos = (x, y)

        cfg = self.get_config()
        if not cfg.get("enabled", True):
            return
        if cfg.get("require_alt", False) and not is_alt_pressed():
            return
        if dist < 10 and not is_double:
            return

        threading.Thread(target=self._capture_selected_text, daemon=True).start()

    def _capture_selected_text(self):
        time.sleep(0.05)

        try:
            old_clip = pyperclip.paste()
        except Exception:
            old_clip = None

        seq_before = get_clipboard_seq()

        try:
            self.kb.release(keyboard.Key.alt_l)
            self.kb.release(keyboard.Key.alt_r)
        except Exception:
            pass

        with self.kb.pressed(keyboard.Key.ctrl):
            self.kb.tap("c")

        copied = False
        for _ in range(10):
            time.sleep(0.015)
            if sys.platform != "win32" or get_clipboard_seq() != seq_before:
                copied = True
                break

        if not copied:
            return

        try:
            new_text = pyperclip.paste().strip()
        except Exception:
            return

        if old_clip is not None and old_clip != new_text:
            try:
                time.sleep(0.02)
                pyperclip.copy(old_clip)
            except Exception:
                pass

        if 2 <= len(new_text) <= 4000:
            self.hover_triggered_text = new_text
            self.hover_triggered_pos = self.last_move_pos
            self.last_move_time = time.time()
            self.bridge.text_selected.emit(new_text)

    def _hover_loop(self):
        if auto is None:
            return
        with auto.UIAutomationInitializerInThread(debug=False):
            while self._running:
                time.sleep(0.15)
                if self.is_snipping() or self.is_busy():
                    continue
                cfg = self.get_config()
                if not cfg.get("hover_enabled", True):
                    continue
                if is_left_mouse_down():
                    continue
                if cfg.get("require_alt", False) and not is_alt_pressed():
                    continue

                delay = float(cfg.get("hover_delay", 1.1))
                if time.time() - self.last_move_time < delay:
                    continue

                cur_pos = self.last_move_pos
                if self.hover_triggered_pos is not None:
                    if math.hypot(cur_pos[0] - self.hover_triggered_pos[0], cur_pos[1] - self.hover_triggered_pos[1]) < 16:
                        continue

                px, py = get_win32_cursor_pos()
                text = get_sentence_under_cursor(px, py)
                self.hover_triggered_pos = cur_pos

                if not text or len(text) < 6 or len(text) > 1500:
                    continue
                if " " not in text and not any(ord(c) > 0x2E80 for c in text):
                    continue
                if text == self.hover_triggered_text:
                    continue

                self.hover_triggered_text = text
                self.bridge.text_selected.emit(text)


class VanhAIApp:
    def __init__(self):
        self.app = QApplication(sys.argv)
        self.app.setQuitOnLastWindowClosed(False)
        self.app.setApplicationName("VanhAI")

        self.config = load_config()
        self.snipping_active = False

        self.overlay = StealthTextOverlay()
        self.snipper = SnippingOverlay()
        self.snipper.region_captured.connect(
            lambda b64: self.overlay.ask_ai("", self.config, image_b64=b64)
        )
        self.snipper.closed_signal.connect(self._on_snip_closed)

        self.bridge = HookBridge()
        self.bridge.text_selected.connect(lambda txt: self.overlay.ask_ai(txt, self.config))
        self.bridge.hide_requested.connect(self.overlay.close_overlay)
        self.bridge.snip_requested.connect(self._begin_snip)
        self.bridge.fullscreen_capture_requested.connect(self._begin_fullscreen_capture)
        self.bridge.self_destruct_requested.connect(self._self_destruct)

        self.monitor = SelectionMonitor(
            self.bridge,
            lambda: self.config,
            lambda: self.snipping_active,
            lambda: self.overlay.is_busy,
        )
        self.monitor.start()
        self._setup_tray()

    def _on_snip_closed(self):
        self.snipping_active = False

    def _begin_snip(self):
        self.snipping_active = True
        self.overlay.close_overlay()
        QTimer.singleShot(60, self.snipper.start_snip)

    def _begin_fullscreen_capture(self):
        self.overlay.close_overlay()
        QTimer.singleShot(50, self._do_fullscreen_capture)

    def _do_fullscreen_capture(self):
        pos = QCursor.pos()
        screen = QApplication.screenAt(pos) or QApplication.primaryScreen()
        geo = screen.geometry()
        pixmap = screen.grabWindow(0)
        b64 = pixmap_to_jpeg_b64(pixmap)

        ratio_x = max(0.0, min(1.0, (pos.x() - geo.x()) / max(1, geo.width())))
        ratio_y = max(0.0, min(1.0, (pos.y() - geo.y()) / max(1, geo.height())))
        pct_x = round(ratio_x * 100)
        pct_y = round(ratio_y * 100)

        prompt = (
            f"Đây là ảnh chụp toàn màn hình. Con trỏ chuột đang đặt ở vị trí khoảng ({pct_x}% ngang, {pct_y}% dọc). "
            "Hãy đọc nội dung/câu hỏi chính trên màn hình (ưu tiên câu ở gần vị trí chuột nếu có nhiều câu) "
            "và trả lời theo đúng yêu cầu."
        )
        self.overlay.ask_ai(prompt, self.config, image_b64=b64, cursor_ratio=(ratio_x, ratio_y))

    def _self_destruct(self):
        self.monitor.stop()
        self.overlay.close_overlay()
        self.tray.hide()

        try:
            CONFIG_PATH.unlink(missing_ok=True)
        except Exception:
            pass

        try:
            startup_dir = Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
            if startup_dir.exists():
                for p in startup_dir.glob("*VanhAI*"):
                    try:
                        p.unlink(missing_ok=True)
                    except Exception:
                        pass
        except Exception:
            pass

        target = sys.executable if getattr(sys, "frozen", False) else os.path.abspath(__file__)
        if sys.platform == "win32":
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            subprocess.Popen(
                ["cmd", "/c", f'timeout /t 2 /nobreak >nul & del /f /q "{target}"'],
                creationflags=flags,
            )
        else:
            try:
                os.remove(target)
            except Exception:
                pass

        self.app.quit()

    def _setup_tray(self):
        self.tray = QSystemTrayIcon(create_tray_icon(), self.app)
        self.tray.setToolTip("VanhAI")

        menu = QMenu()

        full_cap_action = QAction("Chụp toàn màn hình giải bài (Chuột phải x3)", menu)
        full_cap_action.triggered.connect(self._begin_fullscreen_capture)
        menu.addAction(full_cap_action)

        snip_action = QAction("Chụp khoanh vùng giải bài (F8)", menu)
        snip_action.triggered.connect(self._begin_snip)
        menu.addAction(snip_action)

        menu.addSeparator()

        self.toggle_action = QAction("Bật bôi đen tự trả lời", menu)
        self.toggle_action.setCheckable(True)
        self.toggle_action.setChecked(self.config["enabled"])
        self.toggle_action.triggered.connect(self._toggle_enabled)
        menu.addAction(self.toggle_action)

        self.hover_action = QAction("Bật chạm chuột (> 1s) tự trả lời", menu)
        self.hover_action.setCheckable(True)
        self.hover_action.setChecked(self.config.get("hover_enabled", True))
        self.hover_action.triggered.connect(self._toggle_hover)
        menu.addAction(self.hover_action)

        self.triple_right_action = QAction("Ấn chuột phải 3 lần chụp toàn màn hình", menu)
        self.triple_right_action.setCheckable(True)
        self.triple_right_action.setChecked(self.config.get("triple_right_enabled", True))
        self.triple_right_action.triggered.connect(self._toggle_triple_right)
        menu.addAction(self.triple_right_action)

        self.follow_action = QAction("Chữ đáp án chạy theo chuột", menu)
        self.follow_action.setCheckable(True)
        self.follow_action.setChecked(self.config.get("follow_cursor", True))
        self.follow_action.triggered.connect(self._toggle_follow)
        menu.addAction(self.follow_action)

        mode_menu = menu.addMenu("Chế độ trả lời")
        self.mode_actions = {}
        for label, val in [
            ("Ngắn gọn: Chỉ đáp án", "answer_only"),
            ("Ngắn gọn: Chỉ dịch thuật", "translate_only"),
            ("Đầy đủ (như Gemini)", "full"),
        ]:
            act = QAction(label, mode_menu)
            act.setCheckable(True)
            act.setChecked(self.config["mode"] == val)
            act.triggered.connect(lambda checked, v=val: self._set_mode(v))
            mode_menu.addAction(act)
            self.mode_actions[val] = act

        menu.addSeparator()
        settings_action = QAction("Cài đặt VanhAI...", menu)
        settings_action.triggered.connect(self._open_settings)
        menu.addAction(settings_action)

        quit_action = QAction("Thoát VanhAI", menu)
        quit_action.triggered.connect(self._quit)
        menu.addAction(quit_action)

        self.tray.setContextMenu(menu)
        self.tray.activated.connect(
            lambda reason: self._open_settings() if reason == QSystemTrayIcon.ActivationReason.DoubleClick else None
        )
        self.tray.show()

    def _toggle_enabled(self, checked: bool):
        self.config["enabled"] = checked
        save_config(self.config)

    def _toggle_hover(self, checked: bool):
        self.config["hover_enabled"] = checked
        save_config(self.config)

    def _toggle_triple_right(self, checked: bool):
        self.config["triple_right_enabled"] = checked
        save_config(self.config)

    def _toggle_follow(self, checked: bool):
        self.config["follow_cursor"] = checked
        save_config(self.config)

    def _set_mode(self, mode: str):
        self.config["mode"] = mode
        save_config(self.config)
        for val, act in self.mode_actions.items():
            act.setChecked(val == mode)

    def _open_settings(self):
        dlg = SettingsDialog(self.config, self._update_config)
        dlg.exec()

    def _update_config(self, new_cfg: dict):
        self.config = new_cfg
        save_config(self.config)
        self.toggle_action.setChecked(self.config["enabled"])
        self.hover_action.setChecked(self.config.get("hover_enabled", True))
        self.triple_right_action.setChecked(self.config.get("triple_right_enabled", True))
        self.follow_action.setChecked(self.config.get("follow_cursor", True))
        for val, act in self.mode_actions.items():
            act.setChecked(val == self.config["mode"])

    def _quit(self):
        self.monitor.stop()
        self.tray.hide()
        self.app.quit()

    def run(self):
        sys.exit(self.app.exec())


if __name__ == "__main__":
    VanhAIApp().run()