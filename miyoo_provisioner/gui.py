"""Step-by-step tkinter wizard for miyoo-provisioner.

All real work goes through `wizard.execute_plan` (the same engine as the CLI). Long operations run in a
worker thread; results and log text come back through queues polled on the Tk main loop.
"""
from __future__ import annotations

import queue
import sys
import threading
import tkinter as tk
from collections import Counter
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, simpledialog, ttk

from rich.console import Console
from rich.text import Text

from . import __version__, backup as backup_mod, catalog, detect, roms, safety
from .adapters import BACKUP_CATEGORIES, PLATFORM_CODES, OSMode, get_adapter
from .engine import Cancelled
from .fsops import human
from .wizard import (
    BACKUP_CATEGORY_HELP, COLLISION_CHOICES, PLATFORM_NAMES, WizardState, execute_plan,
)

WRAP = 760
BRAND = "#2b5797"


# --------------------------------------------------------------------------- helpers
class _QueueWriter:
    def __init__(self, q: queue.Queue) -> None:
        self.q = q
        self.encoding = "utf-8"

    def write(self, s: str) -> int:
        if s:
            self.q.put(s)
        return len(s)

    def flush(self) -> None:
        pass

    def isatty(self) -> bool:
        return False


class LogView(ttk.Frame):
    """Read-only log pane fed by a thread-safe queue (a rich Console writes into it)."""

    def __init__(self, parent: tk.Misc, height: int = 14) -> None:
        super().__init__(parent)
        self.text = scrolledtext.ScrolledText(self, height=height, wrap="word", state="disabled", font=("Consolas", 9) if sys.platform == "win32" else ("DejaVu Sans Mono", 9))
        self.text.pack(fill="both", expand=True)
        self.text.tag_configure("err", foreground="#b00020")
        self.q: queue.Queue = queue.Queue()
        self._poll()

    def console(self) -> Console:
        return Console(file=_QueueWriter(self.q), force_terminal=False, no_color=True, width=100, highlight=False, emoji=False)

    def clear(self) -> None:
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.configure(state="disabled")

    def write(self, s: str, tag: str | None = None) -> None:
        self.text.configure(state="normal")
        self.text.insert("end", s, tag)
        self.text.see("end")
        self.text.configure(state="disabled")

    def _poll(self) -> None:
        try:
            chunks = []
            while True:
                chunks.append(self.q.get_nowait())
        except queue.Empty:
            pass
        if chunks:
            self.write("".join(chunks))
        self.after(80, self._poll)


def plain(markup: str) -> str:
    return Text.from_markup(markup).plain


class Page(ttk.Frame):
    title = ""
    subtitle = ""
    next_label = "Next >"

    def __init__(self, parent: tk.Misc, app: "App") -> None:
        super().__init__(parent)
        self.app = app
        self.s: WizardState = app.s
        self.build()

    def applicable(self) -> bool:
        return True

    def build(self) -> None: ...

    def on_show(self) -> None: ...

    def validate(self) -> str | None:
        return None

    def note(self, text: str, **kw) -> ttk.Label:
        lbl = ttk.Label(self, text=text, wraplength=WRAP, justify="left", **kw)
        lbl.pack(anchor="w", pady=(0, 8))
        return lbl


def browse_dir(var: tk.StringVar, title: str) -> None:
    d = filedialog.askdirectory(title=title, initialdir=var.get() or None)
    if d:
        var.set(str(Path(d)))


# --------------------------------------------------------------------------- pages
class WelcomePage(Page):
    title = "Welcome"
    subtitle = "This wizard sets up a Miyoo Mini / Mini Plus SD card."

    def build(self) -> None:
        self.note("It can back up your card, restore a backup, create platform folders, copy your ROMs over and install "
                  "homebrew ports - and it walks you through each choice.")
        box = ttk.LabelFrame(self, text="How it keeps your card safe", padding=10)
        box.pack(fill="x", pady=6)
        for line in (
            "Nothing on your card is ever deleted.",
            "Boot and firmware folders are protected and can never be overwritten.",
            "You can preview every change (a 'dry run') before anything is written.",
            "Existing files are only replaced if you choose a rule that allows it.",
        ):
            ttk.Label(box, text="•  " + line, wraplength=WRAP).pack(anchor="w", pady=1)
        self.note("\nTip: insert the SD card first. Make a backup (the next steps offer one) before changing a card you care about.")


