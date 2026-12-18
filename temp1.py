"""
Consent-based screen text capture.

- Runs in the system tray.
- Ctrl+Alt+C (or tray menu > Capture region): select a part of the screen (Esc cancels).
- The text in that part is read with EasyOCR. You choose a label for each line.
- Ctrl+Alt+X (or tray menu > Manage records): view, search, sort, edit and delete saved records.
- Records are stored in captures.json.
"""

import ctypes
import json
import queue
import re
import threading
from datetime import datetime
from pathlib import Path
import tkinter as tk

import customtkinter as ctk
import easyocr
import numpy as np
import pystray
from PIL import Image, ImageDraw, ImageGrab, ImageTk
from pynput import keyboard


# ---------------------------------------------------------------- settings

DATA_FILE = Path("captures.json")
CAPTURE_HOTKEY = "<ctrl>+<alt>+c"
RECORDS_HOTKEY = "<ctrl>+<alt>+x"
MIN_CONFIDENCE = 0.1

BG = "#f5f6f8"
BLUE = "#2563eb"
BLUE_HOVER = "#1d4ed8"
GREEN = "#16a34a"
GREEN_HOVER = "#15803d"
PURPLE = "#7c3aed"
PURPLE_HOVER = "#6d28d9"
GRAY = "#6b7280"
GRAY_HOVER = "#4b5563"

LABELS = ["URL", "Country", "Name", "UserName", "Email", "Phone", "Status", "Job", "Gender", "Address", "Date", "Notes"]
NOTE_LABELS = {"notes", "note"}
COLUMNS = ["Time", "URL", "Name", "UserName", "Email", "Phone", "Status"]
STYLES = {
    "info": BLUE,
    "success": GREEN,
    "warning": "#d97706",
    "danger": "#dc2626",
}

# Things shared by the whole program
commands = queue.Queue()   # the tray and hotkeys put words here; the window reads them
reader = None              # EasyOCR reader
icon = None                # tray icon
root = None                # hidden main Tk window
records_window = None      # the Manage records window, if it is open


# ---------------------------------------------------------------- saved data

def load_records():
    if not DATA_FILE.exists():
        return []
    try:
        data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        # Keep the broken file so no data is lost, then start a new one.
        DATA_FILE.rename(DATA_FILE.with_suffix(".broken.json"))
        return []
    return data if isinstance(data, list) else []


def save_records(records):
    DATA_FILE.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")


def fields_of(record):
    """Return {label: [value, ...]} for a record. Also reads the old 'text' format."""
    if "fields" in record:
        raw = record["fields"]
    elif "text" in record:
        raw = {"Text": record["text"]}
    else:
        raw = {}
    return {key: (value if isinstance(value, list) else [value]) for key, value in raw.items()}


def cell_text(record, column):
    if column == "Time":
        return record.get("time", "").split("T")[0]
    return "\n".join(str(v) for v in fields_of(record).get(column, []))


def merge_fields(pairs):
    """
    pairs: list of (label, value).
    The same label used more than once becomes ONE field,
    and its values are joined with a new line character.
    """
    grouped = {}
    for key, value in pairs:
        grouped.setdefault(key, []).append(value)
    return {key: ["\n".join(values)] for key, values in grouped.items()}


def is_note_label(label):
    return label.strip().lower() in NOTE_LABELS


# ---------------------------------------------------------------- drawn icons

def _icon_canvas(size):
    big = size * 4  # draw large, then shrink for smooth edges
    img = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    return img, ImageDraw.Draw(img), big


def make_trash_icon(size=18, color="#b91c1c"):
    img, d, s = _icon_canvas(size)
    d.rounded_rectangle([s * 0.18, s * 0.28, s * 0.82, s * 0.36], radius=s * 0.03, fill=color)  # lid
    d.rectangle([s * 0.40, s * 0.12, s * 0.60, s * 0.28], fill=color)                           # handle
    d.rounded_rectangle([s * 0.26, s * 0.40, s * 0.74, s * 0.90], radius=s * 0.06, fill=color)  # bin
    return img.resize((size, size), Image.LANCZOS)


def make_plus_icon(size=16, color="white"):
    img, d, s = _icon_canvas(size)
    w = s * 0.16
    d.rounded_rectangle([s * 0.5 - w / 2, s * 0.15, s * 0.5 + w / 2, s * 0.85], radius=w / 2, fill=color)
    d.rounded_rectangle([s * 0.15, s * 0.5 - w / 2, s * 0.85, s * 0.5 + w / 2], radius=w / 2, fill=color)
    return img.resize((size, size), Image.LANCZOS)


def make_pencil_icon(size=16, color="#2563eb"):
    img, d, s = _icon_canvas(size)
    d.line([(s * 0.22, s * 0.78), (s * 0.72, s * 0.28)], fill=color, width=int(s * 0.18))
    d.polygon([(s * 0.70, s * 0.14), (s * 0.86, s * 0.30), (s * 0.76, s * 0.40), (s * 0.60, s * 0.24)], fill=color)
    d.polygon([(s * 0.22, s * 0.78), (s * 0.12, s * 0.90), (s * 0.30, s * 0.82)], fill=color)
    return img.resize((size, size), Image.LANCZOS)


def icon_image(maker, size, color):
    return ctk.CTkImage(light_image=maker(size, color), size=(size, size))


