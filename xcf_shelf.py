"""
xcf_shelf.py — X-Com Files / OpenXcom Extended save shelf manager.

Manages exactly two save fields:
  * hiddenPurchaseItems  (map of ITEM_ID -> true)   -- hides from Purchase/Hire screen
  * autoSales            (sequence of ITEM_ID)      -- auto-sells on mission recovery

Design notes
------------
The save is NEVER round-tripped through a YAML dumper. OpenXcom writes with
yaml-cpp and uses flow-style maps (`time: {second: 40,...}`), specific key
ordering, and float formatting that PyYAML will not reproduce. YAML is used
only to *read* inventory for display; writes are surgical text replacements of
the two top-level blocks, leaving every other byte identical.

Requires: PyYAML, textual
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
import tempfile
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml
from rich.text import Text
from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, Footer, Header, Input, Label, Static


# --------------------------------------------------------------------------
# Save file I/O
# --------------------------------------------------------------------------

class SaveError(RuntimeError):
    pass


def read_save_text(path: Path) -> str:
    """Read strictly. A decode error means we do NOT understand the file, and
    writing it back would silently corrupt it -- so we refuse rather than
    substituting replacement characters."""
    raw = path.read_bytes()
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SaveError(
            f"{path.name} is not valid UTF-8 (byte offset {exc.start}). "
            "Refusing to edit a file we cannot round-trip byte-for-byte."
        ) from exc


def detect_eol(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


# Matches a top-level block: the key line, plus any following indented lines.
# [ \t]* rather than \s* -- \s matches newlines and will happily swallow the
# next line when the block shape changes.
def block_pattern(key: str) -> re.Pattern[str]:
    return re.compile(
        rf"(?m)^{re.escape(key)}:[ \t]*(?:\{{\}}|\[\])?[ \t]*\r?\n"
        rf"(?:^[ \t]+[^\r\n]*\r?\n)*"
    )


def parse_hidden(text: str) -> set[str]:
    m = block_pattern("hiddenPurchaseItems").search(text)
    if not m:
        return set()
    return {
        mm.group(1)
        for mm in re.finditer(r"(?m)^[ \t]+([A-Za-z0-9_]+):[ \t]*true[ \t]*$", m.group(0))
    }


def parse_auto_sales(text: str) -> set[str]:
    m = block_pattern("autoSales").search(text)
    if not m:
        return set()
    return {
        mm.group(1)
        for mm in re.finditer(r"(?m)^[ \t]+-[ \t]*['\"]?([A-Za-z0-9_]+)['\"]?[ \t]*$", m.group(0))
    }


def render_hidden(items: set[str], eol: str) -> str:
    if not items:
        return f"hiddenPurchaseItems: {{}}{eol}"
    lines = ["hiddenPurchaseItems:"] + [f"  {i}: true" for i in sorted(items)]
    return eol.join(lines) + eol


def render_auto_sales(items: set[str], eol: str) -> str:
    if not items:
        return f"autoSales: []{eol}"
    lines = ["autoSales:"] + [f"  - {i}" for i in sorted(items)]
    return eol.join(lines) + eol


def splice_block(text: str, key: str, new_block: str, anchors: list[str]) -> str:
    """Replace the block for `key`, or insert it before the first available
    anchor key if it is absent. Appending blindly to EOF is wrong here: both of
    our keys live in the second YAML document, and the tail of the file is the
    `options:` block."""
    m = block_pattern(key).search(text)
    if m:
        return text[: m.start()] + new_block + text[m.end():]

    for anchor in anchors:
        a = re.search(rf"(?m)^{re.escape(anchor)}:", text)
        if a:
            return text[: a.start()] + new_block + text[a.start():]

    raise SaveError(
        f"Could not find `{key}:` or any anchor {anchors} in the save. "
        "Refusing to guess an insertion point."
    )


def write_save(path: Path, hidden: set[str], auto_sales: set[str]) -> Path:
    """Backup, splice, atomic replace. Backups go to a sibling folder so
    OpenXcom's save browser never sees them."""
    text = read_save_text(path)
    eol = detect_eol(text)

    updated = splice_block(
        text,
        "hiddenPurchaseItems",
        render_hidden(hidden, eol),
        anchors=["customRuleCraftDeployments", "monthlyPurchaseLimitLog", "alienStrategy"],
    )
    updated = splice_block(
        updated,
        "autoSales",
        render_auto_sales(auto_sales, eol),
        anchors=["options"],
    )

    backup_dir = path.parent / "xcf_shelf_backups"
    backup_dir.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = backup_dir / f"{path.name}.{stamp}.bak"
    shutil.copy2(path, backup)

    # Atomic: write beside the target, fsync, then rename over it. A crash
    # mid-write can therefore never leave a half-written save.
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".xcf_shelf_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(updated)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise

    return backup


