"""Queue jobs locked to the colours they were queued with (setting queue_force_color_match).

The case: a job queued for the A1 mini as red PETG, filament left as sliced,
stored no override at all and started on the black external spool. With the
setting on, the job stores the colour and Start refuses the black spool, also
with "Print anyway".
"""

import zipfile
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient

from backend.app.services import queue_colour_lock

SETTINGS_URL = "/api/v1/settings/"
RED = "#F2754E"

SLICE_INFO = f"""<?xml version="1.0" encoding="UTF-8"?>
<config>
    <plate>
        <metadata key="index" value="1"/>
        <filament id="1" used_g="50.0" type="PETG" color="{RED}"/>
    </plate>
</config>
"""

BLACK_EXTERNAL = {
    "type": "PETG",
    "color": "#000000",
    "color_known": True,
    "tray_info_idx": "",
    "is_external": True,
    "global_tray_id": 254,
}
RED_EXTERNAL = {**BLACK_EXTERNAL, "color": RED}


@pytest.fixture
async def red_archive(db_session, tmp_path):
    from backend.app.models.archive import PrintArchive

    file_path = tmp_path / "msi_mount.gcode.3mf"
    with zipfile.ZipFile(file_path, "w") as zf:
        zf.writestr("Metadata/slice_info.config", SLICE_INFO)
        zf.writestr("Metadata/plate_1.gcode", "; plate 1")
    archive = PrintArchive(
        filename="msi_mount.gcode.3mf",
        print_name="MSI mount",
        file_path=str(file_path),
        file_size=file_path.stat().st_size,
        content_hash="colourlock0001",
        status="completed",
    )
    db_session.add(archive)
    await db_session.commit()
    await db_session.refresh(archive)
    return archive


@pytest.fixture
async def a1mini(db_session):
    from backend.app.models.printer import Printer

    printer = Printer(
        name="Colour Lock A1 mini",
        ip_address="192.168.1.211",
        serial_number="COLOURLOCK01",
        access_code="12345678",
        model="A1 mini",
    )
    db_session.add(printer)
    await db_session.commit()
    await db_session.refresh(printer)
    return printer


async def _lock(async_client: AsyncClient, on: bool) -> None:
    assert (await async_client.put(SETTINGS_URL, json={"queue_force_color_match": on})).status_code == 200