def soft_break(text):
    """Add an invisible break after / @ . - _ so long text can wrap."""
    return re.sub(r"([/@._\-])", lambda m: m.group(1) + "​", text)


def setup_columns(frame):
    """Same column layout for the header and the rows, so they line up."""
    frame.grid_columnconfigure(0, minsize=40, weight=0)     # checkbox
    frame.grid_columnconfigure(1, minsize=100, weight=0)    # Time
    for c in range(2, 8):                                   # URL, Name, UserName, Email, Phone, Status
        frame.grid_columnconfigure(c, minsize=100, weight=1, uniform="fields")  # share the free width
    frame.grid_columnconfigure(8, minsize=44, weight=0)     # edit icon
    frame.grid_columnconfigure(9, minsize=44, weight=0)     # delete icon


# ---------------------------------------------------------------- small notices

def alive(widget):
    try:
        return widget is not None and bool(widget.winfo_exists())
    except tk.TclError:
        return False


class Toast(ctk.CTkToplevel):
    """
    A one-word notice at the top-right of a window.
    Normal: fades in, stays a moment, fades out.
    Confirm: waits for a click (yes) or Esc (no). Use self.result afterwards.
    """

    def __init__(self, master, word, kind="info", anchor=None, confirm=False):
        super().__init__(master)
        self.result = False
        self.confirm = confirm
        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self.attributes("-alpha", 0.0)

        card = ctk.CTkFrame(self, fg_color=STYLES.get(kind, BLUE), corner_radius=10)
        card.pack()
        label = ctk.CTkLabel(card, text=word, text_color="white", font=ctk.CTkFont(size=14, weight="bold"))
        label.pack(padx=18, pady=8)

        self.update_idletasks()
        width, height = self.winfo_reqwidth(), self.winfo_reqheight()
        if anchor is not None and alive(anchor) and anchor.winfo_viewable():
            x = anchor.winfo_rootx() + anchor.winfo_width() - width - 16
            y = anchor.winfo_rooty() + 16
        else:
            x = self.winfo_screenwidth() - width - 16
            y = 16
        self.geometry(f"+{x}+{y}")

        if confirm:
            for widget in (card, label):
                widget.bind("<Button-1>", lambda e: self.finish(True))
            self.bind("<Escape>", lambda e: self.finish(False))
            self.after(50, self.focus_force)
        else:
            self.after(10, self.fade_in)
            self.after(900, self.fade_out)

    def fade_in(self, alpha=0.0):
        if not alive(self):
            return
        alpha = min(1.0, alpha + 0.08)
        self.attributes("-alpha", alpha)
        if alpha < 1.0:
            self.after(20, lambda: self.fade_in(alpha))

    def fade_out(self, alpha=1.0):
        if not alive(self):
            return
        alpha = max(0.0, alpha - 0.07)
        self.attributes("-alpha", alpha)
        if alpha > 0.0:
            self.after(20, lambda: self.fade_out(alpha))
        else:
            self.destroy()

    def finish(self, result):
        self.result = result
        self.destroy()


def notice(word, kind="info", parent=None):
    Toast(root, word, kind, anchor=parent)


def ask_delete(parent, count=1):
    if count == 1:
        message = "Delete this record?"
    else:
        message = f"Delete {count} checked record(s)?"
    return ask_yes_no(parent, message)


class AlertDialog(ctk.CTkToplevel):
    """A small question box with Yes and No buttons. No title bar."""

    def __init__(self, master, message, anchor=None):
        super().__init__(master)
        self.result = False
        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self.configure(fg_color="white")

        card = ctk.CTkFrame(self, fg_color="white", corner_radius=14, border_width=1, border_color="#d1d5db")
        card.pack(padx=2, pady=2)
        ctk.CTkLabel(card, text=message, font=ctk.CTkFont(size=14), text_color="#111827").pack(padx=28, pady=(22, 16))

        buttons = ctk.CTkFrame(card, fg_color="white")
        buttons.pack(pady=(0, 18))
        ctk.CTkButton(buttons, text="Yes", width=96, height=34, corner_radius=8,
                      fg_color=BLUE, hover_color=BLUE_HOVER, text_color="white",
                      command=lambda: self.finish(True)).pack(side="left", padx=8)
        ctk.CTkButton(buttons, text="No", width=96, height=34, corner_radius=8,
                      fg_color="white", hover_color="#f3f4f6", text_color="#111827",
                      command=lambda: self.finish(False)).pack(side="left", padx=8)

        self.update_idletasks()
        width, height = self.winfo_reqwidth(), self.winfo_reqheight()
        if anchor is not None and alive(anchor) and anchor.winfo_viewable():
            x = anchor.winfo_rootx() + (anchor.winfo_width() - width) // 2
            y = anchor.winfo_rooty() + (anchor.winfo_height() - height) // 2
        else:
            x = (self.winfo_screenwidth() - width) // 2
            y = (self.winfo_screenheight() - height) // 2
        self.geometry(f"+{x}+{y}")

        self.bind("<Return>", lambda e: self.finish(True))
        self.bind("<Escape>", lambda e: self.finish(False))
        self.after(50, self.focus_force)

    def finish(self, result):
        self.result = result
        self.destroy()


def ask_yes_no(parent, message):
    dialog = AlertDialog(root, message, anchor=parent)
    dialog.wait_window()
    return dialog.result