# --------------------------------------------------------------------------
# Inventory model
# --------------------------------------------------------------------------

@dataclass
class Item:
    item_id: str
    base_qty: int = 0
    craft_qty: int = 0
    transfer_qty: int = 0
    in_crafts: list[str] = field(default_factory=list)
    in_layouts: list[str] = field(default_factory=list)
    hidden: bool = False
    auto_sale: bool = False

    @property
    def family(self) -> str:
        """Group a weapon with its ammo for bulk operations. Purely a naming
        heuristic -- with no ruleset loaded we have no compatibleAmmo data."""
        return re.sub(
            r"_(CLIP|LARGE_CLIP|SMALL_CLIP|AMMO|SHELLS?|BOLTS?|DRUM|MAGAZINE|"
            r"BUCKSHOT|SLUG|ROCKET|QUIVER|BELT)$",
            "",
            self.item_id,
        )

    @property
    def total_qty(self) -> int:
        return self.base_qty + self.craft_qty + self.transfer_qty

    @property
    def blockers(self) -> list[str]:
        out = []
        if self.in_crafts:
            out.append("craft: " + ", ".join(sorted(set(self.in_crafts))))
        if self.in_layouts:
            names = sorted(set(self.in_layouts))
            shown = ", ".join(names[:3])
            if len(names) > 3:
                shown += f" +{len(names) - 3}"
            out.append("layout: " + shown)
        return out


def build_inventory(text: str) -> dict[str, Item]:
    docs = list(yaml.safe_load_all(text))
    game = next((d for d in docs if isinstance(d, dict) and "bases" in d), None)
    if game is None:
        raise SaveError("No `bases:` block found -- is this an OpenXcom geoscape save?")

    items: dict[str, Item] = {}

    def get(item_id: str) -> Item:
        return items.setdefault(item_id, Item(item_id))

    for base in game.get("bases") or []:
        if not isinstance(base, dict):
            continue
        bname = base.get("name", "?")

        for k, v in (base.get("items") or {}).items():
            if isinstance(v, int):
                get(k).base_qty += v

        for craft in base.get("crafts") or []:
            if not isinstance(craft, dict):
                continue
            label = f"{craft.get('type', '?').removeprefix('STR_').title()}-{craft.get('id', '?')} @ {bname}"
            for k, v in (craft.get("items") or {}).items():
                if isinstance(v, int):
                    it = get(k)
                    it.craft_qty += v
                    it.in_crafts.append(label)

        # Saved soldier layouts reference items resolved from the craft hold at
        # launch. If the item is gone the entry silently no-ops, so these are
        # the ones you want to unequip by hand.
        for soldier in base.get("soldiers") or []:
            if not isinstance(soldier, dict):
                continue
            sname = soldier.get("name", "?")
            for entry in soldier.get("equipmentLayout") or []:
                if not isinstance(entry, dict):
                    continue
                refs = [entry.get("itemType"), entry.get("ammoItem")]
                refs += entry.get("ammoItemSlots") or []
                for ref in refs:
                    if isinstance(ref, str) and ref.startswith("STR_"):
                        get(ref).in_layouts.append(sname)

        for tr in base.get("transfers") or []:
            if isinstance(tr, dict) and isinstance(tr.get("itemId"), str):
                if tr["itemId"].startswith("STR_"):
                    get(tr["itemId"]).transfer_qty += tr.get("itemQty", 1)

    # Include already-flagged items even at zero stock, so nothing becomes
    # un-unflaggable just because you sold the last one.
    hidden = parse_hidden(text)
    auto = parse_auto_sales(text)
    for item_id in hidden | auto:
        get(item_id)
    for item_id, it in items.items():
        it.hidden = item_id in hidden
        it.auto_sale = item_id in auto

    return items


# --------------------------------------------------------------------------
# UI
# --------------------------------------------------------------------------

class ConfirmSave(ModalScreen[bool]):
    def __init__(self, summary: str) -> None:
        super().__init__()
        self.summary = summary

    def compose(self) -> ComposeResult:
        yield Vertical(
            Label(self.summary),
            Label("\nMake sure OpenXcom is closed or at the main menu.\n"
                  "A running game holds the save in memory and will overwrite this."),
            Button("Write save", id="yes", variant="success"),
            Button("Cancel", id="no"),
            id="confirm-box",
        )

    @on(Button.Pressed)
    def pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "yes")