async def _queue(async_client: AsyncClient, archive, printer, **extra) -> dict:
    response = await async_client.post(
        "/api/v1/queue/",
        json={"printer_id": printer.id, "archive_id": archive.id, "manual_start": True, "ams_mapping": [254], **extra},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _loaded(trays):
    """Patch the scheduler's view of the printer: a status, and these trays loaded."""
    from backend.app.services.print_scheduler import scheduler

    return (
        patch("backend.app.services.print_scheduler.printer_manager.get_status", return_value=object()),
        patch.object(scheduler, "_build_loaded_filaments", return_value=trays),
    )


@pytest.mark.asyncio
@pytest.mark.integration
async def test_setting_defaults_off(async_client: AsyncClient):
    assert (await async_client.get(SETTINGS_URL)).json()["queue_force_color_match"] is False


@pytest.mark.asyncio
@pytest.mark.integration
async def test_off_stores_no_colour_for_a_slot_left_as_sliced(async_client: AsyncClient, red_archive, a1mini):
    """Upstream behaviour, the incident: nothing on the row says red."""
    item = await _queue(async_client, red_archive, a1mini)
    assert item["filament_overrides"] is None


@pytest.mark.asyncio
@pytest.mark.integration
async def test_on_stores_the_file_colour_forced(async_client: AsyncClient, red_archive, a1mini):
    await _lock(async_client, True)
    item = await _queue(async_client, red_archive, a1mini)
    assert item["filament_overrides"] == [{"slot_id": 1, "type": "PETG", "color": RED, "force_color_match": True}]


@pytest.mark.asyncio
@pytest.mark.integration
async def test_on_keeps_the_colour_picked_in_the_dialog(async_client: AsyncClient, red_archive, a1mini):
    await _lock(async_client, True)
    item = await _queue(
        async_client,
        red_archive,
        a1mini,
        filament_overrides=[{"slot_id": 1, "type": "PETG", "color": "#FFFFFF", "color_name": "White"}],
    )
    [entry] = item["filament_overrides"]
    assert (entry["color"], entry["color_name"], entry["force_color_match"]) == ("#FFFFFF", "White", True)


@pytest.mark.asyncio
@pytest.mark.integration
async def test_on_keeps_the_colour_in_cross_model_variants(async_client: AsyncClient, db_session, tmp_path, a1mini):
    """The `cad queue` shape: variants, each with its own overrides, made forced."""
    from sqlalchemy import select

    from backend.app.models.library import LibraryFile
    from backend.app.models.print_queue import PrintQueueVariant
    from backend.app.models.printer import Printer

    db_session.add(
        Printer(
            name="Colour Lock P2S",
            ip_address="192.168.1.212",
            serial_number="COLOURLOCK02",
            access_code="12345678",
            model="P2S",
        )
    )
    files = []
    for model in ("P2S", "A1 mini"):
        path = tmp_path / f"plate-{model.replace(' ', '')}.gcode.3mf"
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("Metadata/slice_info.config", SLICE_INFO)
            zf.writestr("Metadata/plate_1.gcode", "; plate 1")
        lib = LibraryFile(
            filename=path.name,
            file_path=str(path),
            file_type="gcode.3mf",
            file_size=path.stat().st_size,
            file_metadata={"sliced_for_model": model},
        )
        db_session.add(lib)
        files.append(lib)
    await db_session.commit()

    await _lock(async_client, True)
    response = await async_client.post(
        "/api/v1/queue/",
        json={
            "manual_start": True,
            "variants": [
                {"library_file_id": f.id, "filament_overrides": [{"slot_id": 1, "type": "PETG", "color": "#FF0000"}]}
                for f in files
            ],
        },
    )
    assert response.status_code == 200, response.text
    variants = (
        (
            await db_session.execute(
                select(PrintQueueVariant).where(PrintQueueVariant.queue_item_id == response.json()["id"])
            )
        )
        .scalars()
        .all()
    )
    assert len(variants) == 2
    for variant in variants:
        assert queue_colour_lock.parse_overrides(variant.filament_overrides) == [
            {"slot_id": 1, "type": "PETG", "color": "#FF0000", "force_color_match": True}
        ]


@pytest.mark.asyncio
@pytest.mark.integration
@pytest.mark.parametrize("print_anyway", [False, True])
async def test_start_refuses_another_colour(async_client: AsyncClient, red_archive, a1mini, print_anyway):
    await _lock(async_client, True)
    item = await _queue(async_client, red_archive, a1mini)
    status_patch, trays_patch = _loaded([BLACK_EXTERNAL])
    with status_patch, trays_patch:
        response = await async_client.post(
            f"/api/v1/queue/{item['id']}/start", params={"skip_filament_check": str(print_anyway).lower()}
        )
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "color_mismatch"
    assert RED in detail["message"] and "#000000" in detail["message"]


@pytest.mark.asyncio
@pytest.mark.integration
async def test_start_passes_with_the_queued_colour_loaded(async_client: AsyncClient, red_archive, a1mini):
    await _lock(async_client, True)
    item = await _queue(async_client, red_archive, a1mini)
    status_patch, trays_patch = _loaded([RED_EXTERNAL])
    with (
        status_patch,
        trays_patch,
        patch(
            "backend.app.services.print_scheduler.scheduler.missing_filament_for_start",
            AsyncMock(return_value=None),
        ),
        patch("backend.app.api.routes.print_queue.compute_deficit_for_queue_item", AsyncMock(return_value=[])),
    ):
        response = await async_client.post(f"/api/v1/queue/{item['id']}/start")
    assert response.status_code == 200, response.text
    assert response.json()["manual_start"] is False


@pytest.mark.asyncio
@pytest.mark.integration
async def test_dispatch_holds_a_job_mapped_to_another_colour(
    async_client: AsyncClient, db_session, red_archive, a1mini
):
    """The last gate, which "Print anyway" (skip_filament_check) does not pass."""
    from backend.app.models.print_queue import PrintQueueItem
    from backend.app.services.print_scheduler import scheduler

    await _lock(async_client, True)
    created = await _queue(async_client, red_archive, a1mini)
    item = await db_session.get(PrintQueueItem, created["id"])
    item.skip_filament_check = True
    item.manual_start = False
    await db_session.commit()

    status_patch, trays_patch = _loaded([BLACK_EXTERNAL])
    with status_patch, trays_patch:
        reason = await scheduler._colour_lock_violation(db_session, item)
        assert reason and "the external spool holds PETG #000000" in reason
        await scheduler._hold_for_colour_lock(db_session, item, reason)
    await db_session.refresh(item)
    assert item.manual_start is True
    assert item.waiting_reason.startswith(queue_colour_lock.HOLD_PREFIX)

    status_patch, trays_patch = _loaded([RED_EXTERNAL])
    with status_patch, trays_patch:
        assert await scheduler._colour_lock_violation(db_session, item) is None


def test_lock_colours_completes_and_forces():
    reqs = [
        {"slot_id": 2, "type": "PLA", "color": "#000000", "tray_info_idx": "GFA00"},
        {"slot_id": 1, "type": "PETG", "color": RED},
        {"slot_id": 3, "type": "PLA", "color": ""},
    ]
    locked = queue_colour_lock.lock_colours(reqs, [{"slot_id": 2, "type": "PLA", "color": "#FFFFFF"}])
    assert locked == [
        {"slot_id": 1, "type": "PETG", "color": RED, "force_color_match": True},
        {"slot_id": 2, "type": "PLA", "color": "#FFFFFF", "force_color_match": True},
    ]


def test_dispatch_problems_needs_a_mapped_spool():
    forced = [{"slot_id": 1, "type": "PETG", "color": RED, "force_color_match": True}]
    assert queue_colour_lock.dispatch_problems(forced, [254], [RED_EXTERNAL]) == []
    assert queue_colour_lock.dispatch_problems(forced, None, [RED_EXTERNAL])
    assert queue_colour_lock.dispatch_problems(forced, [254], [])
    assert queue_colour_lock.dispatch_problems(forced, [254], [{**RED_EXTERNAL, "type": "PLA"}])