# ---------------------------------------------------------------- region capture

class RegionSelector(tk.Toplevel):
    """Shows a frozen screenshot. The user drags a box. Esc cancels."""

    def __init__(self, master, screenshot, on_done):
        super().__init__(master)
        self.screenshot = screenshot
        self.on_done = on_done
        self.done = False
        self.start = None
        self.rect = None

        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self.geometry(f"{screenshot.width}x{screenshot.height}+0+0")

        self.photo = ImageTk.PhotoImage(screenshot)
        self.canvas = tk.Canvas(self, width=screenshot.width, height=screenshot.height,
                                highlightthickness=0, cursor="crosshair")
        self.canvas.pack(fill="both", expand=True)
        self.canvas.create_image(0, 0, anchor="nw", image=self.photo)
        self.canvas.bind("<ButtonPress-1>", self.on_press)
        self.canvas.bind("<B1-Motion>", self.on_drag)
        self.canvas.bind("<ButtonRelease-1>", self.on_release)
        self.bind("<Escape>", lambda e: self.finish(None))
        self.after(50, self.focus_force)

    def on_press(self, e):
        self.start = (e.x, e.y)
        self.rect = self.canvas.create_rectangle(e.x, e.y, e.x, e.y, outline=BLUE, width=2)

    def on_drag(self, e):
        if self.rect is not None and self.start is not None:
            self.canvas.coords(self.rect, self.start[0], self.start[1], e.x, e.y)

    def on_release(self, e):
        if self.start is None:
            self.finish(None)
            return
        x1, x2 = sorted((self.start[0], e.x))
        y1, y2 = sorted((self.start[1], e.y))
        x1, y1 = max(0, x1), max(0, y1)
        x2, y2 = min(self.screenshot.width, x2), min(self.screenshot.height, y2)
        if x2 - x1 < 5 or y2 - y1 < 5:
            self.finish(None)
            return
        self.finish(self.screenshot.crop((x1, y1, x2, y2)))

    def finish(self, crop):
        if self.done:
            return
        self.done = True
        self.destroy()
        self.on_done(crop)


def start_capture():
    screenshot = ImageGrab.grab()
    RegionSelector(root, screenshot, on_done=handle_crop)


def handle_crop(crop):
    if crop is None:
        return
    # Enlarge the image first, so small symbols such as dots are easier to read.
    big = crop.resize((crop.width * 2, crop.height * 2), Image.LANCZOS)
    # Lower detection thresholds so faint or very small marks (like dots) are found too.
    result = reader.readtext(np.array(big), text_threshold=0.4, low_text=0.2)
    lines = [text.strip() for _, text, conf in result if conf >= MIN_CONFIDENCE and text.strip()]
    if not lines:
        notice("Empty", "warning")
        return
    ReviewWindow(root, lines)


# ---------------------------------------------------------------- review window

