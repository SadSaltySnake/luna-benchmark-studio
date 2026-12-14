"""Benchmark Studio desktop application."""
import csv
import importlib.util
import json
import math
import os
import queue
import re
import runpy
import subprocess
import sys
import threading
import time
import tkinter as tk
import webbrowser
import zipfile
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import NamedTuple

import bench_core as core
from bench_art import AssetSheet

BG, SIDE, PANEL, LINE = "#101820", "#141e28", "#1a2632", "#334455"
TEXT, MUTED, BLUE = "#edf3f8", "#acbed0", "#83d6f4"
FIELD, ALT, SELECT = "#111c26", "#192733", "#244153"
BUTTON, DANGER = "#263847", "#ffc2b9"
COLORS = (BLUE, "#a9a0ff", "#6fdfb3", "#ffc585", "#fd8fb2")
MAX_QUEUE_BATCH = 64


def blend_color(start, end, amount):
    values = (round(int(start[index:index + 2], 16) * (1 - amount)
                    + int(end[index:index + 2], 16) * amount) for index in (1, 3, 5))
    return "#" + "".join(f"{value:02x}" for value in values)


def slide_meter(canvas, elapsed):
    width = canvas.winfo_width()
    if width < 2:
        return
    length = max(20, width * .24)
    left = (elapsed % 1.15) / 1.15 * (width + length) - length
    canvas.coords("track", 0, 0, width, canvas.winfo_height())
    canvas.coords("segment", left, 0, left + length, canvas.winfo_height())


class BuildFailure(NamedTuple):
    summary: str
    log: Path


def log_stamp(path):
    try:
        info = path.stat()
    except OSError:
        return None
    return info.st_mtime_ns, info.st_size


def build_diagnostic(error, job_log, candidates):
    # Prefer the real compiler or Git diagnostic over the kit's cleanup messages.
    diagnostic = re.compile(r"\b(?:(?:fatal\s+)?error\s+(?:C|D|LNK)\d+:|error\[E\d+\]:|fatal:)\s*.+", re.I)
    fallback = job_log
    for path, before in candidates:
        current = log_stamp(path)
        if current is None or current == before or not current[1]:
            continue
        try:
            with path.open(encoding="utf-8-sig", errors="replace") as log:
                match = next((found for line in log if (found := diagnostic.search(line))), None)
        except OSError:
            continue
        if match:
            return BuildFailure(match.group().strip()[:480], path)
        if fallback == job_log:
            fallback = path
    return BuildFailure(str(error)[:480], fallback)