class FirmwarePage(Page):
    title = "Which firmware is on this card?"
    subtitle = "Everything after this - folder names, backups, ports - depends on your answer."

    def build(self) -> None:
        self.var = tk.StringVar(value=self.s.os_mode.value if self.s.os_mode else "")
        for val, label, desc in (
            ("onionos", "OnionOS (custom firmware)", "Has a .tmp_update folder. Ports install under Roms/PORTS and show up in the PORTS menu."),
            ("stock", "Stock OS (Miyoo stock firmware) - experimental", "The firmware the device shipped with. Experimental: its folder layout is not verified on real hardware, and there is no built-in ports launcher. Always preview first."),
        ):
            ttk.Radiobutton(self, text=label, value=val, variable=self.var).pack(anchor="w", pady=(10, 0))
            ttk.Label(self, text=desc, wraplength=WRAP - 30, foreground="#555").pack(anchor="w", padx=24)

    def validate(self) -> str | None:
        if not self.var.get():
            return "Please choose OnionOS or Stock OS."
        self.s.os_mode = OSMode(self.var.get())
        return None


class CardPage(Page):
    title = "Choose the SD card"
    subtitle = "Pick a detected drive or browse to the card's root folder."

    def build(self) -> None:
        self.drives: list[detect.Drive] = []
        ttk.Label(self, text="Detected drives").pack(anchor="w")
        self.lb = tk.Listbox(self, height=5, exportselection=False)
        self.lb.pack(fill="x", pady=4)
        self.lb.bind("<<ListboxSelect>>", self._pick)
        row = ttk.Frame(self)
        row.pack(fill="x")
        ttk.Button(row, text="Refresh", command=self.refresh).pack(side="left")
        self.var = tk.StringVar()
        ttk.Label(self, text="SD card folder / drive").pack(anchor="w", pady=(12, 0))
        row = ttk.Frame(self)
        row.pack(fill="x", pady=4)
        ttk.Entry(row, textvariable=self.var).pack(side="left", fill="x", expand=True)
        ttk.Button(row, text="Browse...", command=lambda: browse_dir(self.var, "Select the SD card root")).pack(side="left", padx=(6, 0))
        self.status = ttk.Label(self, text="", wraplength=WRAP, justify="left")
        self.status.pack(anchor="w", pady=8)
        self.safe = ttk.Label(self, text="", wraplength=WRAP, justify="left")
        self.safe.pack(anchor="w", pady=(0, 8))
        self.override = tk.BooleanVar()
        self.chk = ttk.Checkbutton(self, text="I understand the mismatch - use this card anyway", variable=self.override)
        self.var.trace_add("write", lambda *_: self.check())

    def on_show(self) -> None:
        if self.s.target and not self.var.get():
            self.var.set(str(self.s.target))
        self.refresh()
        self.check()

    def refresh(self) -> None:
        self.lb.delete(0, "end")
        self.lb.insert("end", "Scanning...")
        self.app.run_bg(detect.list_candidate_drives, self._fill, lambda e: self._fill([]))

    def _fill(self, drives: list[detect.Drive]) -> None:
        self.drives = drives
        self.lb.delete(0, "end")
        for d in drives:
            self.lb.insert("end", f"{d.path}   {d.label}   {'(removable)' if d.removable else ''}   looks like: {detect.analyze(d.path).guess}")
        if not drives:
            self.lb.insert("end", "No SD card detected - insert it and press Refresh, or use Browse.")

    def _pick(self, _e=None) -> None:
        sel = self.lb.curselection()
        if sel and sel[0] < len(self.drives):
            self.var.set(str(self.drives[sel[0]].path))

    def conflict(self) -> bool:
        p = Path(self.var.get())
        return p.is_dir() and detect.analyze(p).guess not in ("unknown", self.s.os_mode.value)

    def check(self) -> None:
        raw = self.var.get().strip()
        self.chk.pack_forget()
        self.safe.configure(text="")
        if not raw:
            self.status.configure(text="", foreground="black")
            return
        p = Path(raw)
        if not p.is_dir():
            self.status.configure(text="That folder does not exist.", foreground="#b00020")
            return
        self.show_safety(p)
        adapter = get_adapter(self.s.os_mode)
        warns = detect.validate(p, adapter)
        if self.conflict():
            self.status.configure(text="Warning: " + " ".join(warns), foreground="#b00020")
            self.chk.pack(anchor="w")
        elif warns:
            self.status.configure(text="Note: " + " ".join(warns) + " That is fine for a blank or freshly formatted card.", foreground="#9a6700")
        else:
            self.status.configure(text=f"✓ This looks like an {adapter.label} card.", foreground="#1a7f37")

    def show_safety(self, p: Path) -> None:
        """Always-visible microSD safeguard readout for the chosen drive."""
        c = safety.check_target(p)
        lines = [f"Drive: {c.info.describe()}"]
        lines += [f"Check: {w}" for w in c.warnings]
        if c.hard or c.blocks:
            lines += [f"NOT SAFE TO WRITE: {r}" for r in c.hard + c.blocks]
        self.safe.configure(text="\n".join(lines), foreground="#b00020" if (c.hard or c.blocks) else "#444")

    def validate(self) -> str | None:
        p = Path(self.var.get().strip())
        if not self.var.get().strip() or not p.is_dir():
            return "Please choose the SD card folder."
        if self.conflict() and not self.override.get():
            return "The card looks like the other firmware. Go back and change the firmware, or tick the box to continue anyway."
        c = safety.check_target(p)
        self.s.confirm_drive = None
        if c.hard:
            return "This is your system/boot drive; the tool will never write to it. Choose your SD card."
        if c.blocks:
            typed = simpledialog.askstring(
                "This does not look like a microSD card",
                "\n".join(f"- {b}" for b in c.blocks) + f"\n\n{c.info.describe()}\n\nOnly continue if you are certain this is your Miyoo SD card.\n"
                f"Type {c.phrase} to confirm:",
                parent=self.app,
            )
            if (typed or "").strip().rstrip("\\/").lower() != c.phrase.strip().rstrip("\\/").lower():
                return "The drive was not confirmed, so it can't be used. Choose your SD card."
            self.s.confirm_drive = typed
        self.s.target = p
        return None


