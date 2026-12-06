"""Lock a queue job to the colours it was queued with (setting ``queue_force_color_match``).

Without it a job queued for one printer stores a filament override only for a
slot the user changed or ticked "Force color match". A slot left as sliced
then has nothing on the row that says which colour was meant, and the job goes
out on whatever spool of that type the mapping names: a job queued as red PETG
printed in black from the external spool, with only a colour-substitution note
afterwards.

With the setting on:

* every job is stored with one ``force_color_match`` override per filament its
  plate prints: the colour the user picked, else the file's own colour
  (``lock_colours``, on create and on edit);
* Start refuses a job whose printer has no spool of a forced type and colour
  loaded (``start_problems``), whatever "Print anyway" says;
* dispatch holds a job whose mapping sends a forced slot to a spool of another
  type or colour, or to no spool the printer reports (``dispatch_problems``),
  again whatever "Print anyway" says. Colour and type are compared the way the
  forced matcher compares them (``forced_colors_match``).
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.settings import Settings
from backend.app.utils.color_utils import forced_colors_match
from backend.app.utils.filament_types import canonical_filament_type

SETTING_KEY = "queue_force_color_match"
# Prefix of the waiting reason a held job carries, so the queue row says why.
HOLD_PREFIX = "Colour check: "


async def is_enabled(db: AsyncSession) -> bool:
    """Whether jobs are locked to their queued colours."""
    row = (await db.execute(select(Settings).where(Settings.key == SETTING_KEY))).scalar_one_or_none()
    return bool(row and str(row.value).lower() == "true")


def _slot(entry: Any) -> int | None:
    if not isinstance(entry, dict):
        return None
    slot = entry.get("slot_id")
    return slot if isinstance(slot, int) and not isinstance(slot, bool) and slot > 0 else None


def parse_overrides(raw: Any) -> list[dict]:
    """A row's ``filament_overrides`` (JSON text or a list) as a list of dicts."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return []
    if not isinstance(raw, list):
        return []
    return [o for o in raw if isinstance(o, dict)]


def lock_colours(requirements: list[dict] | None, overrides: list[dict] | None) -> list[dict] | None:
    """``overrides`` completed to one forced entry per printed filament.

    A slot the user overrode keeps its type and colour; a slot left as sliced
    gets the file's type and colour. Every entry is forced. The file's
    ``tray_info_idx`` is not copied: it names the slicer preset (generic or a
    brand line), and a forced entry with it would refuse a spool of exactly the
    queued type and colour from another line. A slot the file gives no colour
    is left alone, as there is no colour to hold it to. Overrides for slots the
    file does not list stay (forced), so a pick is never dropped here.
    """
    by_slot: dict[int, dict] = {}
    for o in overrides or []:
        slot = _slot(o)
        if slot is not None:
            by_slot[slot] = o
    locked: list[dict] = []
    seen: set[int] = set()
    for req in sorted(requirements or [], key=lambda r: _slot(r) or 0):
        slot = _slot(req)
        if slot is None or slot in seen:
            continue
        seen.add(slot)
        chosen = by_slot.get(slot)
        if chosen is not None:
            locked.append({**chosen, "force_color_match": True})
            continue
        if not req.get("type") or not req.get("color"):
            continue
        locked.append({"slot_id": slot, "type": req["type"], "color": req["color"], "force_color_match": True})
    for slot, o in sorted(by_slot.items()):
        if slot not in seen:
            locked.append({**o, "force_color_match": True})
    return locked or None


def forced_entries(raw_overrides: Any, printed_slots: set[int] | None = None) -> list[dict]:
    """The forced overrides of a row, only those its plate prints when that is known."""
    forced = [o for o in parse_overrides(raw_overrides) if o.get("force_color_match") and _slot(o) is not None]
    if printed_slots:
        forced = [o for o in forced if _slot(o) in printed_slots]
    return forced


def _describe(entry: dict) -> str:
    kind = (entry.get("type") or "filament").upper()
    name = entry.get("color_name")
    color = entry.get("color") or ""
    if name and color:
        return f"{kind} {name} ({color})"
    return f"{kind} {name or color}".strip()


def _tray_label(tray: dict) -> str:
    gid = tray.get("global_tray_id")
    if tray.get("is_external") or (isinstance(gid, int) and gid >= 254):
        return "the external spool"
    return f"AMS tray {gid}"


def _fits(wanted: dict, tray: dict) -> bool:
    if tray.get("color_known") is False:
        return False
    want_type = canonical_filament_type(wanted.get("type"))
    have_type = canonical_filament_type(tray.get("type"))
    if not want_type or not have_type or want_type != have_type:
        return False
    return forced_colors_match(wanted.get("color"), tray.get("color"))


def _loaded_text(loaded: list[dict]) -> str:
    if not loaded:
        return "the printer reports no loaded filament"
    return "loaded: " + ", ".join(f"{_tray_label(t)} {_describe(t)}" for t in loaded)


def start_problems(forced: list[dict], loaded: list[dict]) -> list[str]:
    """Forced filaments no loaded spool of the printer fits, each with what is loaded instead."""
    missing = [o for o in forced if not any(_fits(o, t) for t in loaded)]
    if not missing:
        return []
    return [f"slot {_slot(o)} needs {_describe(o)}, {_loaded_text(loaded)}" for o in missing]


def dispatch_problems(forced: list[dict], mapping: list | None, loaded: list[dict]) -> list[str]:
    """Forced slots the job's mapping does not send to a spool of that type and colour."""
    by_tray = {t.get("global_tray_id"): t for t in loaded}
    problems: list[str] = []
    for o in forced:
        slot = _slot(o)
        tray_id = mapping[slot - 1] if isinstance(mapping, list) and slot is not None and slot <= len(mapping) else None
        tray = by_tray.get(tray_id) if isinstance(tray_id, int) and tray_id >= 0 else None
        if tray is None:
            problems.append(
                f"slot {slot} needs {_describe(o)}, but no loaded spool is mapped to it ({_loaded_text(loaded)})"
            )
        elif not _fits(o, tray):
            problems.append(f"slot {slot} needs {_describe(o)}, but {_tray_label(tray)} holds {_describe(tray)}")
    return problems
