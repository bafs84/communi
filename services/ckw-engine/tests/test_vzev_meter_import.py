"""Synthetic data only. Never commit portal downloads as fixtures."""
from __future__ import annotations

import json
from io import BytesIO
from zipfile import ZipFile

import pandas as pd
import pytest

from ckw_script.vzev_invoice_bundle import InvoiceSource, create_invoice_batch
from ckw_script.vzev_meter_import import preview_billing, review_meters


LOAD = "Energieverbrauch (kWh)"
RETURN = "Rücklieferung (kWh)"
GENERATION = "Produktion (kWh)"


def source(number, contract, column, clock, readings, reactive=None, extension="csv"):
    rows = [
        "Kunde: Muster", "Kundennummer: 777", "Adresse: Musterweg",
        f"Vertrag: {contract}", f"Zählpunkt: METER{number:06}", ";;",
        "Datum der Auswertung:31.12.2026", "Auswertungszeitraum:01.01.2026 - 31.12.2026",
        "Einheit:Viertelstunde", "",
        f"Zeitraum;{column}" + (";Blindenergie (kvar)" if reactive is not None else ""),
    ]
    for stamp, value in zip(clock, readings, strict=True):
        measurement = "-" if value is None else str(value)
        extra = "" if reactive is None else f";{reactive}"
        rows.append(f"{stamp:%d.%m.%Y %H:%M};{measurement}{extra}")
    total = sum(x for x in readings if x is not None)
    rows.append(f"Total;{total}" + (f";{reactive * len(clock)}" if reactive is not None else ""))
    return InvoiceSource("\n".join(rows).encode("utf-8-sig"), f"Messung ({number}).{extension}")


def batch(clock, *, missing=None, mismatch=None, check_error=False, flat=False):
    size = len(clock)
    loads = [1.0] * size
    if not flat:
        loads[0] = 2.0
    pv = [0.0 if t.hour != 12 else -2.5 for t in clock]
    grid = [max(value + generation, 0) for value, generation in zip(loads, pv)]
    export = [min(value + generation, 0) for value, generation in zip(loads, pv)]
    if missing is not None:
        loads[missing] = None
    if mismatch is not None:
        grid[mismatch] += 0.001
    return [
        source(1, "Werk", LOAD, clock, loads, 0.25),
        source(2, "vZEV Muster", LOAD, clock, grid, 0.25),
        source(3, "Produktion PVA", RETURN, clock, pv, extension="xlsx"),
        source(4, "vZEV Überschuss", GENERATION, clock, export),
        source(5, "Überschuss PVA", RETURN, clock, [0.0] * size if check_error else export),
    ]


def confirm(preview, *periods):
    return {
        "roles": {m["id"]: m["role"] for m in preview["meters"]},
        "confirmed": True, "periods": list(periods),
    }


def test_role_suggestions_exclude_extra_load_and_zero_meter_but_require_confirmation():
    clock = pd.date_range("2026-11-01", periods=8, freq="15min")
    files = batch(clock) + [
        source(6, "Boiler", LOAD, clock, [None] * 4 + [0.123000001] * 4),
        source(7, "Reserve", LOAD, clock, [0.0] * 8, 0.0),
    ]
    review = review_meters(files)
    response = review.preview()
    assert [m["role"] for m in response["meters"]] == [
        "consumer", "grid_import", "production", "grid_export", "export_check", "exclude", "exclude",
    ]
    assert "Abweichung" in response["meters"][5]["note"]
    assert "4 Viertelstunden verglichen" in response["meters"][5]["note"]
    assert "Nullwerte" in response["meters"][6]["note"]
    assert response["months"][0]["compared"] == 8
    assert not response["months"][0]["eligible"]
    assert "Kundennummer" not in json.dumps(response)
    with pytest.raises(ValueError, match="bestätigen"):
        review.selected(None)
    changed = confirm(response, "2026-11")
    changed["roles"][response["meters"][5]["id"]] = "consumer"
    assert preview_billing(files, changed)["months"][0]["mismatches"] == 4
    with pytest.raises(ValueError, match="unvollständig"):
        create_invoice_batch(csv_files=files, meter_import=changed, tariff_tier="gt_50000")


def test_month_selection_is_bound_to_file_contents_and_verified_again():
    clock = pd.date_range("2026-11-01", periods=30 * 96 + 1, freq="15min")
    files = batch(clock)
    preview = preview_billing(files)
    assert [p["eligible"] for p in preview["months"]] == [True, False]
    selection = confirm(preview, "2026-11")
    with pytest.raises(ValueError, match="Zuordnung passt nicht"):
        review_meters(batch(clock, mismatch=5), selection)
    review = review_meters(files, selection)
    for periods in ([], ["2026-11", "2026-11"], ["2026-12"], ["2026-11", "2026-12"], ["2031-11"]):
        with pytest.raises(ValueError):
            review.selected({**selection, "periods": periods})
    with pytest.raises(ValueError, match="bestätigen"):
        review.selected({**selection, "confirmed": "true"})
    with pytest.raises(ValueError, match="Tarifklasse"):
        create_invoice_batch(csv_files=files, meter_import=selection)
    with pytest.raises(ValueError, match="bestätigen"):
        create_invoice_batch(csv_files=files, tariff_tier="lt_50000")