class TasksPage(Page):
    title = "What would you like to do?"
    subtitle = "Pick one or more. You'll configure each one next."

    ITEMS = (
        ("backup", "Back up the card", "Copy saves, BIOS, settings etc. to this PC (do this first!)"),
        ("restore", "Restore a backup", "Put a previous backup back onto the card"),
        ("platforms", "Set up platforms", "Create the ROM folders for the systems you want"),
        ("roms", "Copy my ROMs onto the card", "From folders on this PC, sorted into the right system folders"),
        ("ports", "Install homebrew ports", "Download games like Quake II or Undertale from the MiyooMini-Ports catalog"),
    )

    def build(self) -> None:
        self.vars = {}
        for key, label, desc in self.ITEMS:
            v = tk.BooleanVar(value=getattr(self.s, f"do_{key}"))
            self.vars[key] = v
            ttk.Checkbutton(self, text=label, variable=v).pack(anchor="w", pady=(8, 0))
            ttk.Label(self, text=desc, foreground="#555", wraplength=WRAP - 30).pack(anchor="w", padx=24)
        ttk.Separator(self).pack(fill="x", pady=14)
        self.auto = tk.BooleanVar(value=self.s.auto_backup)
        ttk.Checkbutton(self, text="Automatically back up Saves/ before changing the card (recommended)", variable=self.auto).pack(anchor="w")
        ttk.Label(self, text="Skipped for a blank card, or when your own backup already includes saves.", foreground="#555").pack(anchor="w", padx=24)

    def validate(self) -> str | None:
        if not any(v.get() for v in self.vars.values()):
            return "Choose at least one task."
        self.s.auto_backup = self.auto.get()
        for k, v in self.vars.items():
            setattr(self.s, f"do_{k}", v.get())
        return None


class BackupPage(Page):
    title = "Back up"
    subtitle = "Choose what to copy to this PC. A new timestamped snapshot is created each time."

    def applicable(self) -> bool:
        return self.s.do_backup

    def build(self) -> None:
        self.vars = {}
        for c in BACKUP_CATEGORIES:
            v = tk.BooleanVar(value=c in self.s.backup_categories)
            self.vars[c] = v
            ttk.Checkbutton(self, text=f"{c}  -  {BACKUP_CATEGORY_HELP[c]}", variable=v).pack(anchor="w", pady=2)
        row = ttk.Frame(self)
        row.pack(fill="x", pady=(14, 4))
        ttk.Label(row, text="Format:").pack(side="left")
        self.fmt = tk.StringVar(value=self.s.backup_format)
        ttk.Combobox(row, textvariable=self.fmt, values=["zip", "tar.zst", "dir"], state="readonly", width=10).pack(side="left", padx=6)
        ttk.Label(row, text="(zip / tar.zst = one compressed file, dir = plain folder copy)", foreground="#555").pack(side="left")
        ttk.Label(self, text="Save backups in:").pack(anchor="w", pady=(10, 0))
        row = ttk.Frame(self)
        row.pack(fill="x")
        self.dest = tk.StringVar(value=str(self.s.backup_dest))
        ttk.Entry(row, textvariable=self.dest).pack(side="left", fill="x", expand=True)
        ttk.Button(row, text="Browse...", command=lambda: browse_dir(self.dest, "Backup folder")).pack(side="left", padx=(6, 0))
        self.note("\nTip: to back up only certain systems or emulators, use the command line (--platforms / --emus) or a profile.")

    def validate(self) -> str | None:
        cats = [c for c in BACKUP_CATEGORIES if self.vars[c].get()]
        if not cats:
            return "Tick at least one thing to back up."
        if not self.dest.get().strip():
            return "Choose where to save the backup."
        self.s.backup_categories, self.s.backup_format, self.s.backup_dest = cats, self.fmt.get(), Path(self.dest.get().strip())
        return None