class ReviewWindow(ctk.CTkToplevel):
    """Shows the text lines. The user picks a label for each line, then saves."""

    def __init__(self, master, lines):
        super().__init__(master)
        self.title("Review captured text")
        self.geometry("780x640")
        self.configure(fg_color=BG)
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.bind("<Escape>", lambda e: self.close())

        self.rows = []
        self.row_counter = 0
        self.select_all_var = tk.IntVar(value=0)

        ctk.CTkLabel(self, text="Review captured text", font=ctk.CTkFont(size=20, weight="bold"),
                     text_color="#111827").pack(anchor="w", padx=24, pady=(20, 0))
        ctk.CTkLabel(self, text="Choose or type a label for each line. Blank labels are skipped.",
                     text_color=GRAY).pack(anchor="w", padx=24, pady=(4, 12))

        top = ctk.CTkFrame(self, fg_color="transparent")
        top.pack(fill="x", padx=24)
        ctk.CTkCheckBox(top, text="All", variable=self.select_all_var, command=self.toggle_all).pack(side="left")
        ctk.CTkButton(top, text="Delete", image=icon_image(make_trash_icon, 16, "white"), compound="left",
                      fg_color=PURPLE, hover_color=PURPLE_HOVER, text_color="white", width=110, height=34,
                      command=self.delete_selected).pack(side="right")
        ctk.CTkButton(top, text="Add", image=icon_image(make_plus_icon, 16, "white"), compound="left",
                      fg_color=GREEN, hover_color=GREEN_HOVER, text_color="white", width=110, height=34,
                      command=self.add_row).pack(side="right", padx=(0, 10))

        # A plain scrolling area. Each row is its own box, so nothing overlaps.
        wrap = ctk.CTkFrame(self, fg_color="#e5e7eb", corner_radius=10)
        wrap.pack(fill="both", expand=True, padx=24, pady=12)
        self.canvas = tk.Canvas(wrap, bg="#e5e7eb", highlightthickness=0)
        scroll = tk.Scrollbar(wrap, orient="vertical", command=self.canvas.yview)
        scroll.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True, padx=(8, 0), pady=8)
        self.canvas.configure(yscrollcommand=scroll.set)
        self.list_frame = tk.Frame(self.canvas, bg="#e5e7eb")
        window_id = self.canvas.create_window((0, 0), window=self.list_frame, anchor="nw")
        self.list_frame.bind("<Configure>", lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(window_id, width=e.width))
        self.canvas.bind("<Enter>", lambda e: self.canvas.bind_all("<MouseWheel>", self.on_wheel))
        self.canvas.bind("<Leave>", lambda e: self.canvas.unbind_all("<MouseWheel>"))
        for line in lines:
            self.add_row(line)

        bottom = ctk.CTkFrame(self, fg_color="transparent")
        bottom.pack(pady=(0, 20))
        ctk.CTkButton(bottom, text="Save", fg_color=BLUE, hover_color=BLUE_HOVER, text_color="white",
                      width=140, height=38, command=self.save).pack(side="left", padx=8)
        ctk.CTkButton(bottom, text="Discard", fg_color=GRAY, hover_color=GRAY_HOVER, text_color="white",
                      width=140, height=38, command=self.close).pack(side="left", padx=8)

        self.after(50, self.focus_force)

    def on_wheel(self, e):
        self.canvas.yview_scroll(int(-e.delta / 120), "units")

    def add_row(self, line=""):
        row = ctk.CTkFrame(self.list_frame, fg_color="white", corner_radius=8)
        row.pack(fill="x", padx=8, pady=5)

        item = {"frame": row}
        item["check"] = ctk.CTkCheckBox(row, text="", width=24, command=self.sync_select_all)
        item["check"].pack(side="left", padx=(12, 8), pady=10)

        item["trash"] = ctk.CTkButton(row, text="", image=icon_image(make_trash_icon, 18, "#b91c1c"),
                                      width=32, height=32, fg_color="transparent", hover_color="#f3f4f6",
                                      command=lambda: self.remove_row(item))
        item["trash"].pack(side="right", padx=(0, 10), pady=10)

        # Changing the dropdown checks the row.
        label_var = tk.StringVar(value="")
        item["label"] = ctk.CTkComboBox(row, values=LABELS, variable=label_var, width=150, height=32)
        item["label"].pack(side="left", padx=(0, 10), pady=10)
        label_var.trace_add("write", lambda *a: self.set_row_checked(item, True))

        # Typing text checks the row. Deleting all the text unchecks it.
        text_var = tk.StringVar(value=line)
        item["entry"] = ctk.CTkEntry(row, height=32, textvariable=text_var)
        item["entry"].pack(side="left", fill="x", expand=True, padx=(0, 10), pady=10)
        text_var.trace_add("write", lambda *a: self.set_row_checked(item, bool(text_var.get().strip())))

        self.rows.append(item)
        self.canvas.after(50, lambda: self.canvas.configure(scrollregion=self.canvas.bbox("all")))

    def set_row_checked(self, item, value):
        if value:
            item["check"].select()
        else:
            item["check"].deselect()
        self.sync_select_all()

    def remove_row(self, item):
        if item in self.rows:
            self.rows.remove(item)
        item["frame"].destroy()
        self.sync_select_all()

    def delete_selected(self):
        selected = [item for item in self.rows if item["check"].get()]
        if not selected:
            notice("Select", "warning", self)
            return
        for item in selected:
            self.remove_row(item)

    def toggle_all(self):
        value = self.select_all_var.get()
        for item in self.rows:
            if value:
                item["check"].select()
            else:
                item["check"].deselect()

    def sync_select_all(self):
        states = [item["check"].get() for item in self.rows]
        self.select_all_var.set(1 if states and all(states) else 0)

    def save(self):
        # Only the CHECKED rows are saved. Unchecked rows are left out.
        checked = [item for item in self.rows if item["check"].get()]
        if not checked:
            notice("Select", "warning", self)
            return
        pairs = []
        for item in checked:
            key = item["label"].get().strip()
            value = item["entry"].get().strip()
            if key and value:
                pairs.append((key, value))
        if not pairs:
            notice("Empty", "warning", self)
            return
        count = len(pairs)
        if not ask_yes_no(self, f"Save {count} checked line(s) to your records?"):
            return
        fields = merge_fields(pairs)
        records = load_records()
        records.append({"time": datetime.now().isoformat(timespec="seconds"), "fields": fields})
        save_records(records)
        notice("Saved", "success", self)
        self.close()

    def close(self):
        self.destroy()


# ---------------------------------------------------------------- record editor

def read_box(box):
    if isinstance(box, ctk.CTkTextbox):
        return box.get("1.0", "end-1c").strip()
    return box.get().strip()


