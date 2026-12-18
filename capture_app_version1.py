import json
import re
import queue
import threading
from datetime import datetime
from pathlib import Path
import tkinter as tk

import customtkinter as ctk
import numpy as np
import easyocr
import pystray
from PIL import Image, ImageDraw, ImageGrab, ImageTk
from pynput import keyboard

DATA_FILE = Path("captures.json")
CAPTURE_HOTKEY = "<ctrl>+<alt>+c"
RECORDS_HOTKEY = "<ctrl>+<alt>+x"
BG = "#f5f6f8"
LABELS = ["URL", "Name", "UserName", "Email", "Phone", "Status", "Gender", "Address", "Date", "Notes"]
COLUMNS = ["Time", "URL", "Name", "UserName", "Email", "Phone", "Status"]
COLUMN_WIDTHS = {"Time": 140, "URL": 150, "Name": 110, "UserName": 100,
                 "Email": 160, "Phone": 100, "Status": 80}

commands = queue.Queue()
reader = None
icon = None
root = None


# ---------- saving and reading the JSON file ----------

def load_records():
    if DATA_FILE.exists():
        return json.loads(DATA_FILE.read_text(encoding="utf-8"))
    return []


def save_records(records):
    DATA_FILE.write_text(json.dumps(records, indent=2, ensure_ascii=False), encoding="utf-8")

class Toast(ctk.CTkToplevel):
    """A small one-word notice at the top-right of a window. Click the word to confirm; Esc cancels."""

    STYLES = {"info": "#2563eb", "success": "#16a34a", "warning": "#d97706", "danger": "#dc2626"}

    def __init__(self, master, word, kind="info", anchor=None, confirm=False):
        super().__init__(master)
        self.result = False
        self.overrideredirect(True)  # no title bar
        self.attributes("-alpha", 0.0)  # start fully transparent
        self.attributes("-topmost", True)
        color = self.STYLES[kind]

        card = ctk.CTkFrame(self, fg_color=color, corner_radius=10)
        card.pack()
        label = ctk.CTkLabel(card, text=word, text_color="white", font=ctk.CTkFont(size=13, weight="bold"))
        label.pack(padx=18, pady=8)

        self.update_idletasks()
        width, height = self.winfo_reqwidth(), self.winfo_reqheight()
        if anchor is not None and anchor.winfo_viewable():
            x = anchor.winfo_rootx() + anchor.winfo_width() - width - 16
            y = anchor.winfo_rooty() + 16
        else:
            x = self.winfo_screenwidth() - width - 16
            y = 16
        self.geometry(f"+{x}+{y}")

        if confirm:
            for widget in (card, label):
                widget.bind("<Button-1>", lambda e: self.ok())
            self.bind_all("<Escape>", lambda e: self.cancel())
            self.after(50, self.focus_force)
        else:
            self.after(900, self.fade_out)
        self.after(10, self.fade_in)

    def ok(self):
        self.result = True
        self.unbind_all("<Escape>")
        self.destroy()

    def cancel(self):
        self.result = False
        self.unbind_all("<Escape>")
        self.destroy()
    
    def fade_out(self, alpha=1.0):
        """Makes the notice gradually transparent, then closes it."""
        if not self.winfo_exists():
            return
        if alpha <= 0.05:
            self.destroy()
            return
        self.attributes("-alpha", alpha)
        self.after(20, lambda: self.fade_out(alpha - 0.07))

    def fade_in(self, alpha=0.0):
        """Makes the notice gradually visible."""
        if not self.winfo_exists():
            return
        if alpha >= 1.0:
            self.attributes("-alpha", 1.0)
            return
        self.attributes("-alpha", alpha)
        self.after(20, lambda: self.fade_in(alpha + 0.08))


# Short word and colour for each notice title
WORDS = {
    "Copied": ("Copied", "success"),
    "Saved": ("Saved", "success"),
    "Nothing selected": ("Select", "warning"),
    "Nothing saved": ("Empty", "warning"),
    "Nothing to save": ("Empty", "warning"),
    "Nothing to copy": ("Empty", "warning"),
    "No text": ("Empty", "warning"),
}