class RestorePage(Page):
    title = "Restore a backup"
    subtitle = "Choose a snapshot made by this tool (a backup folder, .zip or .tar.zst)."

    def applicable(self) -> bool:
        return self.s.do_restore

    def build(self) -> None:
        row = ttk.Frame(self)
        row.pack(fill="x")
        self.path = tk.StringVar(value=str(self.s.restore_path or ""))
        ttk.Entry(row, textvariable=self.path).pack(side="left", fill="x", expand=True)
        ttk.Button(row, text="Backup folder...", command=lambda: browse_dir(self.path, "Snapshot folder")).pack(side="left", padx=(6, 0))
        ttk.Button(row, text="Backup file...", command=self._file).pack(side="left", padx=(6, 0))
        self.info = ttk.Label(self, text="", wraplength=WRAP, justify="left")
        self.info.pack(anchor="w", pady=10)
        self.catbox = ttk.LabelFrame(self, text="Restore which parts?", padding=8)
        self.catvars: dict[str, tk.BooleanVar] = {}
        self.force = tk.BooleanVar()
        self.forcechk = ttk.Checkbutton(self, text="Restore anyway even though the firmware differs", variable=self.force)
        self.manifest: dict | None = None
        self.path.trace_add("write", lambda *_: self.load())

    def _file(self) -> None:
        f = filedialog.askopenfilename(title="Backup file", filetypes=[("Backups", "*.zip *.tar.zst"), ("All files", "*.*")])
        if f:
            self.path.set(f)

    def on_show(self) -> None:
        self.load()

    def load(self) -> None:
        self.manifest = None
        self.catbox.pack_forget()
        self.forcechk.pack_forget()
        raw = self.path.get().strip()
        if not raw:
            self.info.configure(text="")
            return
        try:
            m = backup_mod.read_manifest(Path(raw))
        except Exception as e:  # unreadable / not a snapshot
            self.info.configure(text=f"Not a usable backup: {e}", foreground="#b00020")
            return
        self.manifest = m
        mismatch = m["os_mode"] != self.s.os_mode.value
        self.info.configure(
            text=f"Backup from {m['created']} on {get_adapter(m['os_mode']).label}: {m['files']} files, {human(m['bytes'])}."
                 + (f"\nThis card is set to {self.s.adapter.label}; the backup is from a different firmware." if mismatch else ""),
            foreground="#b00020" if mismatch else "#1a7f37",
        )
        for w in self.catbox.winfo_children():
            w.destroy()
        self.catvars = {}
        for c in m["categories"]:
            self.catvars[c] = tk.BooleanVar(value=True)
            ttk.Checkbutton(self.catbox, text=f"{c}  -  {BACKUP_CATEGORY_HELP.get(c, '')}", variable=self.catvars[c]).pack(anchor="w")
        self.catbox.pack(fill="x")
        if mismatch:
            self.forcechk.pack(anchor="w", pady=6)

    def validate(self) -> str | None:
        if not self.manifest:
            return "Choose a valid backup first."
        if self.manifest["os_mode"] != self.s.os_mode.value and not self.force.get():
            return "That backup is from a different firmware. Tick the box to restore anyway."
        cats = [c for c, v in self.catvars.items() if v.get()]
        if not cats:
            return "Select at least one part to restore."
        self.s.restore_path, self.s.restore_categories, self.s.restore_force = Path(self.path.get().strip()), cats, self.force.get()
        return None


class PlatformsPage(Page):
    title = "Platforms"
    subtitle = "Folders are created for the systems you tick. Existing folders are left alone."

    def applicable(self) -> bool:
        return self.s.do_platforms

    def build(self) -> None:
        self.vars: dict[str, tk.BooleanVar] = {}
        self.frame = ttk.Frame(self)
        self.frame.pack(fill="x")

    def on_show(self) -> None:
        for w in self.frame.winfo_children():
            w.destroy()
        a = self.s.adapter
        for c in PLATFORM_CODES:
            ok = a.supports(c)
            v = tk.BooleanVar(value=ok and c in self.s.platforms)
            self.vars[c] = v
            cb = ttk.Checkbutton(self.frame, text=f"{c}  -  {PLATFORM_NAMES[c]}" + ("" if ok else f"   (not supported on {a.label})"), variable=v)
            cb.pack(anchor="w", pady=1)
            if not ok:
                cb.state(["disabled"])
        self.note("\nThis creates Roms/<system> folders and tells you if an emulator folder is missing. It does not install emulators.")

    def validate(self) -> str | None:
        picked = [c for c, v in self.vars.items() if v.get() and self.s.adapter.supports(c)]
        if not picked:
            return "Tick at least one platform."
        self.s.platforms = picked
        return None