class Studio(tk.Tk):
    def __init__(self):
        super().__init__()
        self.withdraw()
        self.title(f"LUNA Benchmark Studio {core.APP_VERSION}")
        self.configure(bg=BG)
        self.geometry("1210x790")
        self.minsize(980, 720)
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure(".", font=("Segoe UI", 10), background=PANEL, foreground=TEXT, fieldbackground=FIELD,
                        bordercolor=LINE, lightcolor=LINE, darkcolor=LINE, selectbackground=SELECT,
                        selectforeground=TEXT)
        style.configure("TEntry", padding=5, insertcolor=TEXT)
        style.configure("TCombobox", padding=6, arrowsize=13, arrowcolor=BLUE)
        style.map("TCombobox", fieldbackground=[("readonly", FIELD)], background=[("readonly", PANEL)],
                  foreground=[("readonly", TEXT), ("disabled", MUTED)])
        style.configure("Treeview", rowheight=33, background=FIELD, fieldbackground=FIELD, foreground=TEXT)
        style.map("Treeview", background=[("selected", SELECT)], foreground=[("selected", TEXT)])
        style.configure("Treeview.Heading", font=("Segoe UI", 10, "bold"), padding=(10, 8),
                        background=PANEL, foreground=TEXT)
        style.map("Treeview.Heading", background=[("active", SELECT)])
        style.configure("Vertical.TScrollbar", background=SELECT, troughcolor=FIELD, arrowcolor=MUTED)
        self.option_add("*TCombobox*Listbox.background", FIELD)
        self.option_add("*TCombobox*Listbox.foreground", TEXT)
        self.option_add("*TCombobox*Listbox.selectBackground", SELECT)
        self.option_add("*TCombobox*Listbox.selectForeground", TEXT)
        self.art = AssetSheet(core.APP / "assets" / "luna-asset-sheet.png")
        self.window_icon = self.art.photo("desktop", (64, 64))
        self.iconphoto(True, self.window_icon)
        self.state = self.load_library()
        self.job = None
        self.activity_zip_project = None
        self.messages = queue.Queue()
        self.update_messages = queue.Queue()
        self.update_cache = {}
        self.visibility_cache = {}
        self.visibility_pending = set()
        self.visibility_messages = queue.Queue()
        self.update_scan = None
        self.auto_update = bool(self.state.get("auto_update", True))
        self.update_channel = "prerelease" if str(self.state.get("update_channel", "stable")).strip().lower() in ("prerelease", "pre-release", "beta", "preview", "all") else "stable"
        self.app_update_queue = queue.Queue()
        self.app_update_info = None
        self.app_update_file = None
        self.app_update_checking = False
        self.app_update_downloading = False
        self.app_update_progress = ""
        self.app_update_dismissed = False
        self.app_update_prompted_key = ""
        self.app_update_timer = None
        self.build_log = None
        self.last_failed_build_log = None
        self.build_job = ""
        self.find_build = ""
        self.batch_cancel = None
        self.gpu_choice = "All GPUs"
        self.gpu_filter = None
        self.queue_visible_btn = None
        self.fields = {}
        self.field_values = {}
        self.page = ""
        self.hardware = None
        self.nav_art = {}
        self.hero = None
        self.nav_started = None
        self.motion_timer = None
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.sidebar = tk.Frame(self, bg=SIDE, width=194, padx=15, pady=20,
                                highlightbackground=LINE, highlightthickness=1)
        self.sidebar.pack(side="left", fill="y")
        self.sidebar.pack_propagate(False)
        self.logo_image = self.logo()
        tk.Label(self.sidebar, image=self.logo_image, bg=SIDE, bd=0).pack(pady=(1, 14))
        self.separator(self.sidebar).pack(fill="x", pady=(0, 15))
        self.nav = {}
        for name, caption, glyph in (("Workspace", "Home", "home"), ("Builds", "Builds", "builds"),
                                     ("Results", "Results", "results_icon"), ("Settings", "Settings", "settings")):
            row = tk.Frame(self.sidebar, bg=SIDE)
            row.pack(fill="x", pady=2)
            indicator = tk.Frame(row, width=3, bg=SIDE)
            indicator.pack(side="left", fill="y")
            button = self.button(row, f"  {caption}", lambda name=name: self.show(name))
            self.nav_art[name] = self.art.photo(glyph, (17, 17), tint=BLUE)
            button.configure(anchor="w", image=self.nav_art[name], compound="left")
            button.pack(side="left", fill="x", expand=True)
            self.nav[name] = (button, indicator)
        self.separator(self.sidebar).pack(fill="x", pady=(18, 12))
        self.label(self.sidebar, "Bench kit", 10, MUTED, True).pack(anchor="w", pady=(0, 7))
        self.project_picker = ttk.Combobox(self.sidebar, state="readonly", width=15)
        self.project_picker.pack(fill="x")
        self.project_picker.bind("<<ComboboxSelected>>", self.switch_project)
        self.button(self.sidebar, "+ Add bench kit", self.choose_kit).pack(fill="x", pady=(8, 0))
        self.status = tk.StringVar(value="Ready")
        tk.Label(self.sidebar, textvariable=self.status, bg=SIDE, fg=MUTED, wraplength=165,
                 justify="left", anchor="sw").pack(side="bottom", fill="x")
        self.job_meter = self.make_meter(self.sidebar)
        self.right = tk.Frame(self, bg=BG)
        self.right.pack(side="left", fill="both", expand=True)
        self.update_banner = tk.Frame(self.right, bg=BG)
        self.main = tk.Frame(self.right, bg=BG, padx=25, pady=20)
        self.main.pack(side="top", fill="both", expand=True)
        self.update_projects()
        self.show("Workspace")
        self.bind("<MouseWheel>", self.scroll_builds, add="+")
        self.bind("<Map>", self.window_visibility, add="+")
        self.bind("<Unmap>", self.window_visibility, add="+")
        self.poll_timer = self.after(250, self.poll)
        self.hardware_queue = queue.Queue()
        threading.Thread(target=self.read_hardware, args=(self.hardware_queue,), daemon=True).start()
        self.hardware_timer = self.after(200, self.poll_hardware)
        self.app_update_timer = self.after(1500, self.maybe_check_app_update)
        self.deiconify()

    def load_library(self):
        saved = core.read_json(core.DATA / "projects.json")
        self.animate_launcher = bool((saved or {}).get("animate_launcher", True))
        if saved is not None and not self.animate_launcher:
            return saved
        splash = tk.Toplevel(self, bg=PANEL, highlightbackground=LINE, highlightthickness=1)
        splash.title("LUNA Benchmark Studio Startup")
        splash.overrideredirect(True)
        splash.attributes("-topmost", True)
        picture = self.art.photo("splash", (407, 210))
        splash_width = picture.width()
        x = (self.winfo_screenwidth() - splash_width) // 2
        y = (self.winfo_screenheight() - picture.height()) // 2
        splash.geometry(f"+{x}+{y}")
        tk.Label(splash, image=picture, bg=PANEL, bd=0).pack(fill="x")
        self.label(splash, "Loading bench kits…", 11, TEXT).pack(anchor="w", padx=14, pady=9)
        meter = self.make_meter(splash)
        meter.pack(fill="x", padx=14, pady=(0, 13))
        answers = queue.Queue()
        complete = tk.BooleanVar(self, value=False)
        answer = None

        def load():
            try:
                answers.put((core.initial_state(), None))
            except Exception as error:
                answers.put((None, error))

        if saved is None:
            threading.Thread(target=load, daemon=True).start()
        else:
            answers.put((saved, None))
        started = time.monotonic()

        def tick():
            nonlocal answer
            if answer is None:
                try:
                    answer = answers.get_nowait()
                except queue.Empty:
                    pass
            elapsed = time.monotonic() - started
            if answer is not None and elapsed >= .48:
                complete.set(True)
                return
            splash.attributes("-alpha", min(1, .28 + elapsed / .21))
            slide_meter(meter, elapsed + .14)
            splash.after(24, tick)

        try:
            tick()
            self.wait_variable(complete)
            state, error = answer
            if error:
                raise error
            return state
        finally:
            splash.destroy()

    @staticmethod
    def make_meter(parent):
        canvas = tk.Canvas(parent, height=3, bg=parent.cget("bg"), highlightthickness=0, takefocus=False)
        canvas.create_rectangle(0, 0, 0, 0, fill=LINE, outline="", tags="track")
        canvas.create_rectangle(0, 0, 0, 0, fill=BLUE, outline="", tags="segment")
        return canvas

    def moving_allowed(self):
        return (self.animate_launcher and self.wm_state() == "normal" and self.winfo_viewable()
                and not (self.job and self.job[1] in {"Benchmark", "Custom benchmark"}))

    def window_visibility(self, event):
        if event.widget == self:
            self.sync_motion()

    def sync_motion(self):
        allowed = self.moving_allowed()
        busy = allowed and bool(self.job or self.update_scan)
        if busy and not self.job_meter.winfo_manager():
            self.job_meter.pack(side="bottom", fill="x", pady=(0, 7))
        elif not busy and self.job_meter.winfo_manager():
            self.job_meter.pack_forget()
        if allowed and (self.hero is not None or self.nav_started is not None or busy):
            if self.motion_timer is None:
                self.motion_timer = self.after(40, self.animate_frame)
        else:
            if self.motion_timer is not None:
                self.after_cancel(self.motion_timer)
                self.motion_timer = None
            if self.nav_started is not None:
                self.paint_navigation(1)
                self.nav_started = None
            if self.hero is not None:
                self.paint_hero(0, moving=False)

    def animate_frame(self):
        self.motion_timer = None
        if self.moving_allowed():
            now = time.monotonic()
            if self.nav_started is not None:
                progress = min(1, (now - self.nav_started) / .20)
                self.paint_navigation(1 - (1 - progress) ** 3)
                if progress >= 1:
                    self.nav_started = None
            if self.hero is not None:
                self.paint_hero(now - self.hero_started)
            if self.job_meter.winfo_manager():
                slide_meter(self.job_meter, now)
        self.sync_motion()

    def paint_navigation(self, amount):
        button, indicator = self.nav[self.page]
        color = blend_color(SIDE, SELECT, amount)
        button.configure(bg=color, highlightbackground=color)
        indicator.configure(bg=blend_color(SIDE, BLUE, amount))

    def paint_hero(self, elapsed, moving=True):
        hero = self.hero
        if not hero.find_withtag("art") or (not moving and not hero.motion_active):
            return
        hero.motion_active = moving
        width, height = hero.winfo_width(), hero.winfo_height()
        shift = 7 * math.sin(elapsed * math.tau / 9) if moving else 0
        slide = 24 * (1 - min(1, elapsed / .50)) ** 3 if moving else 0
        hero.coords("art", width - 1 + slide, height / 2 + shift)
        hero.itemconfigure("glint", state="normal" if moving else "hidden")
        if moving:
            start = width * (.48 + .46 * ((elapsed % 4.6) / 4.6))
            hero.coords("glint", start, height - 3, min(width - 2, start + 54), height - 3)

    def logo(self):
        # The supplied artwork is monochrome. Render its luminance as opacity so the
        # original mark, including its antialiased edges, sits directly on the sidebar.
        asset = core.APP / "assets" / "luna-logo.png"
        try:
            from PIL import Image, ImageTk
        except ImportError:
            source = tk.PhotoImage(file=asset)
            icon = source.subsample(max(1, round(max(source.width(), source.height()) / 140)))
            for y in range(icon.height()):
                for x in range(icon.width()):
                    if max(icon.get(x, y)) < 30:
                        icon.transparency_set(x, y, True)
            return icon
        with Image.open(asset) as original:
            opacity = original.convert("L")
            opacity.thumbnail((140, 140), Image.Resampling.LANCZOS)
        artwork = Image.new("RGBA", opacity.size, TEXT)
        artwork.putalpha(opacity.point(lambda value: 0 if value <= 12 else value))
        return ImageTk.PhotoImage(artwork)

    @staticmethod
    def separator(parent):
        return tk.Frame(parent, height=1, bg=LINE)

    @property
    def project(self):
        return self.state["projects"][self.state["active"]]

    @property
    def activity(self):
        return self.project["mode"] == "activity"

    @property
    def kit(self):
        return Path(self.project["root"])

    def label(self, parent, text, size=10, color=TEXT, bold=False):
        return tk.Label(parent, text=text, bg=parent.cget("bg"), fg=color,
                        font=("Segoe UI", size, "bold" if bold else "normal"), anchor="w", justify="left")

    def button(self, parent, text, action, primary=False, danger=False):
        return tk.Button(parent, text=text, command=lambda: self.safely(action), cursor="hand2",
                         bg=BLUE if primary else BUTTON, fg="#10212a" if primary else DANGER if danger else TEXT,
                         activebackground="#abe9fa" if primary else SELECT,
                         activeforeground="#10212a" if primary else DANGER if danger else TEXT,
                         disabledforeground="#658095", relief="flat", bd=0, highlightthickness=1,
                         highlightbackground=BLUE if primary else LINE, highlightcolor=BLUE,
                         takefocus=True, font=("Segoe UI", 10, "bold" if primary else "normal"), padx=12, pady=7)

    def safely(self, callback):
        try:
            callback()
        except (OSError, ValueError, TypeError, RuntimeError, zipfile.BadZipFile, tk.TclError) as error:
            messagebox.showerror("Benchmark Studio", str(error), parent=self)

    def save(self):
        for key, variable in self.fields.items():
            value = variable.get().strip()
            self.project[key] = self.field_values.get(key, {}).get(value, value)
        core.write_json(core.DATA / "projects.json", self.state)

    def update_projects(self):
        self.project_picker.configure(values=[p["name"] for p in self.state["projects"]])
        self.project_picker.current(self.state["active"])

    def switch_project(self, _event):
        self.safely(self.activate_selection)

    def activate_selection(self):
        self.save()
        self.state["active"] = self.project_picker.current()
        self.fields.clear()
        self.field_values.clear()
        self.show("Workspace")

    def close(self):
        if self.job:
            messagebox.showinfo("Job in progress", "Leave the studio open until the active job finishes.", parent=self)
            return
        self.safely(self.save)
        self.destroy()

    def destroy(self):
        for name in ("motion_timer", "poll_timer", "hardware_timer", "app_update_timer"):
            timer = getattr(self, name, None)
            if timer is not None:
                self.after_cancel(timer)
                setattr(self, name, None)
        super().destroy()

    def show(self, page):
        self.save()
        self.fields.clear()
        self.field_values.clear()
        self.hero = None
        for child in self.main.winfo_children():
            child.destroy()
        animate_nav = page != self.page and self.moving_allowed()
        self.page = page
        self.nav_started = time.monotonic() if animate_nav else None
        for name, (button, indicator) in self.nav.items():
            selected = page == name
            color = SELECT if selected and not animate_nav else SIDE
            button.configure(bg=color, fg=BLUE if page == name else TEXT, highlightbackground=color)
            indicator.configure(bg=BLUE if selected and not animate_nav else SIDE)
        if page != "Workspace":
            header = tk.Frame(self.main, bg=BG)
            header.pack(fill="x", pady=(0, 14))
            self.label(header, page, 27, TEXT, True).pack(side="left")
            kit = tk.Frame(header, bg=PANEL, padx=10, pady=4, highlightthickness=1, highlightbackground=LINE)
            kit.pack(side="right")
            self.label(kit, self.project["name"], 10, MUTED).pack()
        self.body = tk.Frame(self.main, bg=BG)
        self.body.pack(fill="both", expand=True)
        self.safely({"Workspace": self.workspace, "Builds": self.builds,
                     "Settings": self.settings, "Results": self.result_page}[page])
        self.sync_motion()

    def card(self, parent, title=None):
        panel = tk.Frame(parent, bg=PANEL, padx=15, pady=11, highlightbackground=LINE, highlightthickness=1)
        if title:
            self.label(panel, title, 13, TEXT, True).pack(anchor="w", pady=(0, 6))
        return panel

    def field(self, parent, label, key, picker=None, options=None, label_width=21):
        row = tk.Frame(parent, bg=PANEL)
        row.pack(fill="x", pady=3)
        self.label(row, label, color=MUTED).pack(side="left", padx=(0, 8))
        row.pack_slaves()[0].configure(width=label_width)
        value = self.project.get(key, "")
        if isinstance(options, dict):
            self.field_values[key] = options
            value = next((label for label, stored in options.items() if stored == value), value)
        self.fields[key] = var = tk.StringVar(value=value)
        if picker:
            self.button(row, "Browse", lambda: self.pick(var, picker)).pack(side="right", padx=(7, 0))
        if options is None:
            widget = ttk.Entry(row, textvariable=var)
        else:
            widget = ttk.Combobox(row, textvariable=var, values=list(options), state="readonly")
        widget.pack(fill="x")
        return widget

    def pick(self, variable, picker):
        if picker == "folder":
            value = filedialog.askdirectory(parent=self, mustexist=False)
        else:
            filetypes = [("Windows executable", "*.exe")] if core.WINDOWS else [("All files", "*")]
            value = filedialog.askopenfilename(parent=self, filetypes=filetypes)
        if value:
            variable.set(value)

    @staticmethod
    def read_hardware(result_queue):
        if not core.WINDOWS:
            result_queue.put(core.linux_hardware())
            return
        script = (
            "$c=Get-CimInstance Win32_Processor | Select-Object -First 1; "
            "$g=@(Get-CimInstance Win32_VideoController | ForEach-Object Name); "
            "$s=Get-CimInstance Win32_ComputerSystem; $o=Get-CimInstance Win32_OperatingSystem; "
            "@{cpu=$c.Name;gpu=$g;ram=[Math]::Round($s.TotalPhysicalMemory/1GB);"
            "os=$o.Caption -replace '^Microsoft ',''} | ConvertTo-Json -Compress"
        )
        try:
            output = subprocess.check_output(
                [core.POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", script],
                creationflags=core.HIDDEN, timeout=12, text=True,
            )
            info = json.loads(output)
            gpu = info.get("gpu") or []
            if isinstance(gpu, str):
                gpu = [gpu]
            visible = [card for card in gpu if not core.is_virtual_gpu_adapter(card)]
            result_queue.put({
                "Processor": (info.get("cpu") or "Unavailable").strip(),
                "Graphics": ", ".join(visible or gpu) or "Unavailable",
                "Memory": f"{info['ram']} GB" if info.get("ram") else "Unavailable",
                "OS": info.get("os") or "Unavailable",
            })
        except (OSError, ValueError, subprocess.SubprocessError):
            result_queue.put({})

    def poll_hardware(self):
        self.hardware_timer = None
        try:
            self.hardware = self.hardware_queue.get_nowait()
        except queue.Empty:
            self.hardware_timer = self.after(200, self.poll_hardware)
            return
        if self.page == "Workspace":
            for name, widget in self.hardware_labels.items():
                widget.configure(text=self.hardware.get(name, "Unavailable"))
        elif self.page == "Builds" and self.activity and self.gpu_filter and self.gpu_filter.winfo_exists():
            self.gpu_filter.configure(values=self.gpu_filter_options())

    def detected_gpu_vendor(self):
        graphics = (self.hardware or {}).get("Graphics", "")
        vendors = core.detect_gpu_vendors(graphics)
        return vendors[0] if vendors else ""

    def gpu_filter_options(self):
        vendor = self.detected_gpu_vendor()
        if vendor:
            return ["All GPUs", f"My GPU ({vendor})", f"My GPU ({vendor}) + ?", "AMD", "NVIDIA", "Intel"]
        return ["All GPUs", "AMD", "NVIDIA", "Intel", "AMD + ?", "NVIDIA + ?", "Intel + ?"]

    def parse_gpu_filter(self, selection):
        text = (selection or "").strip()
        if not text or text == "All GPUs":
            return "", True
        include_unknown = "+ ?" in text
        if text.startswith("My GPU"):
            return self.detected_gpu_vendor(), include_unknown
        if text.startswith("AMD"):
            return "AMD", include_unknown
        if text.startswith("NVIDIA"):
            return "NVIDIA", include_unknown
        if text.startswith("Intel"):
            return "Intel", include_unknown
        return "", True

    def workspace(self):
        hero = tk.Canvas(self.body, height=144, bg=FIELD, highlightthickness=1,
                         highlightbackground=LINE)
        self.hero = hero
        self.hero_started = time.monotonic()
        hero.pack(fill="x", pady=(0, 13))

        def draw_hero(event):
            hero.delete("all")
            hero.motion_active = False
            size = (max(1, round(event.width * .69)), max(1, event.height + 16))
            if getattr(hero, "art_size", None) != size:
                hero.art_size = size
                hero.picture = self.art.photo("hero", size, background=FIELD)
            hero.create_image(event.width - 1, event.height / 2, image=hero.picture, anchor="e", tags="art")
            hero.create_line(0, 0, 0, 0, fill="#77bbd4", state="hidden", tags="glint")
            hero.create_text(26, 57, anchor="w", text="LUNA Benchmark", fill=TEXT,
                             font=("Segoe UI", 30, "bold"))
            hero.create_text(28, 92, anchor="w", text=self.project["name"], fill="#c1d5e6",
                             font=("Segoe UI", 12))
            if self.moving_allowed():
                self.paint_hero(time.monotonic() - self.hero_started)
            self.sync_motion()

        hero.bind("<Configure>", draw_hero)
        upper = tk.Frame(self.body, bg=BG)
        upper.pack(fill="x", pady=(0, 13))
        upper.grid_columnconfigure(0, weight=2, uniform="overview")
        upper.grid_columnconfigure(1, weight=3, uniform="overview")
        specs = self.card(upper, "System specs")
        specs.grid(row=0, column=0, sticky="nsew", padx=(0, 7))
        self.hardware_labels = {}
        for name in ("Processor", "Graphics", "Memory", "OS"):
            line = tk.Frame(specs, bg=PANEL)
            line.pack(fill="x", pady=6)
            category = self.label(line, name, 9, MUTED)
            category.configure(width=10)
            category.pack(side="left", anchor="n", padx=(0, 5))
            value = self.hardware.get(name, "Unavailable") if self.hardware is not None else "Detecting…"
            widget = self.label(line, value, 10, TEXT, True)
            widget.pack(side="left", fill="x", expand=True)
            line.bind("<Configure>", lambda event, label=widget, key=category:
                      label.configure(wraplength=max(70, event.width - key.winfo_reqwidth() - 5)))
            self.hardware_labels[name] = widget

        controls = self.card(upper)
        controls.grid(row=0, column=1, sticky="nsew", padx=(7, 0))
        primary = self.button(controls, "▶   Run benchmark", lambda: self.run(True), True)
        primary.configure(font=("Segoe UI", 12, "bold"), pady=9)
        primary.pack(fill="x", pady=(1, 9))
        if self.activity:
            names = core.queue(self.kit)
            if self.project.get("only") and self.project["only"] not in names:
                self.project["only"] = ""
            labels = {row[0]: f"{row[1]} · {row[3]}" if row[3] else row[1] for row in core.catalog(self.kit)}
            options = {"All queued builds" if names else "No builds queued": ""}
            for slug in names:
                name = labels.get(slug, slug)
                options[name if name not in options else f"{name} ({slug})"] = slug
            build_field = self.field(controls, "Build scope", "only", options=options, label_width=16)
            if not names:
                build_field.configure(state="disabled")
            self.field(controls, "Run code (optional)", "code", label_width=16)
            actions = tk.Frame(controls, bg=PANEL)
            actions.pack(fill="x", pady=(5, 0))
            self.elevate = tk.BooleanVar(value=self.project.get("elevated", True))
            ttk.Checkbutton(actions, text="Elevate PresentMon", variable=self.elevate,
                            command=lambda: self.project.update(elevated=self.elevate.get())).pack(side="left")
            self.button(actions, "Stop after run", self.stop).pack(side="right")
            self.button(actions, "Resume", lambda: self.run(False)).pack(side="right", padx=5)
            self.label(controls, "Series S + Series X  ·  Automated input and screenshots",
                       9, MUTED).pack(anchor="w", pady=(7, 0))
        else:
            _, manifest = core.custom_fields(self.project)
            runs = core.custom_runs(manifest)
            if self.project.get("only") not in runs:
                self.project["only"] = ""
            if len(runs) > 1 or "runs" in manifest:
                options = {"All queued runs": "", **{run_id: run_id for run_id in runs}}
                scope = self.field(controls, "Run scope", "only", options=options, label_width=16)
                if not runs:
                    scope.configure(state="disabled")
            self.label(controls, "Edit launch arguments, duration and capture options in Settings.",
                       10, MUTED).pack(anchor="w", pady=6)
            self.button(controls, "Open kit settings", lambda: self.show("Settings")).pack(anchor="w")

        inputs = self.card(self.body, "Project setup")
        inputs.pack(fill="x")
        self.field(inputs, "Build destination", "build_dir", "folder")
        self.field(inputs, "Game executable", "game", "exe")
        self.field(inputs, "Git or release URL" if self.activity else "URL or source folder", "source",
                   None if self.activity else "folder")
        self.field(inputs, "Tag or commit", "ref")
        actions = tk.Frame(inputs, bg=PANEL)
        actions.pack(anchor="e", pady=(6, 0))
        self.button(actions, "Save project", self.save_notice).pack(side="left")
        if self.activity:
            self.button(actions, "Browse review list",
                        lambda: self.open_add_source_dialog(focus_review=True)).pack(side="left", padx=(8, 0))
            self.button(actions, "Add source to builds", self.add_source).pack(side="left", padx=(8, 0))

    def save_notice(self):
        self.save()
        self.status.set("Project saved")

    def add_source(self):
        self.available()
        self.save()
        source_text = (self.project.get("source", "") or "").strip()
        if core.is_activity_review_url(source_text) or source_text.rstrip("/") == core.ACTIVITY_REVIEW_API:
            self.open_add_source_dialog(focus_review=True, review_api=core.ACTIVITY_REVIEW_API)
            return
        name = core.add_source(self.project)
        for key in ("source", "ref"):
            self.fields[key].set(self.project[key])
        self.find_build = name
        self.status.set(f"Source selected · {name}")
        self.show("Builds")

    def open_add_source_dialog(self, focus_review=False, review_api=None):
        self.available()
        self.save()
        AddSourceDialog(self, focus_review=focus_review, review_api=review_api)

    def open_integrity_dialog(self):
        self.save()
        IntegrityDialog(self)

    def tree(self, parent, columns, height=8, select="browse"):
        frame = tk.Frame(parent, bg=PANEL)
        frame.pack(fill="both", expand=True)
        widget = ttk.Treeview(frame, columns=[name for name, _ in columns], show="headings",
                              height=height, selectmode=select)
        for name, width in columns:
            widget.heading(name, text=name, anchor="w")
            widget.column(name, width=width, minwidth=55, anchor="w")
        widget.tag_configure("even", background=FIELD)
        widget.tag_configure("odd", background=ALT)
        scroll = ttk.Scrollbar(frame, orient="vertical", command=widget.yview)
        widget.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        widget.pack(side="left", fill="both", expand=True)
        return widget

    def builds(self):
        if not self.activity:
            box = self.card(self.body, "Custom build")
            box.pack(fill="both", expand=True)
            _, manifest = core.custom_fields(self.project)
            self.label(box, "Build command", color=MUTED, bold=True).pack(anchor="w")
            build = manifest.get("build", {})
            command = core.platform_option(build, "platform_commands", build.get("command", []))
            self.label(box, json.dumps(command)).pack(anchor="w", pady=5)
            self.label(box, self.project["build_dir"] or "Choose a build folder on Home.").pack(anchor="w", pady=5)
            entries = self.tree(box, [("Recent build logs for this kit", 500)])
            for path in sorted((self.kit / "studio-logs").glob("*build*.log"), reverse=True):
                entries.insert("", "end", values=(path.name,))
            actions = tk.Frame(self.body, bg=BG)
            actions.pack(fill="x", pady=9)
            self.button(actions, "Build project", lambda: self.custom_job("build"), True).pack(side="left")
            self.button(actions, "Open build folder", self.open_build_folder).pack(side="left", padx=7)
            self.button(actions, "Open job log", self.open_log).pack(side="left")
            self.button(actions, "Verify SHA", self.open_integrity_dialog).pack(side="left", padx=7)
            return

        toolbar = tk.Frame(self.body, bg=BG)
        toolbar.pack(fill="x", pady=(0, 11))
        self.build_filter = tk.StringVar(value=self.find_build)
        self.find_build = ""
        self.label(toolbar, "Find a build", 10, MUTED, True).pack(side="left", padx=(0, 7))
        ttk.Entry(toolbar, textvariable=self.build_filter, width=17).pack(side="left")
        self.label(toolbar, "GPU", 10, MUTED, True).pack(side="left", padx=(11, 6))
        options = self.gpu_filter_options()
        if self.gpu_choice not in options:
            self.gpu_choice = options[0]
        self.gpu_var = tk.StringVar(value=self.gpu_choice)
        self.gpu_filter = ttk.Combobox(toolbar, textvariable=self.gpu_var, values=options,
                                       state="readonly", width=17)
        self.gpu_filter.pack(side="left")
        self.gpu_filter.bind("<<ComboboxSelected>>", lambda _: self.safely(self._on_gpu_filter_change))
        self.button(toolbar, "Check updates", lambda: self.scan_updates(force=True)).pack(side="right")
        self.button(toolbar, "Verify SHA", self.open_integrity_dialog).pack(side="right", padx=7)
        self.button(toolbar, "+ Add source", self.open_add_source_dialog, True).pack(side="right")

        box = self.card(self.body)
        box.pack(fill="both", expand=True)
        header = tk.Frame(box, bg=PANEL, height=34)
        header.pack(fill="x")
        header.pack_propagate(False)
        self.label(header, "Build", 10, MUTED, True).pack(side="left", padx=14)
        header_actions = tk.Frame(header, bg=PANEL, width=197)
        header_actions.pack(side="right", fill="y", padx=(0, 28))
        header_actions.pack_propagate(False)
        self.label(header_actions, "Actions", 9, MUTED, True).pack(side="right", fill="y")
        column = self.label(header, "Status", 9, MUTED, True)
        column.configure(width=21)
        column.pack(side="right", fill="y", padx=(5, 7))
        visibility = self.label(header, "Visibility", 9, MUTED, True)
        visibility.configure(width=14)
        visibility.pack(side="right", fill="y", padx=(4, 12))
        list_box = tk.Frame(box, bg=FIELD)
        list_box.pack(fill="both", expand=True)
        self.build_canvas = canvas = tk.Canvas(list_box, bg=FIELD, highlightthickness=0)
        scrollbar = ttk.Scrollbar(list_box, orient="vertical", command=canvas.yview)
        scrollbar.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        canvas.configure(yscrollcommand=scrollbar.set)
        self.build_list = rows = tk.Frame(canvas, bg=FIELD)
        window = canvas.create_window(0, 0, window=rows, anchor="nw")
        canvas.bind("<Configure>", lambda event: canvas.itemconfigure(window, width=event.width))
        rows.bind("<Configure>", lambda _: canvas.configure(scrollregion=canvas.bbox("all")))
        self.build_filter.trace_add("write", lambda *_: self.safely(self.render_build_rows))

        footer = tk.Frame(self.body, bg=BG)
        footer.pack(fill="x", pady=(10, 0))
        self.button(footer, "Open job log", self.open_log).pack(side="right")
        self.button(footer, "Open build folder", self.open_build_folder).pack(side="right", padx=7)
        caption = "Stop batch" if self.batch_cancel else "Queue visible"
        self.queue_visible_btn = self.button(footer, caption, self.queue_visible_builds)
        self.queue_visible_btn.pack(side="right", padx=(0, 7))
        self.build_status = self.label(footer, "", 10, MUTED)
        self.build_status.pack(side="left", fill="x", expand=True)
        self.render_build_rows()
        self.scan_updates()

    def scroll_builds(self, event):
        if self.page == "Builds" and self.activity and hasattr(self, "build_list"):
            widget = str(event.widget)
            if widget == str(self.build_canvas) or widget.startswith(str(self.build_list)):
                self.build_canvas.yview_scroll(-int(event.delta / 120) * 3, "units")
                return "break"

    def build_records(self):
        work = Path(self.project["build_dir"]) if self.project["build_dir"] else None
        if work and not work.is_absolute():
            work = None
        rows = []
        for row in core.catalog(self.kit):
            slug = row[0]
            info = core.installed_build(work, slug)
            cache_key = (str(work), slug, row[2], info.get("commit")) if info else None
            partial = bool(work and re.fullmatch(r"[a-z0-9][a-z0-9-]*", slug)
                           and ((work / f"{slug}-src").exists() or (work / f"{slug}-run").exists()))
            rows.append((row, info, cache_key, partial))
        return rows

    def _on_gpu_filter_change(self):
        self.gpu_choice = self.gpu_var.get()
        self.render_build_rows()

    def visible_build_records(self, records=None):
        entries = self.build_records() if records is None else records
        query = self.build_filter.get().casefold().strip()
        vendor, include_unknown = self.parse_gpu_filter(
            self.gpu_var.get() if hasattr(self, "gpu_var") else self.gpu_choice)
        shown = []
        for entry in entries:
            row, info = entry[0], entry[1]
            if query and query not in " ".join(row[:5]).casefold() and not (
                    info and query in str(info.get("version", "")).casefold()):
                continue
            if not core.gpu_matches_filter(row[4], vendor, include_unknown):
                continue
            shown.append(entry)
        return shown

    def render_build_rows(self):
        if self.page != "Builds" or not self.activity:
            return
        canvas = self.build_canvas
        start = canvas.yview()[0]
        for child in self.build_list.winfo_children():
            child.destroy()
        records = self.build_records()
        shown = self.visible_build_records(records)
        queued = set(core.queue(self.kit))
        for index, (row, info, key, partial) in enumerate(shown):
            slug, name, source, ref, gpu, _ = row
            revision = info.get("version") if info else ref
            if "/releases/tag/" in (revision or ""):
                revision = core.release_link(revision)[1]
            if revision and len(revision) in (40, 64) and all(char in "0123456789abcdef" for char in revision.lower()):
                revision = revision[:12]
            remote = self.update_cache.get(key)
            frame = tk.Frame(self.build_list, bg=FIELD if index % 2 == 0 else ALT, padx=13, pady=7)
            frame.pack(fill="x")
            title = tk.Frame(frame, bg=frame.cget("bg"))
            self.label(title, f"{name}   ·   {revision or 'Latest'}", 11, TEXT, True).pack(anchor="w")
            github_repo = core.github_repository(source)
            flag = self.build_visibility(github_repo)
            repo = "Private repository" if flag in {"Private", "Internal"} else source.split("://", 1)[-1]
            self.label(title, f"{repo}   ·   {gpu if gpu != '?' else 'GPU support unspecified'}", 9, MUTED).pack(anchor="w")
            actions = tk.Frame(frame, bg=frame.cget("bg"), width=197)
            actions.pack(side="right", fill="y")
            actions.pack_propagate(False)
            busy = bool(self.job)
            current_job = self.build_job == slug
            if current_job:
                status, color = "Working…", BLUE
            elif remote:
                status, color = f"Update · {remote}", BLUE
            elif info:
                status, color = ("Ready to run" if slug in queued else "Installed"), "#83dbc5"
            elif partial:
                status, color = "Partial download", "#e6ba87"
            else:
                status, color = "Available", MUTED
            if info or partial:
                delete = self.button(actions, "Delete", lambda row=row: self.delete_build(row), danger=True)
                delete.configure(state="disabled" if busy else "normal")
                delete.pack(side="right", padx=(6, 0))
            if not info or remote or slug not in queued:
                caption = "Update" if remote else "Finish setup" if info else "Download"
                button = self.button(actions, caption, lambda row=row, remote=remote: self.download_build(row, remote),
                                     primary=bool(remote))
                button.configure(state="disabled" if busy else "normal")
                button.pack(side="right")
            state = self.label(frame, status if len(status) < 25 else status[:23] + "…", 9, color, True)
            state.configure(width=21)
            state.pack(side="right", padx=(5, 7))
            if github_repo:
                checking = github_repo in self.visibility_pending
                access = self.button(frame, "Checking…" if checking else flag or "Check visibility",
                                     lambda row=row: self.check_build_visibility(row))
                access.configure(width=12, state="disabled" if checking or busy else "normal",
                                 fg={"Public": "#83dbc5", "Private": "#e6ba87"}.get(flag, TEXT))
            else:
                access = self.label(frame, "Unverified", 9, MUTED)
                access.configure(width=14)
            access.pack(side="right", padx=(4, 12))
            title.pack(side="left", fill="x", expand=True)
        if not shown:
            self.label(self.build_list, "No builds match the search.", color=MUTED).pack(anchor="w", padx=12, pady=14)
        installed = sum(bool(record[1]) for record in records)
        available = sum(bool(self.update_cache.get(record[2])) for record in records)
        self.build_status.configure(text=f"{installed} installed   ·   {available} updates available")
        canvas.update_idletasks()
        canvas.yview_moveto(start)

    def build_visibility(self, repo):
        cached = self.visibility_cache.get(repo)
        return cached[0] if cached and time.monotonic() - cached[1] < 300 else None

    def check_build_visibility(self, row):
        self.available()
        repo = core.github_repository(row[2])
        if not repo or repo in self.visibility_pending:
            return
        self.visibility_pending.add(repo)
        self.status.set(f"Checking visibility · {row[1]}")
        self.render_build_rows()

        def worker():
            result = core.repository_visibility(row[2])
            self.visibility_messages.put((repo, row[1], result))

        threading.Thread(target=worker, daemon=True).start()

    def poll_visibility(self):
        changed = False
        for _ in range(MAX_QUEUE_BATCH):
            try:
                repo, name, result = self.visibility_messages.get_nowait()
            except queue.Empty:
                break
            self.visibility_pending.discard(repo)
            self.visibility_cache[repo] = (result, time.monotonic())
            if not self.job:
                self.status.set(f"{name} · {result}")
            changed = True
        if changed:
            self.render_build_rows()

    def scan_updates(self, force=False):
        if self.update_scan:
            if force:
                self.status.set("Already checking for updates")
            return
        pending = [(row, info, key) for row, info, key, _ in self.build_records()
                   if info and (force or key not in self.update_cache)]
        if not pending:
            if force:
                self.status.set("No installed builds to check")
            return
        origin = self.kit
        self.status.set("Checking for build updates")

        def worker():
            errors = 0
            rate_limited = 0
            for index, (row, info, key) in enumerate(pending):
                if index:
                    time.sleep(0.25)
                try:
                    revision = core.check_build_update(row, info)
                except (OSError, ValueError, subprocess.SubprocessError, RuntimeError) as error:
                    errors += 1
                    if "rate-limit" in str(error).lower() or "429" in str(error):
                        rate_limited += 1
                else:
                    self.update_messages.put((origin, key, revision))
            self.update_messages.put((origin, None, (errors, rate_limited)))

        self.update_scan = threading.Thread(target=worker, daemon=True)
        self.update_scan.start()

    def poll_updates(self):
        changed = False
        while True:
            try:
                origin, key, value = self.update_messages.get_nowait()
            except queue.Empty:
                break
            if key is None:
                self.update_scan = None
                errors, rate_limited = value if isinstance(value, tuple) else (value, 0)
                if origin == self.kit and not self.job:
                    if rate_limited:
                        self.status.set("Rate-limited while checking updates; try again shortly")
                    elif errors:
                        self.status.set(f"Could not check {errors} source(s)")
                    else:
                        self.status.set("Update check complete")
                elif self.page == "Builds" and self.activity and origin != self.kit:
                    self.scan_updates()
            else:
                self.update_cache[key] = value
                changed |= origin == self.kit
        if changed:
            self.render_build_rows()

    def download_build(self, row, revision=None):
        self.available()
        repo = core.github_repository(row[2])
        if repo and (repo in self.visibility_pending or not self.build_visibility(repo)):
            self.check_build_visibility(row)
            return
        self.save()
        core.validate_paths(self.project, game_required=False, check_game=False)
        label = ("Updating " if revision else "Downloading ") + row[1]
        self.build_action(row, label, revision)

    def delete_build(self, row):
        self.available()
        self.save()
        if not messagebox.askyesno("Delete build", f"Delete the downloaded files for {row[1]}? "
                                   "Saved benchmark results and shared runtimes will be kept.", parent=self):
            return
        self.build_action(row, f"Deleting {row[1]}", deleting=True)

    def build_action(self, row, label, revision=None, deleting=False):
        logs = self.kit / "studio-logs"
        logs.mkdir(exist_ok=True)
        self.build_log = logs / f"{datetime.now():%Y-%m-%d_%H%M%S_%f}-{row[0]}.log"
        project, log_path = dict(self.project), self.build_log
        self.last_failed_build_log = None
        candidates = []
        work = Path(project["build_dir"])
        if not deleting and work.is_absolute() and re.fullmatch(r"[a-z0-9][a-z0-9-]*", row[0]):
            for name in (f"build-{row[0]}.log", f"git-{row[0]}.log.err"):
                diagnostic_log = work / "logs" / name
                candidates.append((diagnostic_log, log_stamp(diagnostic_log)))

        def worker():
            try:
                with log_path.open("wb", buffering=0) as log:
                    if deleting:
                        core.delete_activity_build(project, row)
                    else:
                        core.install_activity_build(project, row, revision or "", log)
            except Exception as error:
                failure = str(error) if deleting else build_diagnostic(error, log_path, candidates)
                self.messages.put((False, failure))
            else:
                self.messages.put((True, f"{row[1]} {'deleted' if deleting else 'ready to run'}"))

        thread = threading.Thread(target=worker, daemon=True)
        self.job = (thread, label, self.kit)
        self.build_job = row[0]
        self.status.set(label)
        self.render_build_rows()
        thread.start()

    def queue_visible_builds(self):
        if self.batch_cancel:
            self.batch_cancel.set()
            self.status.set("Stopping batch after current build")
            return
        self.available()
        self.save()
        core.validate_paths(self.project, game_required=False, check_game=False)
        queued = set(core.queue(self.kit))
        targets = [row for row, info, _, _ in self.visible_build_records()
                   if not (info and row[0] in queued)][:core.MAX_BATCH_BUILDS]
        if not targets:
            raise ValueError("All visible builds are already installed and queued.")
        if not messagebox.askyesno(
                "Download & queue builds",
                f"Download, compile, and queue {len(targets)} visible build(s)?\n"
                "Any build that fails to compile will be skipped.",
                parent=self):
            return
        self._start_batch_build(targets)

    def queue_added_builds(self, slugs):
        """Offer to download, compile, and queue builds just added from a review list API."""
        if not slugs:
            return
        self.available()
        self.save()
        core.validate_paths(self.project, game_required=False, check_game=False)
        targets = core.batch_catalog_rows(self.kit, slugs)
        if not targets:
            return
        if messagebox.askyesno(
                "Download & queue builds",
                f"Download, compile, and queue {len(targets)} build(s) added from the review list?\n"
                "Any build that fails to compile will be skipped.",
                parent=self):
            self._start_batch_build(targets)

    def _start_batch_build(self, targets):
        assert targets
        self.batch_cancel = threading.Event()
        logs = self.kit / "studio-logs"
        logs.mkdir(exist_ok=True)
        project = dict(self.project)
        cancel_event = self.batch_cancel
        thread = threading.Thread(target=self._run_batch_build,
                                  args=(project, targets, logs, cancel_event), daemon=True)
        self.job = (thread, "Batch build", self.kit)
        self.build_job = targets[0][0]
        self.status.set(f"Batch build (0/{len(targets)})")
        if self.queue_visible_btn and self.queue_visible_btn.winfo_exists():
            self.queue_visible_btn.configure(text="Stop batch")
        self.render_build_rows()
        thread.start()

    def _run_batch_build(self, project, targets, logs, cancel_event):
        succeeded, failed = 0, []
        total = len(targets)
        for index, row in enumerate(targets[:core.MAX_BATCH_BUILDS], start=1):
            if cancel_event.is_set():
                break
            self.build_job = row[0]
            log_path = logs / f"{datetime.now():%Y-%m-%d_%H%M%S_%f}-{row[0]}.log"
            self.build_log = log_path
            try:
                with log_path.open("wb", buffering=0) as log:
                    core.install_activity_build(project, row, "", log)
                succeeded += 1
            except Exception as error:
                failed.append(f"{row[1]}: {error}")
        if failed and succeeded == 0 and not cancel_event.is_set():
            self.messages.put((False, "\n".join(failed[:8])))
            return
        summary = f"Batch queued {succeeded}/{total} builds"
        if failed:
            summary += f" ({len(failed)} skipped)"
        elif cancel_event.is_set():
            summary += " (stopped)"
        self.messages.put((True, summary))

    @staticmethod
    def log_excerpt(path):
        if not path or not path.is_file():
            return ""
        with path.open("rb") as stream:
            stream.seek(max(0, path.stat().st_size - 4500))
            lines = stream.read().decode("utf-8", errors="replace").splitlines()
        return "\n".join(line.strip() for line in lines if line.strip())

    def settings(self):
        panel = self.card(self.body, "Kit configuration")
        panel.pack(fill="x", pady=(0, 10))
        if self.activity:
            self.field(panel, "PresentMon executable", "presentmon", "exe")
            files = {"Queue": "queue.txt", "Controller bindings": "builds/bindings.ini",
                     "Series S profile": "fair/profiles/series-s.ini", "Series X profile": "fair/profiles/series-x.ini",
                     "Series S expectations": "fair/profiles/series-s.expect", "Series X expectations": "fair/profiles/series-x.expect",
                     "Shortcut policy": "fair/switches.json", "Detection rules": "fair/cuts.json",
                     "Benchmark runner": "scripts/run_bench.ps1"}
            files = {label: name for label, name in files.items() if (self.kit / name).is_file()}
        else:
            files = {"Custom kit settings": "benchkit.json"}
        self.field(panel, "ZIP output folder", "zip_output", "folder")
        self.label(panel, "Leave blank to use the kit default. A custom location gets one folder per session.",
                   9, MUTED).pack(anchor="w", pady=(3, 5))
        output_actions = tk.Frame(panel, bg=PANEL)
        output_actions.pack(fill="x", pady=(0, 6))
        self.button(output_actions, "Open ZIP folder", self.open_zip_folder).pack(side="left")
        if self.activity:
            self.button(output_actions, "Copy current ZIPs", self.copy_current_zips).pack(side="left", padx=7)
        self.button(output_actions, "Save project", self.save_notice).pack(side="right")
        self.button(output_actions, "Check app update", lambda: self.check_app_update(manual=True)).pack(side="right", padx=(0, 7))
        auto_upd = tk.BooleanVar(self, value=self.auto_update)
        ttk.Checkbutton(output_actions, text="Auto-update app", variable=auto_upd,
                        command=lambda: self.safely(lambda: self.set_auto_update(auto_upd.get()))).pack(side="right", padx=7)
        pre = tk.BooleanVar(self, value=(self.update_channel == "prerelease"))
        ttk.Checkbutton(output_actions, text="Include prerelease updates", variable=pre,
                        command=lambda: self.safely(lambda: self.set_update_channel("prerelease" if pre.get() else "stable"))).pack(side="right", padx=7)
        motion = tk.BooleanVar(self, value=self.animate_launcher)
        ttk.Checkbutton(output_actions, text="Animate launcher", variable=motion,
                        command=lambda: self.safely(lambda: self.set_launcher_motion(motion.get()))).pack(side="right", padx=7)
        picker = ttk.Combobox(panel, values=list(files), state="readonly")
        picker.current(0)
        picker.pack(fill="x", pady=3)
        box = self.card(self.body)
        box.pack(fill="both", expand=True)
        editor = tk.Text(box, bg=SIDE, fg=TEXT, insertbackground=TEXT, relief="flat", undo=True,
                         wrap="none", font=("Consolas", 11), padx=10, pady=8)
        def load():
            editor.delete("1.0", "end")
            editor.insert("1.0", core.read_text(self.kit / files[picker.get()]))
            editor.edit_reset()
        def save_file():
            self.available()
            filename = files[picker.get()]
            contents = editor.get("1.0", "end-1c")
            if filename.endswith(".json"):
                parsed = json.loads(contents)
                if filename == "benchkit.json" and (not isinstance(parsed, dict) or parsed.get("version") != 1):
                    raise ValueError("A custom kit must declare version 1.")
            core.atomic_text(self.kit / filename, contents, "utf-8-sig" if filename.endswith(".ps1") else "utf-8")
            self.save()
            self.status.set(f"Saved {filename}")
        picker.bind("<<ComboboxSelected>>", lambda _: self.safely(load))
        actions = tk.Frame(box, bg=PANEL)
        actions.pack(side="bottom", fill="x", pady=(8, 0))
        self.button(actions, "Save kit settings", save_file, True).pack(side="left")
        self.button(actions, "Open kit folder", lambda: core.open_path(self.kit)).pack(side="left", padx=8)
        scroll = ttk.Scrollbar(box, orient="vertical", command=editor.yview)
        scroll.pack(side="right", fill="y")
        horizontal = ttk.Scrollbar(box, orient="horizontal", command=editor.xview)
        horizontal.pack(side="bottom", fill="x")
        editor.configure(yscrollcommand=scroll.set, xscrollcommand=horizontal.set)
        editor.pack(fill="both", expand=True)
        load()

    def set_launcher_motion(self, enabled):
        self.animate_launcher = enabled
        self.state["animate_launcher"] = enabled
        self.save()
        self.sync_motion()

    def set_auto_update(self, enabled):
        self.auto_update = enabled
        self.state["auto_update"] = enabled
        self.save()
        if enabled:
            self.maybe_check_app_update()

    def set_update_channel(self, channel):
        self.update_channel = "prerelease" if str(channel).strip().lower() in ("prerelease", "pre-release", "beta", "preview", "all") else "stable"
        self.state["update_channel"] = self.update_channel
        self.save()
        self.app_update_dismissed = False
        if self.auto_update:
            self.maybe_check_app_update()

    def maybe_check_app_update(self):
        self.app_update_timer = None
        if self.auto_update:
            self.check_app_update(manual=False)
            self.app_update_timer = self.after(15 * 60 * 1000, self.maybe_check_app_update)

    def check_app_update(self, manual=False):
        if self.app_update_checking or self.app_update_downloading:
            if manual:
                self.status.set("Already checking for app updates")
            return
        self.app_update_checking = True
        if manual:
            self.app_update_dismissed = False
            self.status.set("Checking GitHub for app updates…")

        def worker():
            try:
                info = core.check_app_update(channel=getattr(self, "update_channel", "stable"))
            except Exception as error:
                self.app_update_queue.put(("check_error", manual, str(error)))
            else:
                self.app_update_queue.put(("check_done", manual, info))

        threading.Thread(target=worker, daemon=True).start()

    def start_app_update_download(self, info, auto_prompt=False):
        if self.app_update_downloading:
            return
        if not getattr(sys, "frozen", False):
            self.apply_staged_app_update()
            return
        self.app_update_downloading = True
        self.app_update_progress = f"Downloading v{info['version']}…"
        self.render_app_update_banner()

        def on_progress(done, total):
            pct = f" {int(done * 100 / total)}%" if total else ""
            self.app_update_queue.put(("progress", auto_prompt, f"Downloading v{info['version']}…{pct}"))

        def worker():
            try:
                path = core.download_app_update(info, progress=on_progress)
            except Exception as error:
                self.app_update_queue.put(("download_error", auto_prompt, str(error)))
            else:
                self.app_update_queue.put(("download_done", auto_prompt, path))

        threading.Thread(target=worker, daemon=True).start()

    def apply_staged_app_update(self):
        if self.job:
            messagebox.showinfo("Update ready", "Wait for the current job or benchmark to finish, then click Install & Restart.", parent=self)
            return
        try:
            core.apply_app_update(self.app_update_file)
        except Exception as error:
            messagebox.showerror("App update failed", str(error), parent=self)
            return
        self.save()
        self.destroy()

    def dismiss_app_update(self):
        self.app_update_dismissed = True
        self.render_app_update_banner()

    def render_app_update_banner(self):
        for child in self.update_banner.winfo_children():
            child.destroy()
        info = self.app_update_info
        if not info or self.app_update_dismissed:
            self.update_banner.pack_forget()
            return
        bar = tk.Frame(self.update_banner, bg=SELECT, padx=16, pady=8,
                       highlightbackground=BLUE, highlightthickness=1)
        bar.pack(fill="x", padx=25, pady=(12, 0))
        if self.app_update_downloading:
            text = self.app_update_progress or f"Downloading LUNA Benchmark Studio v{info['version']}…"
        elif self.app_update_file:
            text = f"LUNA Benchmark Studio v{info['version']} is ready (SHA-256 verified)."
        else:
            text = f"Update available: LUNA Benchmark Studio v{info['version']} (current v{core.APP_VERSION})."
        self.label(bar, text, 10, TEXT, True).pack(side="left")
        if not self.app_update_downloading:
            self.button(bar, "Dismiss", self.dismiss_app_update).pack(side="right", padx=(6, 0))
            if self.app_update_file or not getattr(sys, "frozen", False):
                self.button(bar, "Install & Restart", self.apply_staged_app_update, primary=True).pack(side="right")
            else:
                self.button(bar, "Update now", lambda: self.start_app_update_download(info, auto_prompt=True), primary=True).pack(side="right")
        self.update_banner.pack(side="top", fill="x", before=self.main)

    def poll_app_update(self):
        for _ in range(32):
            try:
                kind, flag, payload = self.app_update_queue.get_nowait()
            except queue.Empty:
                break
            if kind == "check_done":
                self.app_update_checking = False
                if payload:
                    key = payload.get("sha256") or payload.get("tag") or payload.get("version") or ""
                    if key != self.app_update_prompted_key:
                        self.app_update_dismissed = False
                    self.app_update_info = payload
                    self.render_app_update_banner()
                    should_ask = (flag or key != self.app_update_prompted_key) and not self.job
                    if should_ask:
                        self.app_update_prompted_key = key
                        if messagebox.askyesno(
                            "Update available",
                            f"A new update is available on GitHub: LUNA Benchmark Studio v{payload['version']}.\n\n"
                            "Download and install it now?",
                            parent=self,
                        ):
                            self.start_app_update_download(payload, auto_prompt=True)
                elif flag:
                    self.status.set(f"LUNA Benchmark Studio v{core.APP_VERSION} is up to date")
            elif kind == "check_error":
                self.app_update_checking = False
                if flag:
                    self.status.set("Could not check for app updates")
            elif kind == "progress":
                self.app_update_progress = payload
                self.render_app_update_banner()
            elif kind == "download_done":
                self.app_update_downloading = False
                self.app_update_file = payload
                self.render_app_update_banner()
                if not self.job:
                    self.apply_staged_app_update()
            elif kind == "download_error":
                self.app_update_downloading = False
                self.app_update_progress = ""
                self.render_app_update_banner()
                if flag:
                    messagebox.showerror("App update failed", payload, parent=self)

    def choose_kit(self):
        self.available()
        dialog = tk.Toplevel(self, bg=BG, padx=20, pady=15)
        dialog.title("Add bench kit")
        dialog.transient(self)
        dialog.grab_set()
        dialog.cover = self.art.photo("cover", (124, 170))
        tk.Label(dialog, image=dialog.cover, bg=BG, bd=0).pack(side="left", padx=(0, 18))
        content = tk.Frame(dialog, bg=BG)
        content.pack(side="left", fill="both", expand=True)
        self.label(content, "Add a bench kit", 18, TEXT, True).pack(anchor="w", pady=(11, 9))
        self.label(content, "Import an actiVIty kit or a custom benchkit.json.", color=MUTED).pack(anchor="w", pady=(0, 14))
        row = tk.Frame(content, bg=BG)
        row.pack(fill="x")
        def finish(path):
            if path:
                p = Path(path)
                self.install_project(core.import_kit(path, p.parent.name if p.name == "benchkit.json" else p.stem))
                dialog.destroy()
        def create():
            name = simpledialog.askstring("New bench kit", "Kit name", parent=dialog)
            if not name or not name.strip():
                return
            self.install_project(core.create_custom_kit(name.strip()))
            dialog.destroy()
            self.show("Settings")

        self.button(row, "Import file", lambda: finish(filedialog.askopenfilename(
            parent=dialog, filetypes=[("Kit ZIP or manifest", "*.zip *.json")]))).pack(side="left")
        self.button(row, "Import folder", lambda: finish(filedialog.askdirectory(parent=dialog))).pack(side="left", padx=7)
        self.button(row, "Create custom kit", create, True).pack(side="left")

    def install_project(self, project):
        self.save()
        self.fields.clear()
        self.state["projects"].append(project)
        self.state["active"] = len(self.state["projects"]) - 1
        self.update_projects()
        self.show("Workspace")

    def available(self):
        if self.job:
            raise ValueError("Wait for the current build or benchmark to finish.")

    def confirm_run_integrity(self, slugs=None):
        checks = core.verify_project_shas(self.project, slugs=slugs)
        issues = [c for c in checks if c["status"] in ("mismatch", "modified")]
        if not issues:
            return True
        preview = "\n".join(f"• {c['name']}: {c['detail']}" for c in issues[:8])
        if len(issues) > 8:
            preview += f"\n…and {len(issues) - 8} more."
        return messagebox.askyesno(
            "SHA-256 mismatch detected",
            f"The following files failed SHA-256 verification:\n\n{preview}\n\n"
            "Continue running the benchmark anyway?",
            parent=self,
        )

    def run(self, fresh):
        self.available()
        self.save()
        if self.activity:
            if fresh and (self.kit / "results").exists() and not messagebox.askyesno(
                    "Start fresh run", "Archive the current results and start a new run?", parent=self):
                return
            root, code, only = core.prepare_activity_run(self.project, fresh)
            slugs = [only] if only else core.queue(root)
            if not self.confirm_run_integrity(slugs):
                return
            destination = core.check_zip_output(self.project)
            self.job = (core.start_activity(root, code, only, self.elevate.get(), fresh), "Benchmark", root)
            self.activity_zip_project = dict(self.project) if destination else None
            self.status.set("Benchmark starting")
            self.sync_motion()
        else:
            if not self.confirm_run_integrity():
                return
            self.custom_job("run")

    def stop(self):
        if not self.job or not isinstance(self.job[0], subprocess.Popen) or self.job[2] != self.kit:
            raise ValueError("There is no active actiVIty benchmark for this kit.")
        (self.kit / "STOP").touch()
        self.status.set("Stopping after the current run")

    def custom_job(self, operation):
        self.available()
        self.save()
        if operation == "run" and importlib.util.find_spec("psutil") is None:
            install = "Install Collector Support.cmd" if core.WINDOWS else "python3 -m pip install -r requirements-linux.txt"
            raise ValueError(f"Install the collector dependencies with {install}.")
        logs = self.kit / "studio-logs"
        logs.mkdir(exist_ok=True)
        log_path = logs / f"{datetime.now():%Y-%m-%d_%H%M%S_%f}-{operation}.log"
        project = dict(self.project)
        runner = core.bundled_runner(self.state)
        label = "Custom build" if operation == "build" else "Custom benchmark"
        def worker():
            try:
                with log_path.open("wb", buffering=0) as log:
                    core.custom_operation(project, runner, operation, log)
            except Exception as error:
                self.messages.put((False, str(error)))
            else:
                self.messages.put((True, f"{label} finished"))
        thread = threading.Thread(target=worker, daemon=True)
        self.job = (thread, label, self.kit)
        self.status.set(f"{label} running")
        self.sync_motion()
        thread.start()

    def poll(self):
        self.poll_timer = None
        try:
            self.poll_updates()
            self.poll_visibility()
            self.poll_app_update()
            if not self.job:
                return
            proc, label, kit = self.job
            build_action = bool(self.build_job)
            if isinstance(proc, subprocess.Popen):
                code = proc.poll()
                if code is None:
                    return
                if code:
                    status = f"{label} exited with code {code}"
                else:
                    status = "Benchmark stopped" if (kit / "STOP").exists() else "Benchmark finished"
                export_project, self.activity_zip_project = self.activity_zip_project, None
                if export_project and not code:
                    self.start_zip_copy(export_project, status)
                    if status == "Benchmark finished" and kit == self.kit and self.page == "Workspace":
                        self.show("Results")
                    return
            else:
                try:
                    success, status = self.messages.get_nowait()
                except queue.Empty:
                    if build_action and self.page == "Builds" and self.kit == kit:
                        lines = self.log_excerpt(self.build_log).splitlines()
                        self.build_status.configure(text=(lines[-1][:100] if lines else label))
                    return
                if not success:
                    if isinstance(status, BuildFailure):
                        self.last_failed_build_log = (kit, status.log)
                        self.show_build_failure(label, status)
                    else:
                        detail = "\n".join(status.splitlines()[-12:])
                        messagebox.showerror(label, detail, parent=self)
                    status = label + " failed"
            self.job = None
            self.build_job = ""
            self.batch_cancel = None
            if self.queue_visible_btn and self.queue_visible_btn.winfo_exists():
                self.queue_visible_btn.configure(text="Queue visible")
            self.status.set(status)
            if kit == self.kit:
                if self.page == "Builds" and self.activity:
                    self.render_build_rows()
                    if build_action and success:
                        self.scan_updates()
                elif self.page == "Workspace" and label in {"Benchmark", "Custom benchmark"} and status.endswith("finished"):
                    self.show("Results")
                elif self.page in {"Builds", "Results", "Workspace"}:
                    self.show(self.page)
        finally:
            self.sync_motion()
            self.poll_timer = self.after(350, self.poll)

    def open_zip_folder(self):
        self.save()
        folder = core.zip_output_folder(self.project)
        if folder:
            folder.mkdir(parents=True, exist_ok=True)
        elif self.activity:
            folder = self.kit / "zips"
        else:
            work = core.validate_paths(self.project, game_required=False, check_game=False)
            folder = work / "benchmark-results" / self.kit.name
        if not folder.is_dir():
            raise ValueError("The kit has not produced any ZIPs yet.")
        core.open_path(folder)

    def copy_current_zips(self):
        self.available()
        self.save()
        if not core.zip_output_folder(self.project):
            raise ValueError("Choose a custom ZIP output folder first.")
        self.start_zip_copy(dict(self.project))

    def start_zip_copy(self, project, benchmark_status=""):
        def worker():
            try:
                count = core.export_activity_zips(project)
            except (OSError, ValueError) as error:
                self.messages.put((False, str(error)))
            else:
                status = f"Copied {count} benchmark ZIPs" if count else "No completed ZIPs to copy"
                self.messages.put((True, f"{benchmark_status} · {status}" if benchmark_status else status))
        thread = threading.Thread(target=worker, daemon=True)
        self.job = (thread, "ZIP export", Path(project["root"]))
        self.status.set("Copying benchmark ZIPs")
        thread.start()

    def open_build_folder(self):
        self.save()
        path = Path(self.project["build_dir"])
        if not path.is_absolute() or not path.is_dir():
            raise ValueError("Choose an existing build destination first.")
        core.open_path(path)

    def open_log(self):
        if self.last_failed_build_log and self.last_failed_build_log[0] == self.kit:
            saved_log = self.last_failed_build_log[1]
            if saved_log.is_file():
                self.open_log_file(saved_log)
                return
        paths = list((self.kit / "studio-logs").glob("*.log"))
        if self.activity:
            paths.extend((self.kit / "results").glob("*.log"))
            if self.project["build_dir"]:
                paths.extend(path for path in (Path(self.project["build_dir"]) / "logs").glob("*.log*")
                             if path.is_file() and path.stat().st_size)
        if not paths:
            raise ValueError("No build or benchmark logs were found.")
        self.open_log_file(max(paths, key=lambda p: p.stat().st_mtime))

    @staticmethod
    def open_log_file(path):
        if not core.WINDOWS:
            core.open_path(path)
            return
        viewer = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "notepad.exe"
        subprocess.Popen([str(viewer), str(path)])

    def show_build_failure(self, label, failure):
        dialog = tk.Toplevel(self, bg=PANEL, padx=21, pady=17)
        dialog.title(f"{label} failed")
        dialog.transient(self)
        dialog.grab_set()
        self.label(dialog, "Build could not be completed", 16, TEXT, True).pack(anchor="w", pady=(0, 8))
        detail = self.label(dialog, failure.summary, color=MUTED)
        detail.configure(wraplength=480)
        detail.pack(anchor="w")
        actions = tk.Frame(dialog, bg=PANEL)
        actions.pack(fill="x", pady=(14, 0))
        if failure.log.is_file():
            self.button(actions, "Open full log", lambda: self.open_log_file(failure.log), True).pack(side="left")
        self.button(actions, "Close", dialog.destroy).pack(side="right")
        dialog.bind("<Escape>", lambda _: dialog.destroy())
        self.wait_window(dialog)

    def result_page(self):
        self.records = core.results(self.project)
        if self.records:
            latest = self.records[-1]
            summary = self.card(self.body, latest["label"])
            summary.pack(fill="x", pady=(0, 12))
            metrics_row = tk.Frame(summary, bg=PANEL)
            metrics_row.pack(fill="x")
            for index, (key, label, unit) in enumerate((
                    ("capture", "Average FPS · capture", " FPS"), ("game", "Average FPS · game", " FPS"),
                    ("p99", "P99 frame time", " ms"), ("ram", "Peak process memory", " MiB"))):
                metrics_row.grid_columnconfigure(index, weight=1, uniform="results")
                cell = tk.Frame(metrics_row, bg=PANEL)
                cell.grid(row=0, column=index, sticky="w", padx=(0, 12))
                value = latest[key]
                self.label(cell, f"{value:g}{unit}" if value is not None else "—", 18, BLUE, True).pack(anchor="w")
                self.label(cell, label, 9, MUTED).pack(anchor="w")
        controls = tk.Frame(self.body, bg=BG)
        controls.pack(fill="x", pady=(0, 9))
        self.scope = self.filter_control(controls, "All sessions", "scope", 17)
        options = [*core.METRICS, "Game FPS over time", "Process memory over time"]
        self.metric = ttk.Combobox(controls, state="readonly", width=28, values=options)
        self.metric.current(next((i for i, (key, _) in enumerate(core.METRICS.values())
                                  if any(r[key] is not None for r in self.records)), 0))
        self.metric.pack(side="left", padx=(0, 7))
        self.pass_filter = self.filter_control(controls, "All passes", "pass", 14)
        self.button(controls, "Import ZIP", self.import_result).pack(side="right")
        self.button(controls, "Export CSV", self.export_results).pack(side="right", padx=7)
        graph = self.card(self.body)
        graph.pack(fill="both", expand=True, pady=(0, 10))
        self.chart = tk.Canvas(graph, bg=PANEL, highlightthickness=0, height=220)
        self.chart.pack(fill="both", expand=True)
        rows = self.card(self.body, "Recorded passes")
        rows.pack(fill="x")
        self.result_rows = self.tree(rows, [("Run / pass", 185), ("Session", 110), ("Capture FPS", 79),
                                           ("Game FPS", 76), ("P99 ms", 63), ("RAM MiB", 71), ("Status", 103)],
                                     height=4, select="extended")
        for control in (self.scope, self.metric, self.pass_filter):
            control.bind("<<ComboboxSelected>>", self.update_results)
        self.result_rows.bind("<<TreeviewSelect>>", lambda _: self.draw())
        self.chart.bind("<Configure>", lambda _: self.draw())
        self.update_results()

    def filter_control(self, parent, label, key, width):
        widget = ttk.Combobox(parent, state="readonly", width=width,
                              values=[label, *dict.fromkeys(r[key] for r in self.records)])
        widget.current(0)
        widget.pack(side="left", padx=(0, 7))
        return widget

    def filtered(self, selected=False):
        data = [r for r in self.records if self.scope.get() in ("All sessions", r["scope"])
                and self.pass_filter.get() in ("All passes", r["pass"])]
        rows = self.result_rows.selection() if selected else ()
        return [data[int(i)] for i in rows if int(i) < len(data)] if rows else data

    def update_results(self, _event=None):
        existing = self.result_rows.get_children()
        if existing:
            self.result_rows.delete(*existing)
        for index, row in enumerate(self.filtered()):
            metrics = tuple("—" if row[key] is None else f"{row[key]:g}" for key in ("capture", "game", "p99", "ram"))
            self.result_rows.insert("", "end", iid=str(index), values=(row["label"], row["scope"], *metrics, row["status"]),
                                    tags=("odd" if index % 2 else "even",))
        self.draw()

    def draw(self):
        c = self.chart
        c.delete("all")
        width, height = c.winfo_width(), c.winfo_height()
        if width < 200 or height < 120:
            return
        if not self.records:
            size = (max(1, round(width * .76)), height)
            if getattr(c, "art_size", None) != size:
                c.art_size = size
                c.picture = self.art.photo("results", size, background=PANEL)
            c.create_image(width, height / 2, image=c.picture, anchor="e")
            c.create_text(18, height / 2 - 13, anchor="w", text="No benchmark results yet",
                          fill=TEXT, font=("Segoe UI", 15, "bold"))
            c.create_text(18, height / 2 + 15, anchor="w", text="Run a benchmark or import a result ZIP.",
                          fill=MUTED, font=("Segoe UI", 10))
            return
        metric = self.metric.get()
        timeline = metric not in core.METRICS
        key, unit = core.METRICS.get(metric, ("game_trace", "FPS") if metric.startswith("Game")
                                     else ("ram_trace", "MiB"))
        data = [(r["label"], r[key]) for r in self.filtered(selected=True)
                if r[key] is not None and (not timeline or r[key])]
        c.create_text(7, 10, anchor="nw", text=metric, fill=TEXT, font=("Segoe UI", 14, "bold"))
        if not data:
            c.create_text(width / 2, height / 2, text="No measurements for this metric in the selected runs.",
                          fill=MUTED, font=("Segoe UI", 11))
            return
        if timeline:
            self.draw_lines(data, unit, width, height)
        else:
            self.draw_bars(data, unit, width, height)

    def draw_bars(self, data, unit, width, height):
        c = self.chart
        count = max(1, (height - 46) // 24)
        maximum = max(value for _, value in data) or 1
        left, right = min(265, width * .40), width - 105
        for i, (label, value) in enumerate(data[:count]):
            y = 47 + 24 * i
            end = left + (right - left) * value / maximum
            c.create_text(7, y, text=label if len(label) < 37 else label[:33] + "…", anchor="w", fill=TEXT)
            c.create_rectangle(left, y - 6, right, y + 6, fill=LINE, outline="")
            if value:
                c.create_rectangle(left, y - 6, end, y + 6, fill=COLORS[i % len(COLORS)], outline="")
            c.create_text(end + 8, y, text=f"{value:g} {unit}", anchor="w", fill=MUTED)
        if len(data) > count:
            c.create_text(width - 7, 12, anchor="ne", fill=MUTED,
                          text=f"{count} of {len(data)} · Select rows to compare")

    def draw_lines(self, data, unit, width, height):
        c = self.chart
        shown = data[:len(COLORS)]
        left, right, top, bottom = 66, width - 30, 48, height - 50
        xmax = max(t for _, trace in shown for t, _ in trace) or 1
        ymax = max(v for _, trace in shown for _, v in trace) or 1
        for i in range(5):
            y = bottom - (bottom - top) * i / 4
            x = left + (right - left) * i / 4
            c.create_line(left, y, right, y, fill=LINE)
            c.create_text(left - 8, y, text=f"{ymax*i/4:.3g} {unit}", anchor="e", fill=MUTED)
            c.create_text(x, bottom + 13, text=f"{xmax*i/4:.3g}s", fill=MUTED)
        for i, (label, trace) in enumerate(shown):
            color = COLORS[i]
            coords = [(left + (right-left)*t/xmax, bottom - (bottom-top)*v/ymax) for t, v in trace]
            if len(coords) > 1:
                c.create_line(coords, fill=color, width=2)
            else:
                x, y = coords[0]
                c.create_oval(x-3, y-3, x+3, y+3, fill=color, outline="")
            position = left + i * (right - left) / len(shown)
            c.create_text(position, height - 12, text=label[:19], anchor="w", fill=color)
        if len(data) > len(shown):
            c.create_text(width - 7, 12, anchor="ne", fill=MUTED,
                          text=f"{len(shown)} of {len(data)} · Select rows to compare")

    def import_result(self):
        path = filedialog.askopenfilename(parent=self, filetypes=[("Benchmark result ZIP", "*.zip")])
        if path:
            if not core.zip_results(Path(path)):
                raise ValueError("No supported result summaries were found in this ZIP.")
            self.project["imports"] = list(dict.fromkeys([*self.project.get("imports", []), path]))
            self.show("Results")

    def export_results(self):
        records = self.filtered(selected=True)
        if not records:
            raise ValueError("There are no results to export.")
        path = filedialog.asksaveasfilename(parent=self, defaultextension=".csv", initialfile="benchmark-results.csv",
                                           filetypes=[("CSV", "*.csv")])
        if not path:
            return
        keys = ("label", "scope", "pass", "capture", "game", "p99", "ram", "status")
        def spreadsheet_safe(value):
            if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
                return "'" + value
            return value
        with open(path, "w", newline="", encoding="utf-8-sig") as file:
            writer = csv.writer(file)
            writer.writerow(("Run", "Session", "Pass", "Capture average FPS", "Game average FPS",
                             "P99 frame time (ms)", "Peak process RAM (MiB)", "Status"))
            writer.writerows([spreadsheet_safe(record[key]) for key in keys] for record in records)
        self.status.set("Results exported")


class AddSourceDialog(tk.Toplevel):
    """Modal dialog for adding a Git/release source or importing from an optional review list API."""

    def __init__(self, studio, focus_review=False, review_api=None):
        assert studio is not None
        super().__init__(studio, bg=BG, padx=20, pady=16)
        self.studio = studio
        self.title("Add source")
        self.geometry("760x600")
        self.minsize(640, 500)
        self.transient(studio)
        self.grab_set()
        self.queue = queue.Queue()
        self.repos = []
        self.fetching = False
        self.probing_gpu = False
        self.review_api_var = tk.StringVar(value=review_api or studio.state.get("review_api", ""))
        self.build_manual_card(focus_review)
        self.build_review_card(focus_review)
        if review_api:
            # The caller handed us a link the user explicitly pasted; load that list now.
            self.refresh_review()
        elif self.review_api_var.get().strip():
            self.review_status.configure(
                text="Saved review API URL — click Load to fetch the list.", fg=MUTED)
        else:
            self.review_status.configure(
                text="Optional: enter a review list API URL above and click Load.", fg=MUTED)

    def build_manual_card(self, focus_review):
        card = self.studio.card(self, "Add source to builds")
        card.pack(fill="x", pady=(0, 12))
        initial_url = "" if focus_review else (self.studio.project.get("source") or "")
        if core.is_activity_review_url(initial_url):
            initial_url = ""
        self.url_var = tk.StringVar(value=initial_url)
        self.ref_var = tk.StringVar(value="" if focus_review else (self.studio.project.get("ref") or ""))
        self.sha_var = tk.StringVar()
        self._entry_row(card, "Git or release URL", self.url_var)
        self._entry_row(card, "Tag or commit (optional)", self.ref_var)
        self._entry_row(card, "Expected SHA-256 (optional)", self.sha_var)
        footer = tk.Frame(card, bg=PANEL)
        footer.pack(fill="x", pady=(6, 0))
        self.studio.label(footer, "Paste a Git HTTPS URL, release link, or pick a repo under review below.",
                          9, MUTED).pack(side="left")
        self.studio.button(footer, "Add source", self.add_manual, True).pack(side="right")

    def _entry_row(self, parent, caption, var):
        row = tk.Frame(parent, bg=PANEL)
        row.pack(fill="x", pady=3)
        label = self.studio.label(row, caption, color=MUTED)
        label.configure(width=25)
        label.pack(side="left", padx=(0, 8))
        ttk.Entry(row, textvariable=var).pack(fill="x")

    def _build_review_toolbar(self, card, focus_review):
        bar = tk.Frame(card, bg=PANEL)
        bar.pack(fill="x", pady=(0, 8))
        self.filter_var = tk.StringVar()
        self.studio.label(bar, "Filter", 10, MUTED, True).pack(side="left", padx=(0, 6))
        filter_entry = ttk.Entry(bar, textvariable=self.filter_var, width=16)
        filter_entry.pack(side="left")
        self.studio.label(bar, "GPU", 10, MUTED, True).pack(side="left", padx=(10, 6))
        options = self.studio.gpu_filter_options()
        initial_gpu = self.studio.gpu_choice if self.studio.gpu_choice in options else options[0]
        self.gpu_var = tk.StringVar(value=initial_gpu)
        gpu_box = ttk.Combobox(bar, textvariable=self.gpu_var, values=options, state="readonly", width=16)
        gpu_box.pack(side="left")
        gpu_box.bind("<<ComboboxSelected>>", lambda _: self.render_review())
        self.studio.button(bar, "Refresh", self.refresh_review).pack(side="right", padx=6)
        self.detect_btn = self.studio.button(bar, "Detect GPUs", self.start_gpu_probe)
        self.detect_btn.pack(side="right")
        if focus_review:
            filter_entry.focus_set()

    def build_review_card(self, focus_review):
        card = self.studio.card(self, "Review list (optional)")
        card.pack(fill="both", expand=True)
        source_row = tk.Frame(card, bg=PANEL)
        source_row.pack(fill="x", pady=(0, 8))
        self.studio.label(source_row, "Review API URL", 10, MUTED, True).pack(side="left", padx=(0, 6))
        ttk.Entry(source_row, textvariable=self.review_api_var).pack(side="left", fill="x", expand=True)
        self.studio.button(source_row, "Load", self.refresh_review).pack(side="left", padx=(6, 0))
        self._build_review_toolbar(card, focus_review)
        self.review_status = self.studio.label(card, "", 9, MUTED)
        self.review_status.pack(anchor="w", pady=(0, 6))
        self.review_tree = self.studio.tree(
            card, [("#", 42), ("Repository", 230), ("GPU", 95), ("Opened", 125), ("Status", 95)],
            height=9, select="extended",
        )
        self.review_tree.bind("<Double-1>", lambda _: self.studio.safely(self.add_selected))
        self.filter_var.trace_add("write", lambda *_: self.render_review())
        actions = tk.Frame(card, bg=PANEL)
        actions.pack(fill="x", pady=(8, 0))
        self.studio.button(actions, "Add selected to builds", self.add_selected, True).pack(side="left")
        self.studio.button(actions, "Add all visible", self.add_all_visible).pack(side="left", padx=7)
        self.studio.button(actions, "Open on GitHub ↗", self.open_selected_github).pack(side="left")
        self.studio.button(actions, "Close", self.destroy).pack(side="right")

    def add_manual(self):
        url = self.url_var.get().strip()
        if core.is_activity_review_url(url) or url.rstrip("/") == core.ACTIVITY_REVIEW_API:
            self.url_var.set("")
            self.review_api_var.set(core.ACTIVITY_REVIEW_API)
            self.refresh_review()
            return
        slug = core.add_catalog_source(
            self.studio.project, url, self.ref_var.get(), expected_sha=self.sha_var.get(),
        )
        self._finish_add(slug)

    def _finish_add(self, slug, status_text=None, queue_slugs=None):
        self.studio.save()
        self.studio.find_build = slug
        self.studio.status.set(status_text or f"Source added · {slug}")
        self.destroy()
        self.studio.show("Builds")
        if queue_slugs:
            self.studio.queue_added_builds(queue_slugs)

    def refresh_review(self):
        if self.fetching:
            return
        try:
            api_url = core.validate_review_api_url(self.review_api_var.get())
        except ValueError as error:
            self.review_status.configure(text=str(error), fg=DANGER)
            return
        self.review_api_var.set(api_url)
        self.studio.state["review_api"] = api_url
        self.fetching = True
        self.review_status.configure(text="Loading the review list…", fg=MUTED)

        def worker():
            try:
                self.queue.put(("review", True, core.fetch_activity_review(api_url=api_url)))
            except Exception as error:
                self.queue.put(("review", False, str(error)))

        threading.Thread(target=worker, daemon=True).start()
        self.after(100, self.poll_review)

    def start_gpu_probe(self):
        if self.probing_gpu or self.fetching:
            return
        targets = [item for item in self.repos[:core.MAX_GPU_PROBE_REPOS] if item.get("gpu", "?") == "?"]
        if not targets:
            self.review_status.configure(text="All loaded review repos already have GPU labels.", fg=MUTED)
            return
        self.probing_gpu = True
        self.detect_btn.configure(state="disabled")
        self.review_status.configure(text=f"Probing READMEs for GPU support (0/{len(targets)})…", fg=BLUE)

        def worker():
            total = len(targets)
            for idx, item in enumerate(targets, start=1):
                detected = core.probe_github_readme_gpu(item["owner"], item["repo"])
                self.queue.put(("gpu", idx, total, item["url"], detected))
            self.queue.put(("gpu_done", total))

        threading.Thread(target=worker, daemon=True).start()
        self.after(100, self.poll_review)

    def _handle_review_msg(self, msg):
        kind = msg[0]
        if kind == "review":
            _, ok, payload = msg
            self.fetching = False
            if ok:
                self.repos = payload.get("repos", [])
                synced = (payload.get("synced_at") or "").replace("T", " ").replace("Z", " UTC")
                note = f"{len(self.repos)} repos in review"
                self.review_status.configure(text=f"{note} · synced {synced}" if synced else note, fg=MUTED)
                self.render_review()
            else:
                self.review_status.configure(text=payload, fg=DANGER)
        elif kind == "gpu":
            _, idx, total, url, detected = msg
            for item in self.repos[:core.MAX_REVIEW_REPOS]:
                if item["url"] == url:
                    item["gpu"] = detected
                    break
            self.review_status.configure(text=f"Probing READMEs for GPU support ({idx}/{total})…", fg=BLUE)
            self.render_review()
        elif kind == "gpu_done":
            self.probing_gpu = False
            self.detect_btn.configure(state="normal")
            self.review_status.configure(text=f"GPU probe finished for {msg[1]} repos.", fg="#83dbc5")
            self.render_review()

    def poll_review(self):
        if not self.winfo_exists():
            return
        for _ in range(MAX_QUEUE_BATCH):
            try:
                msg = self.queue.get_nowait()
            except queue.Empty:
                break
            self._handle_review_msg(msg)
        if self.fetching or self.probing_gpu:
            self.after(100, self.poll_review)

    def _catalog_urls(self):
        urls = set()
        for row in core.catalog(self.studio.kit):
            urls.add(row[2].rstrip("/").removesuffix(".git").casefold())
        return urls

    def render_review(self):
        existing = self.review_tree.get_children()
        if existing:
            self.review_tree.delete(*existing)
        query = self.filter_var.get().casefold().strip()
        vendor, include_unknown = self.studio.parse_gpu_filter(self.gpu_var.get())
        urls = self._catalog_urls()
        row_idx = 0
        for item in self.repos[:core.MAX_REVIEW_REPOS]:
            gpu = item.get("gpu", "?")
            if query and query not in item["name"].casefold() and query not in gpu.casefold():
                continue
            if not core.gpu_matches_filter(gpu, vendor, include_unknown):
                continue
            status = "In catalog" if item["url"].casefold() in urls else "Available"
            pos = "" if item.get("position") is None else str(item["position"])
            opened = item.get("opened_at", "")[:16].replace("T", " ")
            tag = "odd" if row_idx % 2 else "even"
            self.review_tree.insert("", "end", iid=item["url"],
                                    values=(pos, item["name"], gpu, opened, status), tags=(tag,))
            row_idx += 1

    def add_selected(self):
        selection = self.review_tree.selection()
        if not selection:
            raise ValueError("Select at least one repository from the review list.")
        by_url = {item["url"]: item for item in self.repos}
        last_slug = ""
        added_slugs = []
        for url in selection[:core.MAX_REVIEW_REPOS]:
            item = by_url.get(url)
            if item:
                last_slug = core.add_catalog_source(
                    self.studio.project, item["url"], display_name=item["repo"], gpu=item.get("gpu", "?"),
                )
                if last_slug not in added_slugs:
                    added_slugs.append(last_slug)
        if last_slug:
            self._finish_add(last_slug, queue_slugs=added_slugs)

    def add_all_visible(self):
        visible_urls = self.review_tree.get_children()
        if not visible_urls:
            raise ValueError("No visible repositories match the current filter.")
        by_url = {item["url"]: item for item in self.repos}
        added_slugs = []
        for url in visible_urls[:core.MAX_REVIEW_REPOS]:
            item = by_url.get(url)
            if item and item.get("gpu") != "Unavailable":
                slug = core.add_catalog_source(
                    self.studio.project, item["url"], display_name=item["repo"], gpu=item.get("gpu", "?"),
                )
                if slug not in added_slugs:
                    added_slugs.append(slug)
        self.studio.gpu_choice = self.gpu_var.get()
        self._finish_add("", status_text=f"Added {len(added_slugs)} review source(s)",
                         queue_slugs=added_slugs)

    def open_selected_github(self):
        selection = self.review_tree.selection()
        if not selection:
            raise ValueError("Select a repository to open on GitHub.")
        webbrowser.open(selection[0])


class IntegrityDialog(tk.Toplevel):
    """Modal dialog for SHA-256 verification, hash pinning, VirusTotal lookup, and Defender scans."""

    def __init__(self, studio):
        assert studio is not None
        super().__init__(studio, bg=BG, padx=20, pady=16)
        self.studio = studio
        self.title("SHA-256 & Malware Scan")
        self.geometry("900x620")
        self.minsize(740, 520)
        self.transient(studio)
        self.grab_set()
        self.queue = queue.Queue()
        self.records = []
        self.defender_results = {}
        self.scanning_sha = False
        self.scanning_defender = False
        self.meter_started = time.monotonic()
        self.build_ui()
        self.start_sha_scan()

    def build_ui(self):
        top = tk.Frame(self, bg=BG)
        top.pack(fill="x", pady=(0, 8))
        self.studio.label(top, "SHA-256 & Malware Scan", 17, TEXT, True).pack(side="left")
        self.summary_label = self.studio.label(top, "Scanning SHA-256 hashes…", 10, MUTED)
        self.summary_label.pack(side="right")
        self.meter = self.studio.make_meter(self)
        self.meter.pack(fill="x", pady=(0, 8))
        box = self.studio.card(self)
        box.pack(fill="both", expand=True)
        self.result_tree = self.studio.tree(
            box, [("Item", 220), ("Category", 95), ("SHA Status", 100),
                  ("SHA-256", 165), ("Defender", 110), ("Details", 175)],
            height=13, select="browse",
        )
        self.result_tree.tag_configure("ok", foreground="#83dbc5")
        self.result_tree.tag_configure("bad", foreground=DANGER)
        self.result_tree.tag_configure("warn", foreground="#e6ba87")
        self.result_tree.tag_configure("muted", foreground=MUTED)
        self.result_tree.bind("<<TreeviewSelect>>", lambda _: self.update_inspector())
        self.build_inspector(box)
        self.build_actions()

    def build_inspector(self, parent):
        info = tk.Frame(parent, bg=PANEL, pady=8)
        info.pack(fill="x")
        self.path_var = tk.StringVar()
        self.actual_var = tk.StringVar()
        self.expected_var = tk.StringVar()
        for caption, var in (("Path", self.path_var), ("Actual SHA-256", self.actual_var),
                             ("Expected SHA-256", self.expected_var)):
            row = tk.Frame(info, bg=PANEL)
            row.pack(fill="x", pady=2)
            lbl = self.studio.label(row, caption, 9, MUTED)
            lbl.configure(width=16)
            lbl.pack(side="left", padx=(0, 6))
            ttk.Entry(row, textvariable=var, state="readonly").pack(fill="x")

    def build_actions(self):
        bar = tk.Frame(self, bg=BG)
        bar.pack(fill="x", pady=(10, 0))
        self.rescan_btn = self.studio.button(bar, "Rescan SHA", self.start_sha_scan, True)
        self.rescan_btn.pack(side="left")
        self.studio.button(bar, "Pin selected SHA", self.pin_selected).pack(side="left", padx=6)
        self.studio.button(bar, "Set expected SHA…", self.set_expected).pack(side="left")
        self.studio.button(bar, "Copy SHA-256", self.copy_sha).pack(side="left", padx=6)
        self.studio.button(bar, "VirusTotal ↗", self.open_virustotal).pack(side="left")
        self.defender_btn = self.studio.button(bar, "Malware scan (Defender)", self.start_defender_scan)
        self.defender_btn.pack(side="right")

    def start_sha_scan(self):
        if self.scanning_sha or self.scanning_defender:
            return
        self.scanning_sha = True
        self.rescan_btn.configure(state="disabled")
        self.defender_btn.configure(state="disabled")
        self.summary_label.configure(text="Scanning SHA-256 hashes…", fg=MUTED)
        project = dict(self.studio.project)

        def worker():
            try:
                self.queue.put(("sha", True, core.verify_project_shas(project)))
            except Exception as error:
                self.queue.put(("sha", False, str(error)))

        threading.Thread(target=worker, daemon=True).start()
        self.after(60, self.poll_worker)

    def start_defender_scan(self):
        if self.scanning_sha or self.scanning_defender:
            return
        targets = []
        seen = set()
        for rec in self.records[:core.MAX_SCAN_ITEMS]:
            path = rec.get("path", "")
            if path and path not in seen and Path(path).is_file():
                seen.add(path)
                targets.append(path)
            if len(targets) >= core.MAX_DEFENDER_TARGETS:
                break
        if not targets:
            raise ValueError("No existing files found to scan with Windows Defender.")
        self.scanning_defender = True
        self.rescan_btn.configure(state="disabled")
        self.defender_btn.configure(state="disabled")
        self.summary_label.configure(text=f"Running Defender scan (0/{len(targets)})…", fg=BLUE)

        def worker():
            total = len(targets)
            for idx, path in enumerate(targets, start=1):
                res = core.scan_malware_defender(Path(path))
                self.queue.put(("defender_item", idx, total, res))
            self.queue.put(("defender_done", total, None, None))

        threading.Thread(target=worker, daemon=True).start()
        self.after(60, self.poll_worker)

    def poll_worker(self):
        if not self.winfo_exists():
            return
        if self.scanning_sha or self.scanning_defender:
            slide_meter(self.meter, time.monotonic() - self.meter_started)
        for _ in range(MAX_QUEUE_BATCH):
            try:
                msg = self.queue.get_nowait()
            except queue.Empty:
                break
            self._handle_message(msg)
        if self.scanning_sha or self.scanning_defender:
            self.after(60, self.poll_worker)

    def _handle_message(self, msg):
        kind = msg[0]
        if kind == "sha":
            _, ok, payload = msg
            self.scanning_sha = False
            self.rescan_btn.configure(state="normal")
            self.defender_btn.configure(state="normal")
            if ok:
                self.records = payload
                self.render_rows()
            else:
                self.summary_label.configure(text=payload, fg=DANGER)
        elif kind == "defender_item":
            _, idx, total, res = msg
            self.defender_results[res["path"]] = res
            self.summary_label.configure(text=f"Running Defender scan ({idx}/{total})…", fg=BLUE)
            self.render_rows()
        elif kind == "defender_done":
            self.scanning_defender = False
            self.rescan_btn.configure(state="normal")
            self.defender_btn.configure(state="normal")
            self.render_rows()

    def render_rows(self):
        selected = self.result_tree.selection()
        existing = self.result_tree.get_children()
        if existing:
            self.result_tree.delete(*existing)
        labels = {"verified": "Verified", "mismatch": "Mismatch", "modified": "Modified",
                  "unpinned": "Unpinned", "missing": "Missing"}
        tags = {"verified": "ok", "mismatch": "bad", "modified": "bad", "unpinned": "warn", "missing": "muted"}
        for idx, rec in enumerate(self.records[:core.MAX_SCAN_ITEMS]):
            dres = self.defender_results.get(rec.get("path", ""))
            d_label = dres["status"].capitalize() if dres else "—"
            tag = "bad" if dres and dres["status"] == "threat" else tags[rec["status"]]
            sha_short = rec["actual"][:16] + "…" if rec["actual"] else "—"
            self.result_tree.insert(
                "", "end", iid=str(idx),
                values=(rec["name"], rec["category"], labels[rec["status"]], sha_short, d_label, rec["detail"]),
                tags=(tag,),
            )
        if selected and selected[0] in self.result_tree.get_children():
            self.result_tree.selection_set(selected[0])
        self._update_summary()
        self.update_inspector()

    def _update_summary(self):
        counts = {s: 0 for s in core.SHA_STATUSES}
        for rec in self.records[:core.MAX_SCAN_ITEMS]:
            counts[rec["status"]] += 1
        bad = counts["mismatch"] + counts["modified"]
        threats = sum(1 for r in self.defender_results.values() if r["status"] == "threat")
        parts = [f"{counts['verified']} verified", f"{bad} mismatch", f"{counts['unpinned']} unpinned",
                 f"{counts['missing']} missing"]
        if self.defender_results:
            parts.append(f"{threats} threats" if threats else "Defender clean")
        color = DANGER if (bad or threats) else "#83dbc5" if counts["verified"] else MUTED
        self.summary_label.configure(text=" · ".join(parts), fg=color)

    def _selected_record(self):
        sel = self.result_tree.selection()
        if not sel:
            raise ValueError("Select an item first.")
        idx = int(sel[0])
        if idx < 0 or idx >= len(self.records):
            raise ValueError("Selected item is out of range.")
        return self.records[idx]

    def update_inspector(self):
        sel = self.result_tree.selection()
        if not sel:
            for var in (self.path_var, self.actual_var, self.expected_var):
                var.set("")
            return
        idx = int(sel[0])
        if 0 <= idx < len(self.records):
            rec = self.records[idx]
            self.path_var.set(rec.get("path", ""))
            self.actual_var.set(rec.get("actual", ""))
            self.expected_var.set(rec.get("expected", ""))

    def pin_selected(self):
        rec = self._selected_record()
        actual = core.normalize_sha256(rec.get("actual", ""))
        if not actual:
            raise ValueError("Selected item has no computed SHA-256 to pin.")
        self.studio.project.setdefault("expected_sha256", {})[rec["key"]] = actual
        self.studio.save()
        self.start_sha_scan()

    def set_expected(self):
        rec = self._selected_record()
        entered = simpledialog.askstring(
            "Set expected SHA-256",
            f"Enter expected 64-character SHA-256 for {rec['name']} (leave blank to clear):",
            initialvalue=rec.get("expected", ""),
            parent=self,
        )
        if entered is None:
            return
        normalized = core.normalize_sha256(entered)
        pins = self.studio.project.setdefault("expected_sha256", {})
        if normalized:
            pins[rec["key"]] = normalized
        else:
            pins.pop(rec["key"], None)
        self.studio.save()
        self.start_sha_scan()

    def copy_sha(self):
        rec = self._selected_record()
        actual = rec.get("actual", "")
        if not actual:
            raise ValueError("Selected item has no computed SHA-256.")
        self.clipboard_clear()
        self.clipboard_append(actual)
        self.summary_label.configure(text=f"Copied SHA-256 for {rec['name']}", fg=BLUE)

    def open_virustotal(self):
        rec = self._selected_record()
        webbrowser.open(core.virustotal_hash_url(rec.get("actual", "")))


def collect(runner, config, log_path):
    # UniversalFAIRkit expects normal CLI arguments and writable console streams.
    from contextlib import redirect_stderr, redirect_stdout
    import traceback

    sys.argv = [runner, "--config", config]
    if core.PLATFORM == "linux" and getattr(sys, "frozen", False):
        original_env = core.native_environment()
        for name in ("LD_LIBRARY_PATH", "LD_LIBRARY_PATH_ORIG"):
            if name in original_env:
                os.environ[name] = original_env[name]
            else:
                os.environ.pop(name, None)
    with open(log_path, "a", encoding="utf-8", buffering=1) as log:
        with redirect_stdout(log), redirect_stderr(log):
            try:
                runpy.run_path(runner, run_name="__main__")
            except SystemExit as exit_request:
                if isinstance(exit_request.code, str):
                    print(exit_request.code, file=sys.stderr)
                    return 1
                return exit_request.code or 0
            except Exception:
                traceback.print_exc()
                return 1
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "--collect":
        raise SystemExit(collect(*sys.argv[2:]))
    try:
        Studio().mainloop()
    except (OSError, ValueError, zipfile.BadZipFile) as error:
        messagebox.showerror("Benchmark Studio", str(error))
        raise SystemExit(1)