class WorklistScreen(ModalScreen[None]):
    """Everything newly flagged that is still physically loaded somewhere --
    i.e. your manual unequip/sell to-do list."""

    BINDINGS = [Binding("escape,q", "dismiss", "Close")]

    def __init__(self, lines: list[str]) -> None:
        super().__init__()
        self.lines = lines

    def compose(self) -> ComposeResult:
        body = "\n".join(self.lines) if self.lines else "Nothing flagged is currently loaded anywhere."
        yield Vertical(
            Label("Manual worklist — unequip / sell these in game"),
            Static(body, id="worklist-body"),
            Label("\n[esc] close"),
            id="worklist-box",
        )

    def action_dismiss(self) -> None:
        self.dismiss(None)


class ShelfApp(App):
    TITLE = "XCF Shelf"

    CSS = """
    #filter { height: 3; border: tall $accent; }
    #table { height: 1fr; }
    #status { height: 2; padding: 0 1; background: $panel; }
    #confirm-box, #worklist-box {
        width: 80; height: auto; max-height: 80%;
        padding: 1 2; border: round $accent; background: $surface;
    }
    #confirm-box Button { margin-top: 1; width: 100%; }
    #worklist-body { height: auto; max-height: 30; overflow-y: auto; }
    """

    BINDINGS = [
        Binding("h", "toggle_hidden", "Hide"),
        Binding("a", "toggle_autosale", "AutoSell"),
        Binding("g", "toggle_both", "Both"),
        Binding("H", "family_hidden", "Hide family"),
        Binding("A", "family_autosale", "AutoSell family"),
        Binding("slash", "focus_filter", "Filter"),
        Binding("l", "worklist", "Worklist"),
        Binding("w", "write", "Write"),
        Binding("r", "reload", "Reload"),
        Binding("q", "quit", "Quit"),
    ]

    COLUMNS = ("Item", "Base", "Craft", "H", "AS", "Still loaded in")

    def __init__(self, save_path: Path) -> None:
        super().__init__()
        self.save_path = save_path
        self.items: dict[str, Item] = {}
        self.filter_text = ""
        self.dirty = False
        self.baseline: tuple[set[str], set[str]] = (set(), set())

    def compose(self) -> ComposeResult:
        yield Header()
        yield Input(placeholder="filter (substring, case-insensitive)", id="filter")
        yield DataTable(id="table", cursor_type="row", zebra_stripes=True)
        yield Static("", id="status")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#table", DataTable)
        for col in self.COLUMNS:
            table.add_column(col, key=col)
        self.load()
        table.focus()

    # -- data ------------------------------------------------------------

    def load(self) -> None:
        text = read_save_text(self.save_path)
        self.items = build_inventory(text)
        self.baseline = (
            {i for i, v in self.items.items() if v.hidden},
            {i for i, v in self.items.items() if v.auto_sale},
        )
        self.dirty = False
        self.refresh_table()

    def visible_items(self) -> list[Item]:
        needle = self.filter_text.upper()
        rows = [i for i in self.items.values() if needle in i.item_id.upper()]
        # Loaded-somewhere items first: those are the ones needing manual work.
        return sorted(rows, key=lambda i: (not i.blockers, i.item_id))

    def refresh_table(self, keep: str | None = None) -> None:
        table = self.query_one("#table", DataTable)
        if keep is None:
            sel = self.selected()
            keep = sel.item_id if sel else None

        table.clear()
        rows = self.visible_items()
        for it in rows:
            table.add_row(
                it.item_id.removeprefix("STR_"),
                str(it.base_qty) if it.base_qty else "",
                str(it.craft_qty) if it.craft_qty else "",
                Text("●", style="bold yellow") if it.hidden else "",
                Text("$", style="bold green") if it.auto_sale else "",
                Text("; ".join(it.blockers), style="dim"),
                key=it.item_id,
            )

        if keep:
            for idx, it in enumerate(rows):
                if it.item_id == keep:
                    table.move_cursor(row=idx)
                    break
        self.update_status()

    def update_status(self) -> None:
        h = sum(1 for i in self.items.values() if i.hidden)
        a = sum(1 for i in self.items.values() if i.auto_sale)
        pend = " [b yellow]UNSAVED[/]" if self.dirty else ""
        self.query_one("#status", Static).update(
            f"{len(self.items)} items · {h} hidden · {a} auto-sale · "
            f"showing {len(self.visible_items())}{pend}"
        )

    def selected(self) -> Item | None:
        table = self.query_one("#table", DataTable)
        if table.row_count == 0:
            return None
        try:
            key = table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
        except Exception:
            return None
        return self.items.get(str(key))

    # -- actions ---------------------------------------------------------

    def _apply(self, targets: list[Item], *, hide: bool | None, sell: bool | None) -> None:
        for it in targets:
            if hide is not None:
                it.hidden = hide
            if sell is not None:
                it.auto_sale = sell
        self.dirty = True
        self.refresh_table()

    def action_toggle_hidden(self) -> None:
        it = self.selected()
        if it:
            self._apply([it], hide=not it.hidden, sell=None)

    def action_toggle_autosale(self) -> None:
        it = self.selected()
        if it:
            self._apply([it], hide=None, sell=not it.auto_sale)

    def action_toggle_both(self) -> None:
        it = self.selected()
        if it:
            on = not (it.hidden and it.auto_sale)
            self._apply([it], hide=on, sell=on)

    def _family(self, it: Item) -> list[Item]:
        return [x for x in self.items.values() if x.family == it.family]

    def action_family_hidden(self) -> None:
        it = self.selected()
        if it:
            fam = self._family(it)
            self._apply(fam, hide=not it.hidden, sell=None)
            self.notify(f"{len(fam)} item(s) in family {it.family.removeprefix('STR_')}")

    def action_family_autosale(self) -> None:
        it = self.selected()
        if it:
            fam = self._family(it)
            self._apply(fam, hide=None, sell=not it.auto_sale)
            self.notify(f"{len(fam)} item(s) in family {it.family.removeprefix('STR_')}")

    def action_focus_filter(self) -> None:
        self.query_one("#filter", Input).focus()

    @on(Input.Changed, "#filter")
    def filter_changed(self, event: Input.Changed) -> None:
        self.filter_text = event.value
        self.refresh_table()

    @on(Input.Submitted, "#filter")
    def filter_submitted(self) -> None:
        self.query_one("#table", DataTable).focus()

    def action_worklist(self) -> None:
        lines: list[str] = []
        for it in sorted(self.items.values(), key=lambda x: x.item_id):
            if (it.hidden or it.auto_sale) and it.blockers:
                flags = "".join(["H" if it.hidden else "", "$" if it.auto_sale else ""])
                lines.append(f"[{flags:<2}] {it.item_id.removeprefix('STR_')}")
                for b in it.blockers:
                    lines.append(f"       {b}")
                if it.base_qty:
                    lines.append(f"       stores: {it.base_qty}")
        self.push_screen(WorklistScreen(lines))

    async def action_write(self) -> None:
        if not self.dirty:
            self.notify("No changes to write.")
            return

        hidden = {i for i, v in self.items.items() if v.hidden}
        auto = {i for i, v in self.items.items() if v.auto_sale}
        old_h, old_a = self.baseline

        summary = (
            f"hiddenPurchaseItems: {len(old_h)} -> {len(hidden)} "
            f"(+{len(hidden - old_h)} / -{len(old_h - hidden)})\n"
            f"autoSales: {len(old_a)} -> {len(auto)} "
            f"(+{len(auto - old_a)} / -{len(old_a - auto)})"
        )
        if not await self.push_screen_wait(ConfirmSave(summary)):
            return

        try:
            backup = write_save(self.save_path, hidden, auto)
        except SaveError as exc:
            self.notify(str(exc), severity="error", timeout=12)
            return

        self.baseline = (hidden, auto)
        self.dirty = False
        self.update_status()
        self.notify(f"Written. Backup: {backup.name}", timeout=6)

    def action_reload(self) -> None:
        if self.dirty:
            self.notify("Unsaved changes — write or quit first.", severity="warning")
            return
        self.load()
        self.notify("Reloaded from disk.")


# --------------------------------------------------------------------------

def default_save_dir() -> Path | None:
    for candidate in (
        Path.home() / "Documents" / "OpenXcom",
        Path.home() / "OpenXcom",
        Path.home() / ".local" / "share" / "openxcom",
    ):
        if candidate.exists():
            return candidate
    return None


def main() -> int:
    ap = argparse.ArgumentParser(description="Manage hiddenPurchaseItems and autoSales in an OpenXcom save.")
    ap.add_argument("save", nargs="?", type=Path, help="path to a .sav file")
    args = ap.parse_args()

    save = args.save
    if save is None:
        root = default_save_dir()
        hint = f"\nOpenXcom folder looks like: {root}" if root else ""
        print(f"Usage: xcf_shelf.py <path to Geoscape.sav>{hint}", file=sys.stderr)
        return 2
    if not save.is_file():
        print(f"Not a file: {save}", file=sys.stderr)
        return 2

    try:
        ShelfApp(save).run()
    except SaveError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