class RomsPage(Page):
    title = "Copy your ROMs"
    subtitle = "Add one or more folders on this PC. Sub-folders are matched to systems by name."

    def applicable(self) -> bool:
        return self.s.do_roms

    def build(self) -> None:
        self.lb = tk.Listbox(self, height=6, exportselection=False)
        self.lb.pack(fill="x")
        row = ttk.Frame(self)
        row.pack(fill="x", pady=4)
        ttk.Button(row, text="Add folder...", command=self.add).pack(side="left")
        ttk.Button(row, text="Remove selected", command=self.remove).pack(side="left", padx=6)
        self.scan: dict[Path, str] = {}
        self.note("Folder names like GBA, snes, Genesis, PlayStation, arcade are recognised automatically. Only ROM file types for "
                  "each system are copied; .DS_Store / Thumbs.db junk is ignored.")
        ttk.Label(self, text="If a file already exists on the card:").pack(anchor="w", pady=(8, 0))
        self.coll = tk.StringVar()
        cur = next((k for k, v in COLLISION_CHOICES.items() if v == self.s.collision), next(iter(COLLISION_CHOICES)))
        self.coll.set(cur)
        ttk.Combobox(self, textvariable=self.coll, values=list(COLLISION_CHOICES), state="readonly", width=48).pack(anchor="w", pady=4)

    def on_show(self) -> None:
        self.render()

    def render(self) -> None:
        self.lb.delete(0, "end")
        for p in self.s.rom_sources:
            self.lb.insert("end", f"{p}   -   {self.scan.get(p, 'scanning...')}")

    def add(self) -> None:
        d = filedialog.askdirectory(title="ROM folder")
        if not d:
            return
        p = Path(d)
        if p in self.s.rom_sources:
            return
        self.s.rom_sources.append(p)
        self.render()

        def work():
            found = roms.scan_source(p, roms.build_aliases())
            c = Counter(r.code for r in found)
            if not found:
                return p, "no ROMs recognised (check the sub-folder names)"
            return p, f"{len(found)} ROMs: " + ", ".join(f"{k} {v}" for k, v in sorted(c.items()))

        def done(res):
            self.scan[res[0]] = res[1]
            self.render()

        self.app.run_bg(work, done, lambda e: done((p, f"scan failed: {e}")))

    def remove(self) -> None:
        for i in reversed(self.lb.curselection()):
            self.s.rom_sources.pop(i)
        self.render()

    def validate(self) -> str | None:
        if not self.s.rom_sources:
            return "Add at least one ROM folder."
        self.s.collision = COLLISION_CHOICES[self.coll.get()]
        return None