class RecordEditor(ctk.CTkToplevel):
    """Edit one saved record. Notes (or any multi-line value) uses a bigger box."""

    def __init__(self, master, record, on_save):
        super().__init__(master)
        self.title("Edit record")
        self.geometry("720x560")
        self.configure(fg_color=BG)
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.bind("<Escape>", lambda e: self.close())
        self.on_save = on_save
        self.rows = []

        ctk.CTkLabel(self, text="Edit record", font=ctk.CTkFont(size=20, weight="bold"),
                     text_color="#111827").pack(anchor="w", padx=24, pady=(20, 0))
        ctk.CTkLabel(self, text=f"Saved at {record.get('time', '')}", text_color=GRAY).pack(anchor="w", padx=24, pady=(4, 12))

        self.list_frame = ctk.CTkScrollableFrame(self, fg_color="#e5e7eb", corner_radius=10)
        self.list_frame.pack(fill="both", expand=True, padx=24)

        bar = ctk.CTkFrame(self, fg_color="transparent")
        bar.pack(fill="x", padx=24, pady=12)
        ctk.CTkButton(bar, text="Add field", image=icon_image(make_plus_icon, 16, "white"), compound="left",
                      fg_color=GREEN, hover_color=GREEN_HOVER, text_color="white", width=130, height=34,
                      command=self.add_row).pack(side="left")
        ctk.CTkButton(bar, text="Cancel", fg_color=GRAY, hover_color=GRAY_HOVER, text_color="white",
                      width=110, height=36, command=self.close).pack(side="right")
        ctk.CTkButton(bar, text="Save", fg_color=BLUE, hover_color=BLUE_HOVER, text_color="white",
                      width=110, height=36, command=self.save).pack(side="right", padx=(0, 10))

        for label, values in fields_of(record).items():
            self.add_row(label, "\n".join(str(v) for v in values))
        if not self.rows:
            self.add_row()

        self.after(50, self.focus_force)

    def add_row(self, label="", value=""):
        frame = ctk.CTkFrame(self.list_frame, fg_color="white", corner_radius=8)
        frame.pack(fill="x", padx=8, pady=5)

        item = {"frame": frame, "var": tk.StringVar(value=label)}
        item["note"] = is_note_label(label)
        item["multi"] = item["note"] or "\n" in value

        combo = ctk.CTkComboBox(frame, values=LABELS, variable=item["var"], width=150, height=32)
        combo.pack(side="left", padx=(10, 8), pady=10)
        item["var"].trace_add("write", lambda *a, it=item: self.on_label_change(it))

        trash = ctk.CTkButton(frame, text="", image=icon_image(make_trash_icon, 18, "#b91c1c"),
                              width=32, height=32, fg_color="transparent", hover_color="#f3f4f6",
                              command=lambda: self.delete_row(item))
        trash.pack(side="right", padx=(0, 10))

        item["box"] = self.make_box(item, value)
        self.place_box(item)
        self.rows.append(item)

    def make_box(self, item, value):
        if item["multi"]:
            box = ctk.CTkTextbox(item["frame"], height=110, wrap="word", corner_radius=8)
            box.insert("1.0", value)
        else:
            box = ctk.CTkEntry(item["frame"], height=32)
            box.insert(0, value.replace("\n", " "))
        return box

    def place_box(self, item):
        item["box"].pack(side="left", fill="x", expand=True, padx=(0, 8), pady=10)

    def on_label_change(self, item):
        if "box" not in item:
            return
        is_note = is_note_label(item["var"].get())
        if is_note == item["note"]:
            return
        item["note"] = is_note
        want_multi = is_note or "\n" in read_box(item["box"])
        if want_multi == item["multi"]:
            return
        value = read_box(item["box"])
        item["box"].destroy()
        item["multi"] = want_multi
        item["box"] = self.make_box(item, value)
        self.place_box(item)

    def delete_row(self, item):
        if item in self.rows:
            self.rows.remove(item)
        item["frame"].destroy()

    def save(self):
        pairs = []
        for item in self.rows:
            key = item["var"].get().strip()
            value = read_box(item["box"])
            if key and value:
                pairs.append((key, value))
        if not pairs:
            notice("Empty", "warning", self)
            return
        if not ask_yes_no(self, "Save changes to this record?"):
            return
        self.on_save(merge_fields(pairs))
        self.close()

    def close(self):
        self.destroy()


# ---------------------------------------------------------------- records manager

# Width of each column in pixels. URL and Job grow when the window is widened.
FIELD_WIDTHS = {
    "Time": 96, "URL": 200, "Country": 100, "Name": 110, "UserName": 120,
    "Email": 170, "Phone": 110, "Status": 100, "Job": 200,
}
GROW_FIELDS = {"URL", "Job"}
CELL_HOVER = "#eff6ff"  # light blue, shown under the mouse so you can see the cell
STRIPE = "#f3f6fb"      # light gray-blue, used on every other row


def table_columns(frame):
    """Column layout used by the header and by every row, so they line up."""
    frame.grid_columnconfigure(0, minsize=40, weight=0)      # checkbox
    frame.grid_columnconfigure(1, minsize=50, weight=0)      # No
    for c, name in enumerate(RecordsManager.FIELDS, start=2):  # Time, URL, Country, ...
        frame.grid_columnconfigure(c, minsize=FIELD_WIDTHS[name],
                                   weight=1 if name in GROW_FIELDS else 0)
    frame.grid_columnconfigure(11, minsize=44, weight=0)     # edit icon
    frame.grid_columnconfigure(12, minsize=44, weight=0)     # delete icon