class messagebox:
    """Replaces tkinter's message boxes with small one-word notices."""

    @staticmethod
    def showinfo(title, message, parent=None):
        word, kind = WORDS.get(title, (title.split()[0], "info"))
        Toast(root, word, kind, anchor=parent)

    @staticmethod
    def askyesno(title, message, parent=None):
        toast = Toast(root, "Delete?", "danger", anchor=parent, confirm=True)
        toast.wait_window()
        return toast.result

def fields_of(record):
    """Returns a record's fields. Older records saved as plain text are shown under 'Text'."""
    if "fields" in record:
        return {k: list(v) for k, v in record["fields"].items()}
    return {"Text": list(record.get("text", []))}


def cell_text(record, column):
    """Returns the text for one table column of a record."""
    if column == "Time":
        return record.get("time", "").split("T")[0]  # date only, e.g. 2026-11-20
    for key, values in fields_of(record).items():
        if key.lower() == column.lower():
            return ", ".join(values)
    return ""


# ---------- icons drawn with Pillow (no image files needed) ----------

def make_trash_icon(size=18, color="#b91c1c"):
    scale = 4
    s = size * scale
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rectangle([int(s * 0.20), int(s * 0.18), int(s * 0.80), int(s * 0.26)], fill=color)  # lid
    d.rectangle([int(s * 0.40), int(s * 0.07), int(s * 0.60), int(s * 0.18)], fill=color)  # handle
    d.rounded_rectangle([int(s * 0.27), int(s * 0.32), int(s * 0.73), int(s * 0.92)],
                        radius=int(s * 0.05), fill=color)  # body
    for x in (0.40, 0.50, 0.60):  # white slats
        d.line([int(s * x), int(s * 0.42), int(s * x), int(s * 0.82)],
               fill=(0, 0, 0, 0), width=max(1, int(s * 0.03)))
    return img.resize((size, size), Image.LANCZOS)


def make_plus_icon(size=16, color="white"):
    scale = 4
    s = size * scale
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    c = s // 2
    half = int(s * 0.07)
    span = int(s * 0.36)
    d.rectangle([c - half, c - span, c + half, c + span], fill=color)
    d.rectangle([c - span, c - half, c + span, c + half], fill=color)
    return img.resize((size, size), Image.LANCZOS)


def make_pencil_icon(size=16, color="#2563eb"):
    scale = 4
    s = size * scale
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.line([(s * 0.25, s * 0.75), (s * 0.80, s * 0.20)], fill=color, width=int(s * 0.18))
    d.polygon([(s * 0.10, s * 0.90), (s * 0.18, s * 0.62), (s * 0.38, s * 0.82)], fill=color)
    return img.resize((size, size), Image.LANCZOS)


# ---------- region selection on screen ----------

class RegionSelector(tk.Toplevel):
    """Shows a frozen screenshot; drag to select a region. Esc cancels."""

    def __init__(self, master, shot, on_done):
        super().__init__(master)
        self.shot = shot
        self.on_done = on_done
        self.done = False
        w, h = master.winfo_screenwidth(), master.winfo_screenheight()
        self.scale = shot.width / w
        self.overrideredirect(True)
        self.geometry(f"{w}x{h}+0+0")
        self.attributes("-topmost", True)

        self.canvas = tk.Canvas(self, width=w, height=h, highlightthickness=0, cursor="cross")
        self.canvas.pack()
        self.photo = ImageTk.PhotoImage(shot.resize((w, h)))
        self.canvas.create_image(0, 0, anchor="nw", image=self.photo)

        self.start = None
        self.rect = None
        self.canvas.bind("<ButtonPress-1>", self.on_press)
        self.canvas.bind("<B1-Motion>", self.on_drag)
        self.canvas.bind("<ButtonRelease-1>", self.on_release)

        self.bind_all("<Escape>", lambda e: self.finish(None))
        self.after(50, self.take_focus)

    def take_focus(self):
        if self.winfo_exists():
            self.lift()
            self.focus_force()
            self.canvas.focus_set()

    def on_press(self, e):
        self.start = (e.x, e.y)
        self.rect = self.canvas.create_rectangle(e.x, e.y, e.x, e.y, outline="red", width=2)

    def on_drag(self, e):
        if self.rect:
            self.canvas.coords(self.rect, self.start[0], self.start[1], e.x, e.y)

    def on_release(self, e):
        if not self.start:
            return self.finish(None)
        x0, y0 = self.start
        left, right = sorted((x0, e.x))
        top, bottom = sorted((y0, e.y))
        if right - left < 5 or bottom - top < 5:
            return self.finish(None)
        s = self.scale
        crop = self.shot.crop((int(left * s), int(top * s), int(right * s), int(bottom * s)))
        self.finish(crop)

    def finish(self, crop):
        if self.done:
            return
        self.done = True
        self.unbind_all("<Escape>")
        self.destroy()
        self.on_done(crop)


