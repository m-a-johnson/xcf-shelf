# xcf-shelf

A terminal UI for shelving clutter in [OpenXcom Extended](https://openxcom.org/) saves — built for
[The X-Com Files](https://openxcom.mod.io/x-com-files), where a mid-game base can accumulate 250+
distinct item types and the purchase screen becomes unusable.

It edits exactly two fields in your save:

| Field | Effect in game |
| --- | --- |
| `hiddenPurchaseItems` | Moves the item out of the main Purchase/Hire list into the "Hidden" category |
| `autoSales` | Auto-sells the item on mission recovery, so it never comes back |

Everything else in the save is left byte-for-byte identical.

## What it does not do

It does not remove items from base stores, craft holds, or soldier loadouts. OXCE has no field for
hiding items from the craft equipment or battlescape inventory screens — that was
[requested in 2024](https://openxcom.org/forum/index.php?topic=11949.0) and the answer was "why not
just sell them?"

So the workflow is: flag items here, then sell and unequip them in game. The tool's job is to make
that a short, exact worklist instead of a hunt. Press `l` and it tells you which craft and which
soldiers still hold each flagged item.

## Install

Requires Python 3.10+.

```powershell
git clone https://github.com/m-a-johnson/xcf-shelf.git
cd xcf-shelf
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

On Linux/macOS substitute `python3 -m venv .venv` and `source .venv/bin/activate`.

## Use

```powershell
python xcf_shelf.py "$env:USERPROFILE\Documents\OpenXcom\user\<slot>\Geoscape.sav"
```

**Close OpenXcom first.** A running game holds the save in memory and will overwrite your edits the
next time it autosaves.

| Key | Action |
| --- | --- |
| `h` | Toggle hidden |
| `a` | Toggle auto-sell |
| `g` | Toggle both |
| `H` / `A` | Same, applied to the whole weapon + ammo family |
| `/` | Filter |
| `l` | Worklist — what's flagged but still loaded somewhere |
| `w` | Write to save |
| `r` | Reload from disk |
| `q` | Quit |

## Safety

- Timestamped backups are written to `xcf_shelf_backups/` beside the save before every write.
- Writes are atomic — temp file, `fsync`, then `os.replace` — so an interrupted write cannot leave a
  truncated save.
- Saves are decoded as strict UTF-8. If a save does not decode cleanly the tool refuses to edit it
  rather than writing replacement characters back into your game state.
- Both edits are fully reversible in game: hidden items live under the "Hidden" category dropdown,
  and `autoSales` entries can be unflagged here at any time.

Tested against OXCE 8.6 / X-Com Files 4.0 saves.

## License

MIT