class RecordsManager(ctk.CTkToplevel):
    """
    A table of saved records.
    - Click a column name to sort. Type in a box under a column name to search.
    - Click a data cell to copy it. Double-click a data cell to edit it:
      Enter saves (Ctrl+Enter in multi-line cells), Esc cancels. Time cannot be edited.
    - Pencil = full editor, trash = delete. The mouse wheel scrolls. The header stays at the top.
    """

    FIELDS = ["Time", "URL", "Country", "Name", "UserName", "Email", "Phone", "Status", "Job"]

    def __init__(self, master):
        super().__init__(master)
        self.title("Manage saved records")
        self.geometry("1500x660")
        self.configure(fg_color=BG)
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.bind("<Escape>", self.on_escape)
        self.bind("<F5>", lambda e: self.refresh())
        self.bind_all("<MouseWheel>", self.on_wheel)  # mouse wheel scrolls the rows

        self.records = []
        self.sort_column = None
        self.sort_desc = False
        self.checks = []          # (checkbox, record index) for rows on screen
        self.search_vars = {}
        self.arrow_labels = {}
        self.select_all_var = tk.IntVar(value=0)
        self.editing = None       # the cell being edited, if any
        self._pending_copy = None

        top = ctk.CTkFrame(self, fg_color="transparent")
        top.pack(fill="x", padx=20, pady=(16, 8))
        ctk.CTkLabel(top, text="Manage saved records", font=ctk.CTkFont(size=18, weight="bold"),
                     text_color="#111827").pack(side="left")
        # editing hint: shown here, in blue, while a cell is being edited
        self.hint_label = ctk.CTkLabel(top, text="", text_color=BLUE, font=ctk.CTkFont(size=13, weight="bold"))
        self.hint_label.pack(side="left", padx=(24, 0))
        self.count_label = ctk.CTkLabel(top, text="", text_color=GRAY)
        self.count_label.pack(side="right")
        # always-visible tip, so users know how to edit and copy
        ctk.CTkLabel(top, text="Double-click a cell to edit   ·   Click a cell to copy", text_color=GRAY,
                     font=ctk.CTkFont(size=12)).pack(side="right", padx=(0, 24))

        # header: fixed at the top, does not scroll
        self.header = ctk.CTkFrame(self, fg_color="white", corner_radius=10)
        self.header.pack(fill="x", padx=(20, 36))  # right space = scrollbar width below
        table_columns(self.header)
        ctk.CTkCheckBox(self.header, text="", width=24, variable=self.select_all_var,
                        command=self.toggle_all_checks).grid(row=0, column=0, rowspan=2, padx=(10, 4), pady=10)
        ctk.CTkLabel(self.header, text="No", font=ctk.CTkFont(size=13, weight="bold"),
                     text_color="#111827").grid(row=0, column=1, rowspan=2, pady=10)

        for i, name in enumerate(self.FIELDS):
            col = i + 2
            head = ctk.CTkFrame(self.header, fg_color="transparent", width=20, height=28)
            head.grid(row=0, column=col, sticky="ew", padx=4, pady=(10, 2))
            title = ctk.CTkLabel(head, text=name, font=ctk.CTkFont(size=13, weight="bold"), text_color="#111827")
            title.place(relx=0.5, rely=0.5, anchor="center")
            arrow = ctk.CTkLabel(head, text="↕", text_color=GRAY, width=18)
            arrow.place(relx=1.0, rely=0.5, anchor="e", x=-4)
            for widget in (title, arrow):
                widget.bind("<Button-1>", lambda e, c=name: self.toggle_sort(c))
            self.arrow_labels[name] = arrow

            var = tk.StringVar(value="")
            var.trace_add("write", lambda *a: self.refresh())
            self.search_vars[name] = var
            ctk.CTkEntry(self.header, textvariable=var, placeholder_text="Search", height=28, width=30).grid(
                row=1, column=col, sticky="ew", padx=4, pady=(0, 10))

        # table: the rows scroll. The scrollbar is 16 px wide, so the rows line up with the header.
        table = ctk.CTkFrame(self, fg_color="white", corner_radius=10)
        table.pack(fill="both", expand=True, padx=20, pady=(4, 12))
        self.canvas = tk.Canvas(table, bg="white", highlightthickness=0)
        scroll = tk.Scrollbar(table, orient="vertical", command=self.canvas.yview, width=16)
        scroll.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.canvas.configure(yscrollcommand=scroll.set)
        self.body = tk.Frame(self.canvas, bg="white")
        window_id = self.canvas.create_window((0, 0), window=self.body, anchor="nw")
        self.body.bind("<Configure>", lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(window_id, width=e.width))

        bottom = ctk.CTkFrame(self, fg_color="transparent")
        bottom.pack(fill="x", padx=20, pady=(0, 16))
        ctk.CTkButton(bottom, text="Delete", image=icon_image(make_trash_icon, 16, "white"), compound="left",
                      fg_color=PURPLE, hover_color=PURPLE_HOVER, text_color="white", width=120, height=36,
                      command=self.delete_checked).pack(side="right")
        ctk.CTkButton(bottom, text="Close", fg_color=GRAY, hover_color=GRAY_HOVER, text_color="white",
                      width=120, height=36, command=self.close).pack(side="right", padx=(0, 10))

        self.refresh()
        self.after(50, self.focus_force)

    # ----- building the table

    def refresh(self):
        self.cancel_edit()
        self.records = load_records()
        self.select_all_var.set(0)
        for widget in self.body.winfo_children():
            widget.destroy()
        self.checks = []
        self.cell_labels = {}  # (record index, column) -> label, used to open the editor
        for name, arrow in self.arrow_labels.items():
            arrow.configure(text=self.arrow_for(name))

        rows = self.visible_rows()
        self.count_label.configure(text=f"{len(rows)} of {len(self.records)} record(s)")
        if not rows:
            tk.Label(self.body, text="No records.", bg="white", fg=GRAY).pack(pady=30)

        for number, (index, record) in enumerate(rows, start=1):
            # Each row is its own box, so a tall row never pushes the other rows around.
            # zebra stripes: every other row gets a light background, so rows are easier to follow
            stripe = "white" if number % 2 else STRIPE
            row = tk.Frame(self.body, bg=stripe)
            row.pack(fill="x", pady=2)
            table_columns(row)
            row.grid_rowconfigure(0, minsize=40)  # every row is at least this tall, so each cell is easy to click

            check = ctk.CTkCheckBox(row, text="", width=24)
            check.grid(row=0, column=0, padx=(10, 4), pady=6)
            self.checks.append((check, index))
            tk.Label(row, text=str(number), bg=stripe, fg="#111827", font=("Segoe UI", 10)).grid(
                row=0, column=1, pady=6)

            for i, name in enumerate(self.FIELDS):
                value = cell_text(record, name)
                # an empty cell shows a faint dash, so it is visible and can be double-clicked
                shown = soft_break(value) if value else "–"
                fg = "#111827" if value else "#c4c8d0"
                label = tk.Label(row, text=shown, bg=stripe, fg=fg, font=("Segoe UI", 10),
                                 anchor="center", justify="center", wraplength=FIELD_WIDTHS[name] - 16)
                # the label fills the whole cell, so the whole cell is the click target
                label.grid(row=0, column=i + 2, sticky="nsew", padx=2, pady=2)
                label.bind("<Enter>", lambda e, lbl=label: lbl.configure(bg=CELL_HOVER))
                label.bind("<Leave>", lambda e, lbl=label, bg=stripe: lbl.configure(bg=bg))
                label.bind("<Button-1>", lambda e, t=value: self.schedule_copy(t))
                self.cell_labels[(index, name)] = label
                label.bind("<Double-Button-1>",
                           lambda e, idx=index, c=name: self.request_edit(idx, c))

            ctk.CTkButton(row, text="", image=icon_image(make_pencil_icon, 16, BLUE),
                          width=32, height=32, fg_color="transparent", hover_color="#e5e7eb",
                          command=lambda idx=index: self.open_editor(idx)).grid(row=0, column=11, pady=4)
            ctk.CTkButton(row, text="", image=icon_image(make_trash_icon, 18, "#b91c1c"),
                          width=32, height=32, fg_color="transparent", hover_color="#e5e7eb",
                          command=lambda idx=index: self.delete_one(idx)).grid(row=0, column=12, padx=(0, 8), pady=4)

        self.body.update_idletasks()
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))
        self.canvas.yview_moveto(0.0)  # always start at the top of the list

    def arrow_for(self, name):
        if self.sort_column != name:
            return "↕"
        return "▼" if self.sort_desc else "▲"

    def visible_rows(self):
        rows = []
        for index, record in enumerate(self.records):
            keep = True
            for column, var in self.search_vars.items():
                query = var.get().strip().lower()
                if query and query not in cell_text(record, column).lower():
                    keep = False
                    break
            if keep:
                rows.append((index, record))
        if self.sort_column:
            rows.sort(key=lambda item: cell_text(item[1], self.sort_column).lower(), reverse=self.sort_desc)
        return rows

    def toggle_sort(self, column):
        if self.sort_column != column:
            self.sort_column, self.sort_desc = column, False
        elif not self.sort_desc:
            self.sort_desc = True
        else:
            self.sort_column, self.sort_desc = None, False
        self.refresh()

    def on_wheel(self, e):
        if alive(self) and alive(self.canvas):
            self.canvas.yview_scroll(int(-e.delta / 120), "units")

    def toggle_all_checks(self):
        value = self.select_all_var.get()
        for check, _ in self.checks:
            if value:
                check.select()
            else:
                check.deselect()

    # ----- copy on single click

    def schedule_copy(self, text):
        # Wait a moment, so a double-click edits the cell instead of copying it.
        if self._pending_copy is not None:
            self.after_cancel(self._pending_copy)
        self._pending_copy = self.after(250, lambda: self.run_copy(text))

    def run_copy(self, text):
        self._pending_copy = None
        # an empty cell has nothing to copy, so stay silent instead of showing a notice
        if alive(self) and text.strip():
            self.copy_cell(text)

    def copy_cell(self, text):
        if not text.strip():
            notice("Empty", "warning", self)
            return
        self.clipboard_clear()
        self.clipboard_append(text)
        notice("Copied", "success", self)

    # ----- editing a cell by double-click

    def request_edit(self, index, column):
        # Double-clicking a cell. If another cell is being typed in, save that one first,
        # so the typed text is not lost, then open the new cell.
        if self.editing:
            self.save_edit()
            self.after(60, lambda: self.request_edit(index, column))
            return
        label = self.cell_labels.get((index, column))
        if label is not None:
            self.start_edit(index, column, label)

    def start_edit(self, index, column, label):
        if self._pending_copy is not None:
            self.after_cancel(self._pending_copy)
            self._pending_copy = None
        if self.editing:
            self.cancel_edit()
        if column == "Time":
            return  # the date is read-only

        value = cell_text(self.records[index], column)
        multi = "\n" in value
        info = label.grid_info()
        label.grid_remove()
        # A rounded, blue-bordered box with a fixed size that fits inside its cell.
        # The size is fixed, so the box cannot push the column wider.
        # Same look as the header search boxes: light fill, gray border, rounded, height 28.
        # The colors are set explicitly, so the box does not change color when it has focus.
        cell_width = FIELD_WIDTHS[column] - 8
        style = dict(fg_color="#F9F9FA", border_color="#979DA2", border_width=2, corner_radius=6,
                     text_color="#111827")
        if multi:
            widget = ctk.CTkTextbox(label.master, width=cell_width, height=72, wrap="word", **style)
            widget.insert("1.0", value)
            inner = widget._textbox  # the real text widget inside, used for keys and focus
            inner.bind("<Control-Return>", self.save_edit)
            hint = f"Editing {column}:   Ctrl+Enter saves   ·   Esc cancels"
        else:
            widget = ctk.CTkEntry(label.master, width=cell_width, height=28, **style)
            widget.insert(0, value)
            inner = widget._entry  # the real entry inside, used for keys and focus
            inner.bind("<Return>", self.save_edit)
            inner.bind("<Control-Return>", self.save_edit)
            hint = f"Editing {column}:   Enter saves   ·   Esc cancels"
        widget.grid(row=info["row"], column=info["column"], padx=3, pady=5)

        self.editing = {"index": index, "column": column, "label": label, "widget": widget, "multi": multi}
        self.hint_label.configure(text=hint)
        self.focus_force()
        inner.focus_set()

    def save_edit(self, e=None):
        if not self.editing:
            return "break"
        ed = self.editing
        widget = ed["widget"]
        new_value = (widget.get("1.0", "end-1c") if ed["multi"] else widget.get()).strip()
        index, column = ed["index"], ed["column"]
        if new_value == cell_text(self.records[index], column).strip():
            # nothing was changed, so do not save again (and do not show "Saved")
            self.cancel_edit()
            return "break"
        fields = {k: list(v) for k, v in fields_of(self.records[index]).items()}
        if new_value:
            fields[column] = [new_value]
        else:
            fields.pop(column, None)
        self.editing = None
        self.hint_label.configure(text="")
        self.update_record(index, fields)
        return "break"

    def cancel_edit(self, e=None):
        if not self.editing:
            return "break"
        ed = self.editing
        self.editing = None
        if alive(ed["widget"]):
            ed["widget"].destroy()
        if alive(ed["label"]):
            ed["label"].grid()  # show the old text again
        self.hint_label.configure(text="")
        return "break"

    # ----- other actions

    def open_editor(self, index):
        RecordEditor(self, self.records[index],
                     on_save=lambda fields, i=index: self.update_record(i, fields))

    def update_record(self, index, fields):
        records = load_records()
        if index >= len(records):
            return
        time_value = records[index].get("time", datetime.now().isoformat(timespec="seconds"))
        records[index] = {"time": time_value, "fields": fields}
        save_records(records)
        self.refresh()
        notice("Saved", "success", self)

    def delete_one(self, index):
        if not ask_delete(self):
            return
        records = load_records()
        if index < len(records):
            del records[index]
        save_records(records)
        self.refresh()

    def delete_checked(self):
        indices = [index for check, index in self.checks if check.get()]
        if not indices:
            notice("Select", "warning", self)
            return
        if not ask_delete(self, len(indices)):
            return
        records = load_records()
        for index in sorted(indices, reverse=True):
            if index < len(records):
                del records[index]
        save_records(records)
        self.refresh()
        notice("Deleted", "success", self)

    def on_escape(self, e=None):
        # Esc cancels the cell being edited. If no cell is being edited, Esc closes the window.
        if self.editing:
            self.cancel_edit()
            return "break"
        self.close()
        return "break"

    def close(self):
        self.unbind_all("<MouseWheel>")
        self.destroy()


