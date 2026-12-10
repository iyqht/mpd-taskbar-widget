import ctypes
from ctypes import wintypes
import io
import queue
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
from PIL import Image, ImageDraw, ImageTk
from mpd import MPDClient, MPDError
import win32api
import win32con
import win32gui


WM_APP_TRAY = win32con.WM_APP + 10
ID_TRAY_ICON = 1
ID_MENU_QUIT = 1003


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", BITMAPINFOHEADER),
        ("bmiColors", wintypes.DWORD * 3),
    ]


class NOTIFYICONIDENTIFIER(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("guidItem", ctypes.c_byte * 16),
    ]


def get_tray_icon_rect(hwnd: int, uid: int):
    """Return (left, top, right, bottom) screen coordinates of the tray icon, or None."""
    if not hwnd:
        return None
    try:
        shell32 = ctypes.windll.shell32
        nid = NOTIFYICONIDENTIFIER()
        nid.cbSize = ctypes.sizeof(NOTIFYICONIDENTIFIER)
        nid.hWnd = hwnd
        nid.uID = uid
        rect = wintypes.RECT()
        hr = shell32.Shell_NotifyIconGetRect(ctypes.byref(nid), ctypes.byref(rect))
        if hr == 0 and rect.right > rect.left and rect.bottom > rect.top:
            return (rect.left, rect.top, rect.right, rect.bottom)
    except Exception:
        pass
    return None


def make_tray_hicon() -> int:
    width, height = 32, 32
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse((3, 3, 29, 29), fill=(240, 240, 240, 255))
    draw.polygon([(12, 9), (12, 23), (23, 16)], fill=(24, 24, 24, 255))

    bgra_top_down = img.tobytes("raw", "BGRA")
    row_bytes = width * 4
    rows = [bgra_top_down[i : i + row_bytes] for i in range(0, len(bgra_top_down), row_bytes)]
    bgra_bottom_up = b"".join(reversed(rows))

    bmi = BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = width
    bmi.bmiHeader.biHeight = height
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    bmi.bmiHeader.biCompression = win32con.BI_RGB

    hdc = win32gui.GetDC(0)
    ppv_bits = ctypes.c_void_p()
    try:
        hbm_color = ctypes.windll.gdi32.CreateDIBSection(
            hdc,
            ctypes.byref(bmi),
            win32con.DIB_RGB_COLORS,
            ctypes.byref(ppv_bits),
            None,
            0,
        )
        if not hbm_color or not ppv_bits.value:
            raise OSError("CreateDIBSection failed")

        ctypes.memmove(ppv_bits.value, bgra_bottom_up, len(bgra_bottom_up))
        hbm_mask = win32gui.CreateBitmap(width, height, 1, 1, None)

        try:
            hicon = win32gui.CreateIconIndirect((True, 0, 0, hbm_mask, hbm_color))
        finally:
            win32gui.DeleteObject(hbm_mask)
            win32gui.DeleteObject(hbm_color)

        return hicon
    finally:
        win32gui.ReleaseDC(0, hdc)