# ---------- review the text found in a capture ----------

class ReviewWindow(ctk.CTkToplevel):
    """Each OCR line has a checkbox, a label box, a trash button, and a text box."""

    def __init__(self, master, lines):
        super().__init__(master)
        self.title("Review captured text")
        self.geometry("760x620")
        self.minsize(640, 480)
        self.configure(fg_color=BG)
        self.protocol("WM_DELETE_WINDOW", self.close)

        self.trash_icon = ctk.CTkImage(light_image=make_trash_icon(), dark_image=make_trash_icon(), size=(18, 18))
        self.white_trash = ctk.CTkImage(light_image=make_trash_icon(size=16, color="white"),
                                        dark_image=make_trash_icon(size=16, color="white"), size=(16, 16))
        self.plus_icon = ctk.CTkImage(light_image=make_plus_icon(), dark_image=make_plus_icon(), size=(16, 16))

        ctk.CTkLabel(self, text="Review captured text",
                     font=ctk.CTkFont(size=18, weight="bold")).pack(anchor="w", padx=20, pady=(16, 2))
        ctk.CTkLabel(self, text="Choose or type a label for each line. Blank labels are skipped.").pack(
            anchor="w", padx=20, pady=(0, 10))

        top_bar = ctk.CTkFrame(self, fg_color="transparent")
        top_bar.pack(fill="x", padx=20, pady=(0, 6))
        self.select_all = ctk.CTkCheckBox(top_bar, text="All", width=24, command=self.toggle_all)
        self.select_all.pack(side="left", padx=(0, 8))
        ctk.CTkButton(top_bar, text="Delete", image=self.white_trash, compound="left", width=110,
                      fg_color="#7e22ce", hover_color="#6b21a8",
                      command=self.delete_selected).pack(side="right")
        ctk.CTkButton(top_bar, text="Add", image=self.plus_icon, compound="left", width=110,
                      fg_color="#16a34a", hover_color="#15803d",
                      command=lambda: self.add_row("")).pack(side="right", padx=(0, 8))

        self.list_frame = ctk.CTkScrollableFrame(self, height=400)
        self.list_frame.pack(fill="both", expand=True, padx=20)

        self.rows = []  # each item: (row frame, checkbox, label combo, text entry)
        for line in lines:
            self.add_row(line)

        buttons = ctk.CTkFrame(self, fg_color="transparent")
        buttons.pack(pady=16)
        ctk.CTkButton(buttons, text="Save", width=120, fg_color="#2563eb", hover_color="#1d4ed8",
                      command=self.save).pack(side="left", padx=8)
        ctk.CTkButton(buttons, text="Discard", width=120, fg_color="gray40", hover_color="gray30",
                      command=self.close).pack(side="left", padx=8)

        self.bind_all("<Escape>", lambda e: self.close())
        self.after(100, self.focus_force)

    def add_row(self, line=""):
        row = ctk.CTkFrame(self.list_frame, fg_color="transparent")
        row.pack(fill="x", pady=4)

        check = ctk.CTkCheckBox(row, text="", width=24, command=self.sync_select_all)
        check.pack(side="left", padx=(0, 8))

        label = ctk.CTkComboBox(row, values=LABELS, width=130)
        label.set("")
        label.pack(side="left", padx=(0, 10))

        ctk.CTkButton(row, text="", image=self.trash_icon, width=36, height=30,
                      fg_color="transparent", hover_color="#fde2e2",
                      command=lambda: self.delete_row(row)).pack(side="right", padx=(8, 0))

        text = ctk.CTkEntry(row)
        text.insert(0, line)
        text.pack(side="left", fill="x", expand=True)

        self.rows.append((row, check, label, text))
        self.sync_select_all()

    def toggle_all(self):
        """Checks or unchecks every row, depending on the top checkbox."""
        for _, check, _, _ in self.rows:
            if self.select_all.get() == 1:
                check.select()
            else:
                check.deselect()

    def sync_select_all(self):
        """Keeps the top checkbox checked only when every row is checked."""
        if self.rows and all(check.get() == 1 for _, check, _, _ in self.rows):
            self.select_all.select()
        else:
            self.select_all.deselect()

    def delete_row(self, row):
        self.rows = [item for item in self.rows if item[0] is not row]
        row.destroy()
        self.sync_select_all()
        self.reset_scroll()

    def delete_selected(self):
        kept = []
        deleted = 0
        for item in self.rows:
            row, check = item[0], item[1]
            if check.get() == 1:
                row.destroy()
                deleted += 1
            else:
                kept.append(item)
        if deleted == 0:
            messagebox.showinfo("Nothing selected", "Check the rows you want to delete first.", parent=self)
        self.rows = kept
        self.sync_select_all()
        self.reset_scroll()

    def reset_scroll(self):
        self.after(50, lambda: self.list_frame._parent_canvas.yview_moveto(0.0))

    def close(self):
        self.unbind_all("<Escape>")
        self.destroy()

    def save(self):
        fields = {}
        for _, _, label, text in self.rows:
            key = label.get().strip()
            value = text.get().strip()
            if key and value:
                fields.setdefault(key, []).append(value)
        if not fields:
            messagebox.showinfo("Nothing saved", "No lines had a label.", parent=self)
            return
        count = sum(len(v) for v in fields.values())
        if not ask_yes_no(self, f"Save {count} line(s) to your records?"):
            return
        records = load_records()
        records.append({"time": datetime.now().isoformat(timespec="seconds"), "fields": fields})
        save_records(records)
        messagebox.showinfo("Saved", f"Saved {count} line(s) to {DATA_FILE}", parent=self)
        self.close()