def open_records():
    global records_window
    if alive(records_window):
        records_window.deiconify()
        records_window.lift()
        records_window.focus_force()
        return
    records_window = RecordsManager(root)


# ---------------------------------------------------------------- commands, hotkeys, tray

def poll():
    try:
        while True:
            command = commands.get_nowait()
            if command == "capture":
                start_capture()
            elif command == "records":
                open_records()
            elif command == "quit":
                quit_app()
                return
    except queue.Empty:
        pass
    root.after(150, poll)


def quit_app():
    if icon is not None:
        icon.stop()
    root.destroy()


def start_hotkeys():
    hotkeys = keyboard.GlobalHotKeys({
        CAPTURE_HOTKEY: lambda: commands.put("capture"),
        RECORDS_HOTKEY: lambda: commands.put("records"),
    })
    hotkeys.daemon = True
    hotkeys.start()


def make_tray_image():
    img = Image.new("RGB", (64, 64), BLUE)
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([14, 14, 50, 50], radius=8, outline="white", width=5)
    return img


def start_tray():
    global icon
    menu = pystray.Menu(
        pystray.MenuItem("Capture region", lambda i, item: commands.put("capture")),
        pystray.MenuItem("Manage records", lambda i, item: commands.put("records"), default=True),
        pystray.MenuItem("Quit", lambda i, item: commands.put("quit")),
    )
    icon = pystray.Icon("capture_app", make_tray_image(), "Capture (Ctrl+Alt+C) / Records (Ctrl+Alt+X)", menu)
    threading.Thread(target=icon.run, daemon=True).start()


if __name__ == "__main__":
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # keep screen coordinates exact on Windows
    except Exception:
        pass

    ctk.set_appearance_mode("light")
    ctk.set_default_color_theme("blue")

    reader = easyocr.Reader(["en"], gpu=False)
    root = ctk.CTk()
    root.withdraw()

    start_hotkeys()
    start_tray()
    poll()
    root.mainloop()