class MPDController:
    def __init__(self, state_queue: queue.Queue, host="127.0.0.1", port=6600):
        self.host = host
        self.port = port
        self.state_queue = state_queue
        self.running = True
        self._stop_event = threading.Event()
        self._thread = threading.Thread(target=self._poll_loop, daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        self.running = False
        self._stop_event.set()

    def send_command(self, cmd, *args):
        def _run():
            client = MPDClient()
            try:
                client.timeout = 3
                client.connect(self.host, self.port)
                getattr(client, cmd)(*args)
            except Exception as exc:
                print(f"MPD command failed ({cmd}): {exc}")
            finally:
                try:
                    client.disconnect()
                except Exception:
                    pass

        threading.Thread(target=_run, daemon=True).start()

    def _poll_loop(self):
        while self.running and not self._stop_event.is_set():
            client = MPDClient()
            try:
                client.timeout = 5
                client.connect(self.host, self.port)

                while self.running and not self._stop_event.is_set():
                    status = client.status()
                    song = client.currentsong()
                    art_bytes = b""

                    if "file" in song:
                        try:
                            art = client.readpicture(song["file"])
                            if art and "binary" in art:
                                art_bytes = art["binary"]
                        except MPDError:
                            art_bytes = b""

                    self.state_queue.put((True, status, song, art_bytes))
                    client.idle("player", "mixer")

            except (MPDError, ConnectionRefusedError, OSError):
                if not self.running:
                    break
                self.state_queue.put((False, {}, {}, b""))
                self._stop_event.wait(3.0)
            finally:
                try:
                    client.disconnect()
                except Exception:
                    pass


class MarqueeCanvas(tk.Canvas):
    def __init__(self, parent, width, height, bg, fg, font):
        super().__init__(
            parent,
            width=width,
            height=height,
            bg=bg,
            highlightthickness=0,
            bd=0,
        )
        self.fg = fg
        self.font = font
        self.text = ""
        self.offset = 0.0
        self.pause_ticks = 0
        self.overflows = False
        self.text_px = 0
        self.gap_px = 42
        self._after_id = None
        self._stopped = False
        self._tick()

    def set_text(self, text):
        if text == self.text or self._stopped:
            return
        self.text = text
        self.offset = 0.0
        self.pause_ticks = 25
        self._recompute_metrics()
        self._redraw()

    def _recompute_metrics(self):
        try:
            f = tkfont.Font(font=self.font)
            self.text_px = f.measure(self.text)
        except Exception:
            self.text_px = len(self.text) * 8
        self.overflows = self.text_px > (int(self["width"]) + 4)
        
    def _redraw(self):
        if self._stopped:
            return
        self.delete("all")
        w = int(self["width"])
        h = int(self["height"])
        y = h // 2

        if not self.overflows:
            self.create_text(w // 2, y, text=self.text, fill=self.fg, font=self.font, anchor="center")
            return

        step = self.text_px + self.gap_px
        x = int(self.offset) - step
        self.create_text(x, y, text=self.text, fill=self.fg, font=self.font, anchor="w")
        self.create_text(x + step, y, text=self.text, fill=self.fg, font=self.font, anchor="w")

    def _tick(self):
        if self._stopped:
            return
        if self.overflows:
            if self.pause_ticks > 0:
                self.pause_ticks -= 1
            else:
                self.offset += 1.0
                if self.offset >= (self.text_px + self.gap_px):
                    self.offset = 0.0
                    self.pause_ticks = 25
                self._redraw()

        self._after_id = self.after(30, self._tick)

    def stop(self):
        self._stopped = True
        if self._after_id is not None:
            try:
                self.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None


class FlyoutApp:
    WIDTH = 340
    HEIGHT = 400
    COVER_SIZE = 220
    BG = "#202020"
    SURFACE = "#141414"
    FG = "#FFFFFF"
    SUBTLE = "#A6A6A6"

    def __init__(self):
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass

        self._closing = False
        self._flyout_shown = False
        self._ui_queue = queue.Queue()
        self._state_queue = queue.Queue()
        self._tray_ready = threading.Event()
        self._tray_tid = None

        self.root = tk.Tk()
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.attributes("-alpha", 0.0)
        self.root.configure(bg=self.BG)
        self.root.geometry(f"{self.WIDTH}x{self.HEIGHT}+-2000+-2000")
        self.root.update_idletasks()

        self.placeholder_photo = self._make_placeholder_photo()

        self.flyout_x = -2000
        self.flyout_y = -2000
        self.cover_photo = self.placeholder_photo
        self.opened_by_hover = False
        self.last_tray_hover_time = 0.0
        self.hover_candidate_since = None
        self.hide_after_id = None
        self.poll_after_id = None
        self.tray_hwnd = None
        self.tray_hicon = None

        self._build_ui()

        self._tray_thread = threading.Thread(target=self._tray_thread_main, daemon=True)
        self._tray_thread.start()
        self._tray_ready.wait(timeout=3.0)

        self.mpd = MPDController(self._state_queue)
        self.mpd.start()

        self.poll_after_id = self.root.after(60, self._poll_timer)

    def _make_placeholder_photo(self) -> ImageTk.PhotoImage:
        img = Image.new("RGBA", (self.COVER_SIZE, self.COVER_SIZE), (20, 20, 20, 255))
        draw = ImageDraw.Draw(img)
        pad = 56
        draw.ellipse(
            (pad, pad, self.COVER_SIZE - pad, self.COVER_SIZE - pad),
            fill=(38, 38, 38, 255),
            outline=(70, 70, 70, 255),
            width=2,
        )
        cx = self.COVER_SIZE // 2
        cy = self.COVER_SIZE // 2
        r = 18
        draw.polygon(
            [(cx - r // 2, cy - r), (cx - r // 2, cy + r), (cx + r, cy)],
            fill=(140, 140, 140, 255),
        )
        return ImageTk.PhotoImage(img)

    def _build_ui(self):
        outer = tk.Frame(
            self.root,
            bg=self.BG,
            highlightbackground="#3A3A3A",
            highlightthickness=1,
        )
        outer.pack(fill="both", expand=True)

        cover_frame = tk.Frame(
            outer,
            bg=self.SURFACE,
            width=self.COVER_SIZE,
            height=self.COVER_SIZE,
            highlightthickness=0,
        )
        cover_frame.pack(pady=(22, 16))
        cover_frame.pack_propagate(False)

        self.cover_label = tk.Label(
            cover_frame,
            bg=self.SURFACE,
            image=self.placeholder_photo,
            bd=0,
            highlightthickness=0,
        )
        self.cover_label.pack(fill="both", expand=True)

        self.title_marquee = MarqueeCanvas(
            outer,
            width=308,
            height=34,
            bg=self.BG,
            fg=self.FG,
            font=("Segoe UI", 14, "bold"),
        )
        self.title_marquee.pack()
        self.title_marquee.set_text("Not Connected")

        self.artist_marquee = MarqueeCanvas(
            outer,
            width=308,
            height=28,
            bg=self.BG,
            fg=self.SUBTLE,
            font=("Segoe UI", 12),
        )
        self.artist_marquee.pack(pady=(6, 16))
        self.artist_marquee.set_text("Waiting for MPD...")

    def _tray_thread_main(self):
        self._tray_tid = win32api.GetCurrentThreadId()
        hinst = win32api.GetModuleHandle(None)
        class_name = "MPDTaskbarWidgetTrayWnd"

        wc = win32gui.WNDCLASS()
        wc.hInstance = hinst
        wc.lpszClassName = class_name
        wc.lpfnWndProc = self._tray_wnd_proc
        try:
            win32gui.RegisterClass(wc)
        except win32gui.error:
            pass

        hwnd = win32gui.CreateWindow(
            class_name,
            class_name,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            hinst,
            None,
        )
        self.tray_hwnd = hwnd
        self.tray_hicon = make_tray_hicon()

        flags = win32gui.NIF_ICON | win32gui.NIF_MESSAGE
        nid = (hwnd, ID_TRAY_ICON, flags, WM_APP_TRAY, self.tray_hicon, "")
        win32gui.Shell_NotifyIcon(win32gui.NIM_ADD, nid)
        self._tray_ready.set()

        try:
            win32gui.PumpMessages()
        finally:
            try:
                win32gui.Shell_NotifyIcon(win32gui.NIM_DELETE, (hwnd, ID_TRAY_ICON))
            except Exception:
                pass
            if self.tray_hicon:
                try:
                    win32gui.DestroyIcon(self.tray_hicon)
                except Exception:
                    pass
                self.tray_hicon = None
            try:
                win32gui.DestroyWindow(hwnd)
            except Exception:
                pass
            self.tray_hwnd = None

    def _show_context_menu(self, hwnd):
        if self._closing:
            return

        menu = win32gui.CreatePopupMenu()
        win32gui.AppendMenu(menu, win32con.MF_STRING, ID_MENU_QUIT, "Quit")

        px, py = win32gui.GetCursorPos()
        win32gui.SetForegroundWindow(hwnd)
        cmd = win32gui.TrackPopupMenu(
            menu,
            win32con.TPM_RETURNCMD | win32con.TPM_NONOTIFY,
            px,
            py,
            0,
            hwnd,
            None,
        )
        win32gui.PostMessage(hwnd, win32con.WM_NULL, 0, 0)
        win32gui.DestroyMenu(menu)

        if cmd == ID_MENU_QUIT:
            self._ui_queue.put("quit")

    def _tray_wnd_proc(self, hwnd, msg, wparam, lparam):
        if msg == WM_APP_TRAY:
            if self._closing:
                return 0
            if lparam == win32con.WM_LBUTTONUP:
                self._ui_queue.put("pause")
                return 0
            if lparam == win32con.WM_RBUTTONUP:
                self._show_context_menu(hwnd)
                return 0
        elif msg == win32con.WM_DESTROY:
            win32gui.PostQuitMessage(0)
            return 0
        return win32gui.DefWindowProc(hwnd, msg, wparam, lparam)

    def _drain_queues(self):
        while True:
            try:
                action = self._ui_queue.get_nowait()
            except queue.Empty:
                break

            if self._closing:
                return
            try:
                if action == "pause":
                    self.mpd.send_command("pause")
                elif action == "quit":
                    self.quit_app()
                    return
            except Exception:
                pass

        latest_state = None
        while True:
            try:
                latest_state = self._state_queue.get_nowait()
            except queue.Empty:
                break

        if latest_state is not None and not self._closing:
            try:
                self._apply_state(*latest_state)
            except Exception:
                pass

    def _poll_timer(self):
        if self._closing:
            return

        try:
            self._drain_queues()
            if self._closing:
                return

            px, py = win32gui.GetCursorPos()
            over_tray = self._is_cursor_over_tray_icon(px, py)
            over_flyout = self._is_cursor_over_flyout(px, py)
            now = time.monotonic()

            if over_tray:
                self.last_tray_hover_time = now
                if self.hide_after_id is not None:
                    try:
                        self.root.after_cancel(self.hide_after_id)
                    except Exception:
                        pass
                    self.hide_after_id = None

                if not self._flyout_shown:
                    if self.hover_candidate_since is None:
                        self.hover_candidate_since = now
                    elif (now - self.hover_candidate_since) >= 0.12:
                        self.show_flyout(from_hover=True)
            elif over_flyout:
                self.hover_candidate_since = None
                if self.hide_after_id is not None:
                    try:
                        self.root.after_cancel(self.hide_after_id)
                    except Exception:
                        pass
                    self.hide_after_id = None
            else:
                self.hover_candidate_since = None
                if (
                    self._flyout_shown
                    and self.opened_by_hover
                    and (now - self.last_tray_hover_time) > 0.15
                    and self.hide_after_id is None
                ):
                    self.hide_after_id = self.root.after(150, self.hide_flyout)
        except Exception:
            pass
        finally:
            if not self._closing:
                try:
                    self.poll_after_id = self.root.after(60, self._poll_timer)
                except Exception:
                    pass
                
    def _apply_state(self, connected, status, song, art_bytes):
        if self._closing:
            return

        if not connected:
            self.title_marquee.set_text("Disconnected")
            self.artist_marquee.set_text("Reconnecting...")
            self._set_cover_art(b"")
            return

        title = song.get("title") or song.get("file") or "Unknown"
        artist = song.get("artist") or "Unknown Artist"
        self.title_marquee.set_text(title)
        self.artist_marquee.set_text(artist)

        self._set_cover_art(art_bytes)

    def _set_cover_art(self, art_bytes: bytes):
        if art_bytes:
            try:
                img = Image.open(io.BytesIO(art_bytes)).convert("RGBA")
                img = img.resize((self.COVER_SIZE, self.COVER_SIZE), Image.Resampling.LANCZOS)
                photo = ImageTk.PhotoImage(img)
                self.cover_photo = photo
                self.cover_label.config(image=photo)
                return
            except Exception:
                pass

        self.cover_photo = self.placeholder_photo
        self.cover_label.config(image=self.placeholder_photo)

    def _screen_size_px(self):
        sw = win32api.GetSystemMetrics(0)
        sh = win32api.GetSystemMetrics(1)
        return sw or self.root.winfo_screenwidth(), sh or self.root.winfo_screenheight()

    def _position_above_tray(self):
        sw, sh = self._screen_size_px()
        rect = get_tray_icon_rect(self.tray_hwnd, ID_TRAY_ICON)
        px, py = win32gui.GetCursorPos()

        if rect:
            left, top, right, bottom = rect
            cx = (left + right) // 2
            x = cx - (self.WIDTH // 2)
            y = top - self.HEIGHT - 8
            if y < 8:
                y = min(sh - self.HEIGHT - 8, bottom + 8)
        else:
            x = px - (self.WIDTH // 2)
            y = py - self.HEIGHT - 24
            if y < 8:
                y = min(sh - self.HEIGHT - 8, py + 16)

        x = max(8, min(sw - self.WIDTH - 8, x))
        self.flyout_x = x
        self.flyout_y = y
        self.root.geometry(f"{self.WIDTH}x{self.HEIGHT}+{x}+{y}")

    def _apply_win32_topmost_noactivate(self, x: int, y: int, show: bool):
        try:
            tk_hwnd = int(self.root.winfo_id())
            parent_hwnd = win32gui.GetParent(tk_hwnd)
            target_hwnd = parent_hwnd or tk_hwnd
            flags = win32con.SWP_NOACTIVATE | (win32con.SWP_SHOWWINDOW if show else win32con.SWP_HIDEWINDOW)
            win32gui.SetWindowPos(
                target_hwnd,
                win32con.HWND_TOPMOST if show else win32con.HWND_NOTOPMOST,
                x,
                y,
                self.WIDTH,
                self.HEIGHT,
                flags,
            )
        except Exception:
            pass

    def _set_flyout_visible(self, visible: bool):
        if self._closing:
            return
        if visible:
            self._position_above_tray()
            self.root.attributes("-alpha", 1.0)
            self.root.update_idletasks()
            self._apply_win32_topmost_noactivate(self.flyout_x, self.flyout_y, True)
            self._flyout_shown = True
        else:
            self.opened_by_hover = False
            self._flyout_shown = False
            self.flyout_x = -2000
            self.flyout_y = -2000
            self.root.attributes("-alpha", 0.0)
            self.root.geometry(f"{self.WIDTH}x{self.HEIGHT}+-2000+-2000")
            self.root.update_idletasks()

    def show_flyout(self, from_hover=False):
        if self._closing:
            return
        if self.hide_after_id is not None:
            try:
                self.root.after_cancel(self.hide_after_id)
            except Exception:
                pass
            self.hide_after_id = None

        self.opened_by_hover = from_hover
        self._set_flyout_visible(True)

    def hide_flyout(self):
        self.hide_after_id = None
        self._set_flyout_visible(False)

    def _is_cursor_over_tray_icon(self, px: int, py: int) -> bool:
        rect = get_tray_icon_rect(self.tray_hwnd, ID_TRAY_ICON)
        if rect:
            left, top, right, bottom = rect
            return (left - 4 <= px <= right + 4) and (top - 4 <= py <= bottom + 4)

        sw, sh = self._screen_size_px()
        return (px >= sw - 500) and (py >= sh - 72)

    def _is_cursor_over_flyout(self, px: int, py: int) -> bool:
        if not self._flyout_shown:
            return False
        return (
            self.flyout_x - 6 <= px <= self.flyout_x + self.WIDTH + 6
        ) and (
            self.flyout_y - 6 <= py <= self.flyout_y + self.HEIGHT + 16
        )

    def quit_app(self):
        if self._closing:
            return
        self._closing = True
        self.mpd.stop()
        self.title_marquee.stop()
        self.artist_marquee.stop()

        for timer_id in (self.hide_after_id, self.poll_after_id):
            if timer_id is not None:
                try:
                    self.root.after_cancel(timer_id)
                except Exception:
                    pass

        if self._tray_tid:
            try:
                win32gui.PostThreadMessage(self._tray_tid, win32con.WM_QUIT, 0, 0)
            except Exception:
                pass

        try:
            self.root.quit()
            self.root.destroy()
        except Exception:
            pass

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    FlyoutApp().run()