# ---------- edit one saved record ----------

def is_notes_label(text):
    return text.strip().lower() in ("notes", "note")


def read_box(box):
    if isinstance(box, ctk.CTkTextbox):
        return box.get("1.0", "end").strip()
    return box.get().strip()


class RecordEditor(ctk.CTkToplevel):
    def __init__(self, master, record, on_save):
        super().__init__(master)
        self.title("Edit record")
        self.geometry("660x520")
        self.minsize(560, 400)
        self.configure(fg_color=BG)
        self.on_save = on_save
        self.rows = []  # each item is a dict describing one field row

        self.trash = ctk.CTkImage(light_image=make_trash_icon(), dark_image=make_trash_icon(), size=(18, 18))
        self.plus = ctk.CTkImage(light_image=make_plus_icon(), dark_image=make_plus_icon(), size=(16, 16))

        ctk.CTkLabel(self, text=f"Record from {record.get('time', 'unknown time')}",
                     font=ctk.CTkFont(size=16, weight="bold")).pack(anchor="w", padx=20, pady=(16, 8))

        top_bar = ctk.CTkFrame(self, fg_color="transparent")
        top_bar.pack(fill="x", padx=20, pady=(0, 6))
        ctk.CTkButton(top_bar, text="Add field", image=self.plus, compound="left", width=120,
                      fg_color="#16a34a", hover_color="#15803d",
                      command=lambda: self.add_row("", "")).pack(side="right")

        self.list_frame = ctk.CTkScrollableFrame(self, height=340)
        self.list_frame.pack(fill="both", expand=True, padx=20)
        for label, values in fields_of(record).items():
            for value in values:
                self.add_row(label, value)

        buttons = ctk.CTkFrame(self, fg_color="transparent")
        buttons.pack(pady=16)
        ctk.CTkButton(buttons, text="Save", width=120, fg_color="#2563eb", hover_color="#1d4ed8",
                      command=self.save).pack(side="left", padx=8)
        ctk.CTkButton(buttons, text="Cancel", width=120, fg_color="gray40", hover_color="gray30",
                      command=self.close).pack(side="left", padx=8)

        self.bind("<Escape>", lambda e: self.close())
        self.after(100, self.focus_force)

    def add_row(self, label_text, value):
        row = ctk.CTkFrame(self.list_frame, fg_color="transparent")
        row.pack(fill="x", pady=4)

        var = ctk.StringVar(value=label_text)
        label = ctk.CTkComboBox(row, values=LABELS, width=130, variable=var)
        label.pack(side="left", padx=(0, 10))

        ctk.CTkButton(row, text="", image=self.trash, width=36, height=30,
                      fg_color="transparent", hover_color="#fde2e2",
                      command=lambda: self.delete_row(row)).pack(side="right", padx=(8, 0))

        holder = ctk.CTkFrame(row, fg_color="transparent")
        holder.pack(side="left", fill="both", expand=True)

        item = {"row": row, "var": var, "holder": holder, "box": None, "is_notes": None}
        self.make_box(item, value)
        var.trace_add("write", lambda *args, it=item: self.on_label_change(it))
        self.rows.append(item)

    def make_box(self, item, value):
        """Creates the value box: a tall text box for Notes, a single-line box for other labels."""
        for widget in item["holder"].winfo_children():
            widget.destroy()
        notes = is_notes_label(item["var"].get())
        if notes:
            box = ctk.CTkTextbox(item["holder"], height=110)
            box.insert("1.0", value)
        else:
            box = ctk.CTkEntry(item["holder"])
            box.insert(0, value)
        box.pack(fill="both", expand=True)
        item["box"] = box
        item["is_notes"] = notes

    def on_label_change(self, item):
        """Swaps the value box when the label changes to or from Notes, keeping the typed text."""
        if is_notes_label(item["var"].get()) == item["is_notes"]:
            return
        current = read_box(item["box"])
        self.make_box(item, current)

    def delete_row(self, row):
        self.rows = [item for item in self.rows if item["row"] is not row]
        row.destroy()

    def save(self):
        fields = {}
        for item in self.rows:
            key = item["var"].get().strip()
            value = read_box(item["box"])
            if key and value:
                fields.setdefault(key, []).append(value)
        if not fields:
            messagebox.showinfo("Nothing to save", "Add at least one labeled value, or press Cancel.", parent=self)
            return
        if not ask_yes_no(self, "Save changes to this record?"):
            return
        self.on_save(fields)
        self.close()

    def close(self):
        self.destroy()