class PortsPage(Page):
    title = "Homebrew ports"
    subtitle = "Click the first column (or press Space) to tick the ports you want."

    def applicable(self) -> bool:
        return self.s.do_ports

    def build(self) -> None:
        self.status = ttk.Label(self, text="")
        self.status.pack(anchor="w")
        bar = ttk.Frame(self)
        bar.pack(fill="x", pady=4)
        self.q = tk.StringVar()
        self.cat = tk.StringVar(value="all categories")
        self.free_only = tk.BooleanVar()
        ttk.Label(bar, text="Search:").pack(side="left")
        ttk.Entry(bar, textvariable=self.q, width=22).pack(side="left", padx=4)
        self.catbox = ttk.Combobox(bar, textvariable=self.cat, state="readonly", width=16, values=["all categories"])
        self.catbox.pack(side="left", padx=4)
        ttk.Checkbutton(bar, text="Only ports that need no game files", variable=self.free_only, command=self.refresh).pack(side="left", padx=8)
        self.count = ttk.Label(bar, text="")
        self.count.pack(side="right")
        self.q.trace_add("write", lambda *_: self.refresh())
        self.catbox.bind("<<ComboboxSelected>>", lambda _e: self.refresh())
        # Pin the game-files row and details to the bottom first so the expanding table can't squeeze them out.
        row = ttk.Frame(self)
        row.pack(side="bottom", fill="x")
        self.gdbtn = ttk.Button(row, text="Choose my game files folder...", command=self.pick_data)
        self.gdlbl = ttk.Label(row, text="")
        self.detail = tk.Label(self, text="Select a port to see its details.", wraplength=WRAP, justify="left", height=5, anchor="nw")
        self.detail.pack(side="bottom", anchor="w", pady=(6, 0), fill="x")
        cols = ("pick", "name", "cat", "status", "data")
        self.tree = ttk.Treeview(self, columns=cols, show="headings", height=9, selectmode="browse")
        for c, t, w in (("pick", "Install", 55), ("name", "Name", 190), ("cat", "Category", 130), ("status", "Status", 100), ("data", "Game files", 140)):
            self.tree.heading(c, text=t)
            self.tree.column(c, width=w, anchor="center" if c == "pick" else "w", stretch=c == "name")
        self.tree.pack(fill="both", expand=True)
        self.tree.bind("<ButtonRelease-1>", self._click)
        self.tree.bind("<space>", lambda _e: self._toggle(self.tree.focus()))
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self.details())

    def on_show(self) -> None:
        if self.s.catalog is None:
            self.status.configure(text="Loading the port catalog from GitHub...")
            self.app.run_bg(lambda: catalog.fetch_catalog(self.s.cache_dir), self._loaded, self._load_failed)
        else:
            self.refresh()

    def _loaded(self, res) -> None:
        plist, src = res
        self.s.catalog = plist
        self.status.configure(text=f"{len(plist)} ports available" + ("  (offline copy - could not reach GitHub)" if src == "cache" else ""))
        cats = sorted({c for p in plist for c in p.categories})
        self.catbox.configure(values=["all categories", *cats])
        self.refresh()

    def _load_failed(self, e: Exception) -> None:
        self.status.configure(text=f"Could not load the catalog: {e}", foreground="#b00020")

    def refresh(self) -> None:
        if self.s.catalog is None:
            return
        cat = None if self.cat.get() == "all categories" else self.cat.get()
        found = catalog.search(self.s.catalog, self.q.get(), cat, "free" if self.free_only.get() else None)
        self.tree.delete(*self.tree.get_children())
        for p in found:
            self.tree.insert("", "end", iid=p.name, values=(self._mark(p.name), p.name, ", ".join(p.categories), p.status, "your own" if p.requires_game_data else "none needed"))
        self.count.configure(text=f"{len(self.s.ports)} selected")

    def _mark(self, name: str) -> str:
        return "[x]" if name in self.s.ports else "[ ]"

    def _click(self, e) -> None:
        if self.tree.identify_region(e.x, e.y) == "cell" and self.tree.identify_column(e.x) == "#1":
            self._toggle(self.tree.identify_row(e.y))

    def _toggle(self, name: str) -> None:
        if not name:
            return
        if name in self.s.ports:
            self.s.ports.remove(name)
        else:
            self.s.ports.append(name)
        self.tree.set(name, "pick", self._mark(name))
        self.count.configure(text=f"{len(self.s.ports)} selected")
        self.details()

    def current(self) -> catalog.Port | None:
        name = self.tree.focus()
        return next((p for p in self.s.catalog or [] if p.name == name), None)

    def details(self) -> None:
        p = self.current()
        self.gdbtn.pack_forget()
        self.gdlbl.pack_forget()
        if not p:
            return
        txt = f"{p.name}: {p.notes or 'No notes.'}\nCompatibility: {p.os_note(self.s.os_mode)}\nSource: {p.upstream}"
        if p.install_hint:
            txt += f"\n{p.install_hint}."
        if p.requires_game_data:
            txt += "\nThis port needs game files you own (e.g. from your own copy of the game)."
        self.detail.configure(text=txt)
        if p.requires_game_data and p.name in self.s.ports:
            self.gdbtn.pack(side="left", pady=4)
            src = self.s.game_data.get(p.name)
            self.gdlbl.configure(text=f"  using: {src}" if src else "  (optional - or add the files to the card yourself afterwards)")
            self.gdlbl.pack(side="left")

    def pick_data(self) -> None:
        p = self.current()
        d = filedialog.askdirectory(title=f"Folder with your {p.name} game files") if p else ""
        if d:
            self.s.game_data[p.name] = Path(d)
            self.details()

    def validate(self) -> str | None:
        if self.s.catalog is None:
            return "The catalog hasn't loaded yet."
        if not self.s.ports:
            return "Tick at least one port (or go back and untick 'Install homebrew ports')."
        return None