def test_real_month_boundaries_multiple_invoices_and_audit_trail():
    clock = pd.date_range("2026-01-01", "2026-03-01", inclusive="left", freq="15min")
    files = batch(clock)
    # The auxiliary consumes 1 Wh every quarter. It belongs to the load side.
    files[0] = source(1, "Werk", LOAD, clock, [1.999] + [0.999] * (len(clock) - 1), 0.25)
    files.append(source(6, "Eigenbedarf PVA", LOAD, clock, [0.001000000047] * len(clock), extension="xlsx"))
    preview = preview_billing(files)
    assert preview["meters"][-1]["role"] == "auxiliary"
    assert all(month["eligible"] for month in preview["months"])
    selection = confirm(preview, "2026-02", "2026-01")
    # Stored projects can return the files in a different order.
    bundle = create_invoice_batch(csv_files=list(reversed(files)), meter_import=selection, tariff_tier="gt_50000")
    assert bundle.period_keys == ("202601", "202602")
    assert bundle.invoice_count == 4
    with ZipFile(BytesIO(bundle.content)) as archive:
        assert "_batch_index.json" in archive.namelist()
        jan = json.loads(archive.read("vzev-202601/_index.json"))
        assert jan["period_start"] == "2026-01-01 00:15:00"
        assert jan["period_end"] == "2026-02-01 00:00:00"
        assert jan["meter_import"]["confirmed"] is True
        assert jan["meter_import"]["month"]["totals"] == {
            "gridImport": 31 * 92 + 1, "gridExport": 31 * 4 * 1.5,
            "consumption": 31 * 96 + 1, "production": 31 * 4 * 2.5,
        }
        assert jan["feed_in_compensation"]["excess_pv_kwh"] == 31 * 4 * 1.5
        assert {item["participant"] for item in jan["invoices"]} == {"Werk", "Eigenbedarf PVA"}
        assert jan["selected_tariff_tier"] == "gt_50000"


@pytest.mark.parametrize("fault", ["missing", "mismatch", "check_error", "reactive"])
def test_incomplete_or_inconsistent_month_is_never_invoiced(fault):
    clock = pd.date_range("2026-11-01", periods=30 * 96, freq="15min")
    files = batch(clock, **({fault: 5} if fault != "reactive" else {}))
    if fault == "reactive":
        files[0] = source(1, "Werk", LOAD, clock, [2] + [1] * (len(clock) - 1), 0.5)
    review = review_meters(files)
    result = review.preview()
    month = result["months"][0]
    assert not month["eligible"] and month["errors"]
    if fault == "missing":
        assert month["compared"] == 2879
        assert month["firstProblem"] == "2026-11-01T01:15:00"
        assert "In 1 Viertelstunde fehlen Energiewerte." in month["errors"]
    if fault == "mismatch":
        assert month["mismatches"] == 1
        assert "in 1 Viertelstunde ab" in month["errors"][0]
    with pytest.raises(ValueError, match="unvollständig"):
        review.selected(confirm(result, "2026-11"))


def test_summer_and_winter_clocks_preserve_slots_and_flag_ambiguous_peaks():
    for start, end, count in [("2026-03-01", "2026-04-01", 2972), ("2026-10-01", "2026-11-01", 2980)]:
        actual = pd.date_range(start, end, inclusive="left", freq="15min", tz="Europe/Zurich").tz_localize(None)
        month = preview_billing(batch(actual))["months"][0]
        assert month["eligible"] and month["compared"] == count
    flat_clock = pd.date_range("2026-10-01", periods=31 * 96, freq="15min")
    month = preview_billing(batch(flat_clock))["months"][0]
    assert month["eligible"] and "Winterzeit" in month["warnings"][0]
    ambiguous = preview_billing(batch(flat_clock, flat=True))["months"][0]
    assert not ambiguous["eligible"] and "Leistungsspitze" in ambiguous["errors"][0]


def test_reject_mixed_duplicate_binary_invalid_and_incompatible_roles():
    clock = pd.date_range("2026-04-01", periods=4, freq="15min")
    files = batch(clock)
    legacy = InvoiceSource(b"Zaehlpunkt Webbezeichnung;vZEV Summe Bezug;", "old.csv")
    assert preview_billing([legacy])["format"] == "monthly"
    with pytest.raises(ValueError, match="getrennt"):
        preview_billing([*files, legacy])
    with pytest.raises(ValueError, match="Excel"):
        preview_billing([InvoiceSource(b"PK\x03\x04binary", "workbook.xlsx")])
    with pytest.raises(ValueError, match="bereits"):
        preview_billing([*files, files[0]])
    with pytest.raises(ValueError, match="Doppelte"):
        preview_billing(batch(clock.insert(1, clock[0])))
    with pytest.raises(ValueError, match="Total"):
        preview_billing([InvoiceSource(files[0].content.replace(b"Total;5.0;", b"Total;8.0;"), "bad.csv")])
    with pytest.raises(ValueError, match="Zahl"):
        preview_billing([InvoiceSource(files[0].content.replace(b";2.0;", b";NaN;"), "bad.csv")])
    response = preview_billing(files)
    selection = confirm(response, "2026-04")
    selection["roles"][response["meters"][0]["id"]] = "grid_export"
    with pytest.raises(ValueError, match="Messrichtung"):
        preview_billing(files, selection)