# ----------- alert dialog with Yes and No buttons ----------

class AlertDialog(ctk.CTkToplevel):
    """A small question box with Yes and No buttons. No title bar."""

    def __init__(self, master, message, anchor=None):
        super().__init__(master)
        self.result = False
        self.overrideredirect(True)  # no title bar
        self.attributes("-topmost", True)
        self.configure(fg_color="white")

        card = ctk.CTkFrame(self, fg_color="white", corner_radius=14, border_width=1, border_color="#d1d5db")
        card.pack(padx=2, pady=2)
        ctk.CTkLabel(card, text=message, font=ctk.CTkFont(size=14),
                     text_color="#111827").pack(padx=28, pady=(22, 16))

        buttons = ctk.CTkFrame(card, fg_color="white")
        buttons.pack(pady=(0, 18))
        ctk.CTkButton(buttons, text="Yes", width=96, height=34, corner_radius=8,
                      fg_color="#2563eb", hover_color="#1d4ed8", text_color="white",
                      command=self.yes).pack(side="left", padx=8)
        ctk.CTkButton(buttons, text="No", width=96, height=34, corner_radius=8,
                      fg_color="white", hover_color="#f3f4f6", text_color="#111827",
                      command=self.no).pack(side="left", padx=8)

        self.update_idletasks()
        width, height = self.winfo_reqwidth(), self.winfo_reqheight()
        if anchor is not None and anchor.winfo_viewable():
            x = anchor.winfo_rootx() + (anchor.winfo_width() - width) // 2
            y = anchor.winfo_rooty() + (anchor.winfo_height() - height) // 2
        else:
            x = (self.winfo_screenwidth() - width) // 2
            y = (self.winfo_screenheight() - height) // 2
        self.geometry(f"+{x}+{y}")

        self.bind_all("<Return>", lambda e: self.yes())
        self.bind_all("<Escape>", lambda e: self.no())
        self.after(50, self.focus_force)

    def yes(self):
        self.result = True
        self._finish()

    def no(self):
        self.result = False
        self._finish()

    def _finish(self):
        self.unbind_all("<Return>")
        self.unbind_all("<Escape>")
        self.destroy()