class ReviewPage(Page):
    title = "Review"
    subtitle = "Check the plan, then preview it. Nothing has been written to the card yet."

    def build(self) -> None:
        self.summary = tk.Text(self, height=9, wrap="word", state="disabled", background="#f6f6f6", relief="flat", padx=8, pady=6)
        self.summary.pack(fill="x")
        row = ttk.Frame(self)
        row.pack(fill="x", pady=6)
        self.preview_btn = ttk.Button(row, text="Preview changes (dry run)", command=self.preview)
        self.preview_btn.pack(side="left")
        ttk.Button(row, text="Save as profile...", command=self.save).pack(side="left", padx=6)
        self.log = LogView(self, height=10)
        self.log.pack(fill="both", expand=True)

    def on_show(self) -> None:
        self.summary.configure(state="normal")
        self.summary.delete("1.0", "end")
        self.summary.insert("end", "\n".join(self.s.describe()))
        self.summary.configure(state="disabled")

    def preview(self) -> None:
        self.log.clear()
        self.preview_btn.state(["disabled"])
        console = self.log.console()
        self.app.set_busy(True)

        def done(rep):
            t = rep.executor.totals()
            self.log.write(f"\nPreview only - nothing was written. Would write {t['files']} files ({human(t['bytes'])}), "
                           f"create {t['mkdir']} folders, skip {t['skipped']}.\n")
            for n in rep.notes + rep.executor.warnings:
                self.log.write(plain(n) + "\n")
            self.finish()

        def failed(e):
            self.log.write(f"\nPreview failed: {e}\n", "err")
            self.finish()

        self.app.run_bg(lambda: execute_plan(self.s, True, console), done, failed)

    def finish(self) -> None:
        self.app.set_busy(False)
        self.preview_btn.state(["!disabled"])

    def save(self) -> None:
        from .profile import save_profile
        f = filedialog.asksaveasfilename(defaultextension=".yaml", initialfile="provision-profile.yaml", filetypes=[("YAML", "*.yaml")])
        if f:
            save_profile(self.s.to_profile(), Path(f))
            messagebox.showinfo("Saved", f"Profile saved. Reuse it from the command line:\nmiyoo-provisioner apply --profile \"{f}\" --target <SD card>")


class RunPage(Page):
    title = "Apply to the SD card"
    subtitle = "This writes to the card. Keep it inserted until it finishes."
    next_label = "Close"

    def build(self) -> None:
        row = ttk.Frame(self)
        row.pack(fill="x")
        self.go = ttk.Button(row, text="Apply to SD card", command=self.start)
        self.go.pack(side="left")
        self.cancel_btn = ttk.Button(row, text="Cancel", command=self.cancel, state="disabled")
        self.cancel_btn.pack(side="left", padx=6)
        self.bar = ttk.Progressbar(self, mode="indeterminate")
        self.bar.pack(fill="x", pady=6)
        self.log = LogView(self, height=16)
        self.log.pack(fill="both", expand=True)
        self.cancel_evt = threading.Event()

    def on_show(self) -> None:
        pass

    def start(self) -> None:
        if not messagebox.askyesno("Write to the SD card?", "\n".join(self.s.describe()) + "\n\nThis will change files on the card. Continue?", icon="warning"):
            return
        self.log.clear()
        self.cancel_evt.clear()
        self.go.state(["disabled"])
        self.cancel_btn.state(["!disabled"])
        self.bar.start(12)
        self.app.set_busy(True)
        console = self.log.console()
        self.app.run_bg(lambda: execute_plan(self.s, False, console, self.cancel_evt.is_set), self._done, self._failed)

    def cancel(self) -> None:
        self.cancel_evt.set()
        self.log.write("\nCancelling after the current step...\n")

    def _end(self) -> None:
        self.bar.stop()
        self.cancel_btn.state(["disabled"])
        self.app.set_busy(False)

    def _done(self, rep) -> None:
        self._end()
        t = rep.executor.totals()
        self.log.write(f"\n=== Finished ===\nWrote {t['files']} files ({human(t['bytes'])}), created {t['mkdir']} folders, skipped {t['skipped']}, "
                       f"refused {t['refused']} protected paths.\n")
        if rep.snapshot:
            self.log.write(f"Backup saved: {rep.snapshot}\n")
        if rep.auto_snapshot:
            self.log.write(f"Safety backup of Saves/ saved: {rep.auto_snapshot}\n")
        for n in rep.notes + rep.executor.warnings:
            self.log.write(plain(n) + "\n", "err" if "FAILED" in n else None)
        self.log.write("\nYou can safely eject the SD card now.\n")

    def _failed(self, e: Exception) -> None:
        self._end()
        if isinstance(e, Cancelled):
            self.log.write("\nCancelled. Files already copied were left in place; nothing was deleted.\n")
        else:
            self.log.write(f"\nStopped: {e}\n", "err")
        self.go.state(["!disabled"])


PAGES = [WelcomePage, FirmwarePage, CardPage, TasksPage, BackupPage, RestorePage, PlatformsPage, RomsPage, PortsPage, ReviewPage, RunPage]