def ask_yes_no(parent, message):
    dialog = AlertDialog(root, message, anchor=parent)
    dialog.wait_window()
    return dialog.result


# ---------- table of saved records ----------

def setup_columns(frame):
    """Time column has a fixed width. The other field columns share the rest of the width."""
    frame.grid_columnconfigure(0, minsize=40, weight=0)     # checkbox
    frame.grid_columnconfigure(1, minsize=110, weight=0)    # Time: always the same width
    for c in range(2, len(COLUMNS) + 1):
        frame.grid_columnconfigure(c, weight=1, uniform="fields", minsize=80)
    for c in (len(COLUMNS) + 1, len(COLUMNS) + 2):          # edit and delete icons
        frame.grid_columnconfigure(c, minsize=44, weight=0)

def soft_break(text):
    """Adds invisible break points after / @ . - so long values can wrap."""
    return re.sub(r"([/@.\-_])", "\\1\u200b", text)

class RecordsManager(ctk.CTkToplevel):
    """Table of saved records. Sort or search by column, edit or delete each row."""

    def __init__(self, master):
        super().__init__(master)
        self.title("Manage saved records")
        self.geometry("1120x600")
        self.minsize(900, 420)
        self.configure(fg_color=BG)
        self.protocol("WM_DELETE_WINDOW", self.close)

        self.records = load_records()
        self.checks = []         # (checkbox, record index) for each shown row
        self.sort_column = None
        self.sort_desc = False
        self.search = {}         # column name -> search box
        self.sort_labels = {}    # column name -> sort arrow label
        self.wrap_labels = []    # text labels that need their wrap width updated
        self._wrap_pending = False

        self.edit_icon = ctk.CTkImage(light_image=make_pencil_icon(), dark_image=make_pencil_icon(), size=(16, 16))
        self.trash_icon = ctk.CTkImage(light_image=make_trash_icon(size=16), dark_image=make_trash_icon(size=16),
                                       size=(16, 16))
        self.white_trash = ctk.CTkImage(light_image=make_trash_icon(size=16, color="white"),
                                        dark_image=make_trash_icon(size=16, color="white"), size=(16, 16))

        ctk.CTkLabel(self, text="Saved records",
                     font=ctk.CTkFont(size=18, weight="bold")).pack(anchor="w", padx=20, pady=(16, 2))
        ctk.CTkLabel(self, text="Click a column name or arrow to sort. Type in the box under a column to search it.").pack(
            anchor="w", padx=20, pady=(0, 8))

        header = ctk.CTkFrame(self, fg_color="#e5e7eb", corner_radius=6)
        header.pack(fill="x", padx=(20, 36))
        setup_columns(header)
        ctk.CTkLabel(header, text="", width=30).grid(row=0, column=0, rowspan=2, sticky="ew")
        for c, col in enumerate(COLUMNS, start=1):
            cell = ctk.CTkFrame(header, fg_color="transparent")
            cell.grid(row=0, column=c, padx=4, pady=(6, 2), sticky="ew")
            name = ctk.CTkLabel(cell, text=col, width=30, anchor="w", font=ctk.CTkFont(weight="bold"))
            name.pack(side="left", fill="x", expand=True, padx=(8, 0))
            arrow = ctk.CTkLabel(cell, text="↕", width=20, text_color="#111111")
            arrow.pack(side="right", padx=(0, 4))
            for widget in (name, arrow):
                widget.bind("<Button-1>", lambda e, k=col: self.toggle_sort(k))
            self.sort_labels[col] = arrow

            var = ctk.StringVar()
            box = ctk.CTkEntry(header, width=30, height=26, placeholder_text="Search", textvariable=var)
            box.grid(row=1, column=c, padx=4, pady=(0, 6), sticky="ew")
            var.trace_add("write", lambda *args: self.refresh())
            self.search[col] = box
        last = len(COLUMNS) + 1
        ctk.CTkLabel(header, text="", width=30).grid(row=0, column=last, rowspan=2, sticky="ew")
        ctk.CTkLabel(header, text="", width=30).grid(row=0, column=last + 1, rowspan=2, sticky="ew")

        self.body = ctk.CTkScrollableFrame(self)
        self.body.pack(fill="both", expand=True, padx=20, pady=(4, 0))

        bottom = ctk.CTkFrame(self, fg_color="transparent")
        bottom.pack(pady=14)
        ctk.CTkButton(bottom, text="Delete", image=self.white_trash, compound="left", width=120,
                      fg_color="#7e22ce", hover_color="#6b21a8",
                      command=self.delete_checked).pack(side="left", padx=8)
        ctk.CTkButton(bottom, text="Close", width=120, fg_color="gray40", hover_color="gray30",
                      command=self.close).pack(side="left", padx=8)

        self.refresh()
        self.bind("<Configure>", lambda e: self.schedule_wraps() if e.widget is self else None)
        self.bind("<Escape>", lambda e: self.close())
        self.after(100, self.focus_force)

    def schedule_wraps(self):
        """Updates text wrapping once, after the window has finished drawing."""
        if not self._wrap_pending:
            self._wrap_pending = True
            self.after_idle(self.update_wraps)

    def update_wraps(self):
        self._wrap_pending = False
        for label in self.wrap_labels:
            if label.winfo_exists():
                label.configure(wraplength=max(40, label.winfo_width() - 8))

    def visible_rows(self):
        rows = list(range(len(self.records)))
        for col, box in self.search.items():
            query = box.get().strip().lower()
            if query:
                rows = [i for i in rows if query in cell_text(self.records[i], col).lower()]
        if self.sort_column:
            rows.sort(key=lambda i: cell_text(self.records[i], self.sort_column).lower(),
                      reverse=self.sort_desc)
        return rows

    def toggle_sort(self, column):
        """First click sorts A to Z, second click Z to A, third click turns sorting off."""
        if self.sort_column != column:
            self.sort_column, self.sort_desc = column, False
        elif not self.sort_desc:
            self.sort_desc = True
        else:
            self.sort_column, self.sort_desc = None, False
        for col, label in self.sort_labels.items():
            if col != self.sort_column:
                label.configure(text="↕")
            else:
                label.configure(text="▼" if self.sort_desc else "▲")
        self.refresh()

    def refresh(self):
        for widget in self.body.winfo_children():
            widget.destroy()
        self.checks = []
        self.wrap_labels = []
        shown = self.visible_rows()
        if not shown:
            ctk.CTkLabel(self.body, text="No records match.").pack(pady=20)
            return
        edit_col = len(COLUMNS) + 1
        for idx in shown:
            record = self.records[idx]
            row = ctk.CTkFrame(self.body, fg_color="transparent")
            row.pack(fill="x", pady=2)
            setup_columns(row)

            check = ctk.CTkCheckBox(row, text="", width=24)
            check.grid(row=0, column=0, padx=8, sticky="nw", pady=6)
            for c, col in enumerate(COLUMNS, start=1):
                value = cell_text(record, col)
                label = ctk.CTkLabel(row, text=soft_break(value), width=30,
                                     anchor="w", justify="left")
                label.grid(row=0, column=c, padx=4, pady=6, sticky="ew")
                label.bind("<Button-1>", lambda e, t=value: self.copy_cell(t))
                self.wrap_labels.append(label)
            ctk.CTkButton(row, text="", image=self.edit_icon, width=36, height=28,
                          fg_color="transparent", hover_color="#dbeafe",
                          command=lambda i=idx: self.open_editor(i)).grid(
                row=0, column=edit_col, padx=4, pady=6, sticky="nw")
            ctk.CTkButton(row, text="", image=self.trash_icon, width=36, height=28,
                          fg_color="transparent", hover_color="#fde2e2",
                          command=lambda i=idx: self.delete_one(i)).grid(
                row=0, column=edit_col + 1, padx=4, pady=6, sticky="nw")
            self.checks.append((check, idx))
        self.after(80, self.schedule_wraps)

    def open_editor(self, index):
        RecordEditor(self, self.records[index], on_save=lambda fields, i=index: self.update_record(i, fields))
    
    def copy_cell(self, text):
        if not text:
            messagebox.showinfo("Nothing to copy", "This cell is empty.", parent=self)
            return
        self.clipboard_clear()
        self.clipboard_append(text)
        messagebox.showinfo("Copied", f"Copied to clipboard:\n\n{text}", parent=self)

    def update_record(self, index, fields):
        record = self.records[index]
        record["fields"] = fields
        record.pop("text", None)
        save_records(self.records)
        self.refresh()

    def delete_one(self, index):
        if not messagebox.askyesno("Delete record", "Delete this record? This cannot be undone.", parent=self):
            return
        del self.records[index]
        save_records(self.records)
        self.refresh()

    def delete_checked(self):
        selected = {index for check, index in self.checks if check.get() == 1}
        if not selected:
            messagebox.showinfo("Nothing selected", "Check the records you want to delete first.", parent=self)
            return
        if not messagebox.askyesno("Delete records", f"Delete {len(selected)} record(s)? This cannot be undone.",
                                   parent=self):
            return
        self.records = [r for i, r in enumerate(self.records) if i not in selected]
        save_records(self.records)
        self.refresh()

    def close(self):
        self.destroy()