# --------------------------------------------------------------------------- app
class App(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title(f"Miyoo Provisioner {__version__}")
        k = max(1.0, self.winfo_fpixels("1i") / 96)  # grow the window with the display scale
        self.geometry(f"{int(900 * k)}x{int(700 * k)}")
        self.minsize(int(820 * k), int(620 * k))
        try:
            ttk.Style(self).theme_use("vista" if sys.platform == "win32" else "clam")
        except tk.TclError:
            pass
        self.s = WizardState()
        self.results: queue.Queue = queue.Queue()
        self.busy = False

        head = tk.Frame(self, background=BRAND)
        head.pack(fill="x")
        self.h_title = tk.Label(head, text="", background=BRAND, foreground="white", font=("Segoe UI", 16, "bold"), anchor="w")
        self.h_title.pack(fill="x", padx=18, pady=(12, 0))
        self.h_sub = tk.Label(head, text="", background=BRAND, foreground="#dce6f5", anchor="w", font=("Segoe UI", 10))
        self.h_sub.pack(fill="x", padx=18, pady=(0, 6))
        self.h_step = tk.Label(head, text="", background=BRAND, foreground="#dce6f5", anchor="w", font=("Segoe UI", 9))
        self.h_step.pack(fill="x", padx=18, pady=(0, 10))

        foot = ttk.Frame(self, padding=10)
        foot.pack(side="bottom", fill="x")
        self.cancel_b = ttk.Button(foot, text="Quit", command=self.quit_app)
        self.cancel_b.pack(side="left")
        self.next_b = ttk.Button(foot, text="Next >", command=self.next)
        self.next_b.pack(side="right")
        self.back_b = ttk.Button(foot, text="< Back", command=self.back)
        self.back_b.pack(side="right", padx=6)

        self.body = ttk.Frame(self, padding=(18, 14))
        self.body.pack(fill="both", expand=True)
        self.pages: list[Page] = [cls(self.body, self) for cls in PAGES]
        self.idx = -1
        self.show(0)
        self.after(100, self._pump)
        self.protocol("WM_DELETE_WINDOW", self.quit_app)

    # ---- threading
    def run_bg(self, fn, done, on_error=None) -> None:
        def target():
            try:
                self.results.put((done, fn()))
            except Exception as e:  # delivered to the UI thread
                self.results.put((on_error or self._unhandled, e))
        threading.Thread(target=target, daemon=True).start()

    def _pump(self) -> None:
        try:
            while True:
                cb, arg = self.results.get_nowait()
                cb(arg)
        except queue.Empty:
            pass
        self.after(100, self._pump)

    def _unhandled(self, e: Exception) -> None:
        messagebox.showerror("Error", str(e))

    def set_busy(self, busy: bool) -> None:
        self.busy = busy
        st = ["disabled"] if busy else ["!disabled"]
        self.next_b.state(st)
        self.back_b.state(st)

    # ---- navigation
    def applicable(self) -> list[int]:
        return [i for i, p in enumerate(self.pages) if p.applicable()]

    def show(self, i: int) -> None:
        if 0 <= self.idx < len(self.pages):
            self.pages[self.idx].pack_forget()
        self.idx = i
        p = self.pages[i]
        p.pack(fill="both", expand=True)
        self.h_title.configure(text=p.title)
        self.h_sub.configure(text=p.subtitle)
        app = self.applicable()
        self.h_step.configure(text=f"Step {app.index(i) + 1 if i in app else '?'} of {len(app)}")
        self.next_b.configure(text=p.next_label)
        self.back_b.state(["disabled"] if i == 0 else ["!disabled"])
        p.on_show()

    def next(self) -> None:
        if self.busy:
            return
        p = self.pages[self.idx]
        if isinstance(p, RunPage):
            self.quit_app()
            return
        err = p.validate()
        if err:
            messagebox.showwarning("One more thing", err)
            return
        nxt = [i for i in self.applicable() if i > self.idx]
        if nxt:
            self.show(nxt[0])

    def back(self) -> None:
        if self.busy:
            return
        prev = [i for i in self.applicable() if i < self.idx]
        if prev:
            self.show(prev[-1])

    def quit_app(self) -> None:
        if self.busy and not messagebox.askyesno("Quit?", "An operation is still running. Quit anyway?"):
            return
        self.destroy()


def enable_hidpi() -> bool:
    """Opt in to per-process DPI awareness on Windows so text is not bitmap-scaled (blurry). No-op elsewhere."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(1)
        return True
    except Exception:  # old Windows, already set, or no shcore
        return False


def main() -> None:
    enable_hidpi()
    App().mainloop()


if __name__ == "__main__":
    main()