# ---------- capture flow ----------

def start_capture():
    shot = ImageGrab.grab().convert("RGB")  # only captured after you asked for it
    RegionSelector(root, shot, on_done=handle_crop)


def handle_crop(crop):
    if crop is None:
        return
    results = reader.readtext(np.array(crop))
    lines = [text for _, text, conf in results if conf >= 0.3]
    if not lines:
        messagebox.showinfo("No text", "No readable text was found in that region.", parent=root)
        return
    ReviewWindow(root, lines)


def open_records():
    RecordsManager(root)


# ---------- background pieces: shortcuts, tray icon, command loop ----------

def poll():
    try:
        while True:
            cmd = commands.get_nowait()
            if cmd == "capture":
                start_capture()
            elif cmd == "records":
                open_records()
            elif cmd == "quit":
                icon.stop()
                root.destroy()
                return
    except queue.Empty:
        pass
    root.after(150, poll)


def start_hotkeys():
    listener = keyboard.GlobalHotKeys({
        CAPTURE_HOTKEY: lambda: commands.put("capture"),
        RECORDS_HOTKEY: lambda: commands.put("records"),
    })
    listener.start()


def start_tray():
    global icon
    image = Image.new("RGB", (64, 64), "dodgerblue")  # replace with your own icon later
    menu = pystray.Menu(
        pystray.MenuItem("Capture region", lambda: commands.put("capture")),
        pystray.MenuItem("Manage records", lambda: commands.put("records"), default=True),
        pystray.MenuItem("Quit", lambda: commands.put("quit")),
    )
    icon = pystray.Icon("capture_app", image, "Capture app (Ctrl+Alt+C / Ctrl+Alt+X)", menu)
    threading.Thread(target=icon.run, daemon=True).start()


if __name__ == "__main__":
    ctk.set_appearance_mode("light")
    ctk.set_default_color_theme("blue")
    reader = easyocr.Reader(["en"], gpu=False)  # loads OCR models once
    root = ctk.CTk()
    root.withdraw()  # no main window; the app lives in the tray
    start_hotkeys()
    start_tray()
    poll()
    root.mainloop()