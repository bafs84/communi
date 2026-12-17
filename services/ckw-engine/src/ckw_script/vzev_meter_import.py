"""Reconcile CKW single-meter exports before using the monthly invoice engine."""
from __future__ import annotations

import csv
import hashlib
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

import numpy as np
import pandas as pd

from .ckw_csv import _parse_metadata_lines, parsed_metadata_normalized
from .vzev_feed_in import select_feed_in_tariff
from .vzev_invoice import MeterColumn, ParsedVzevCsv, _fold


@dataclass(frozen=True)
class InvoiceSource:
    content: bytes
    original_filename: str


@dataclass(eq=False)
class Meter:
    key: str
    filename: str
    code: str
    contract: str
    customer: str
    column: str
    data: pd.DataFrame
    role: str
    note: str = ""

    @property
    def choices(self) -> tuple[str, ...]:
        if self.column.startswith("Energieverbrauch"):
            return ("consumer", "auxiliary", "grid_import", "exclude")
        return ("production", "grid_export", "export_check", "exclude")


LOADS = ("consumer", "auxiliary")
OPTIONAL = ("exclude", "export_check")
EPSILON = 1e-8


def single_meter_batch(files: Sequence[InvoiceSource]) -> bool:
    """Look at content, including for CKW text files downloaded as .xlsx."""
    kinds = set()
    for source in files:
        if source.content.startswith((b"PK\x03\x04", b"\xd0\xcf\x11\xe0")):
            raise ValueError("Excel-Arbeitsmappen werden nicht unterstützt. Bitte den CKW-CSV-Export wählen.")
        prefix = source.content[:8192].decode("utf-8-sig", errors="replace")
        kinds.add(bool(re.search(r'(?im)^\s*"?Zeitraum"?\s*;', prefix)))
    if len(kinds) > 1:
        raise ValueError("Bitte Einzelzähler und bisherige vZEV-Monatsdateien getrennt verarbeiten.")
    return True in kinds


def _suggest(contract: str, column: str) -> str:
    name = _fold(contract).replace("ue", "u")
    community = bool(re.search(r"\bv?zev\b", name))
    excess = "uberschuss" in name or "rucklieferung" in name or "einspeisung" in name
    if column.startswith("Energieverbrauch"):
        if "eigenbedarf" in name:
            return "auxiliary"
        if community:
            return "grid_import"
        return "consumer"
    if community and (excess or column.startswith("Produktion")):
        return "grid_export"
    if excess:
        return "export_check"
    if "produktion" in name or column.startswith("Produktion"):
        return "production"
    return "unassigned"


def _slots(stamps: pd.DatetimeIndex) -> pd.MultiIndex:
    # An actual repeated Zurich winter-time hour has two distinct occurrences.
    return pd.MultiIndex.from_arrays([stamps, stamps.duplicated()])


def _number(raw: str) -> float:
    try:
        value = float(raw.strip().replace(",", "."))
    except ValueError:
        raise ValueError("Ungültige Zahl in den Messwerten oder im Total.") from None
    if not math.isfinite(value):
        raise ValueError("Ungültige Zahl in den Messwerten oder im Total.")
    return value


def _read_meter(source: InvoiceSource) -> Meter:
    try:
        text = source.content.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = source.content.decode("cp1252")
    lines = text.splitlines()
    metadata, header = _parse_metadata_lines(lines)
    fields = parsed_metadata_normalized(metadata)
    code = fields["zaehlpunkt"] or ""
    contract = fields["vertrag"] or ""
    if (not re.fullmatch(r"[a-zA-Z0-9_.-]{1,80}", code) or not contract
            or len(contract) > 180 or not contract.isprintable()):
        raise ValueError("Vertrag oder Zählpunkt fehlt oder ist ungültig.")
    if _fold(fields["einheit"] or "") != "viertelstunde":
        raise ValueError("Bitte den Export mit der Einheit Viertelstunde wählen.")
    reader = csv.reader(lines[header:], delimiter=";", strict=True)
    columns = [value.strip() for value in next(reader, [])]
    if (len(columns) not in (2, 3) or columns[0] != "Zeitraum"
            or columns[1] not in ("Energieverbrauch (kWh)", "Produktion (kWh)", "Rücklieferung (kWh)")
            or (len(columns) == 3 and columns[2] not in ("Blindenergie (kvar)", "Blindenergie (kvarh)"))):
        raise ValueError("Unbekannte Messspalten. Erwartet werden Zeitraum, kWh und optional Blindenergie.")
    rows = [row for row in reader if row]
    if not rows or any(len(row) != len(columns) for row in rows):
        raise ValueError("Die Messwerttabelle ist leer oder hat uneinheitliche Spalten.")
    totals = rows.pop() if rows[-1][0].strip().casefold() == "total" else None
    if not rows or len(rows) > 366 * 96 + 4:
        raise ValueError("Pro Zählpunkt bitte ein Kalenderjahr mit Viertelstundenwerten wählen.")
    try:
        stamps = pd.DatetimeIndex(pd.to_datetime(
            [row[0].strip() for row in rows], format="%d.%m.%Y %H:%M", errors="raise",
        ))
    except ValueError:
        raise ValueError("Ungültiger Zeitstempel. Erwartet wird TT.MM.JJJJ hh:mm.") from None
    if stamps.hasnans or stamps.year.nunique() != 1 or (stamps.minute % 15 != 0).any():
        raise ValueError("Die Messwerte müssen im Viertelstundenraster eines Kalenderjahrs liegen.")
    if not stamps.is_unique:
        repeats = stamps[stamps.duplicated()]
        clock = pd.date_range(f"{stamps[0].year}-10-01", periods=31 * 96 + 4,
                              freq="15min", tz="Europe/Zurich").tz_localize(None)
        if not repeats.equals(clock[clock.duplicated()]) or not stamps[stamps.isin(repeats)].equals(clock[clock.isin(repeats)]):
            raise ValueError("Doppelte oder nicht eindeutig zuordenbare Zeitstempel.")

    data = pd.DataFrame(index=_slots(stamps))
    for pos, field in enumerate(("energy", "reactive")[:len(columns) - 1], 1):
        values = np.array([np.nan if row[pos].strip() in ("-", "") else _number(row[pos]) for row in rows])
        if totals and abs(np.nansum(values) - _number(totals[pos])) > 0.001:
            raise ValueError("Das angegebene Total stimmt nicht mit den Messwerten überein.")
        if (values < 0).any() and (
            field == "reactive" or columns[1].startswith("Energieverbrauch") or (values > 0).any()
        ):
            raise ValueError("Widersprüchliche Vorzeichen in den Messwerten.")
        if field == "energy":
            # CKW serializes whole Wh as float32 kWh. Remove only representation
            # noise, not legitimate finer resolutions or missing observations.
            values = np.abs(values)
            rounded = values.round(3)
            values = np.where(np.abs(values - rounded) <= 0.00001, rounded, values)
        data[field] = values
    if data.energy.isna().all():
        raise ValueError("Der Export enthält keine gemessenen kWh-Werte.")
    meter = Meter(hashlib.sha256(source.content).hexdigest(), Path(source.original_filename).name,
                  code, contract, fields["kundennummer"] or "", columns[1], data.sort_index(),
                  _suggest(contract, columns[1]))
    if meter.role == "consumer" and not (data.energy > 0).any() and not (
        "reactive" in data and (data.reactive > 0).any()
    ):
        meter.role = "exclude"
        meter.note = "Nur Nullwerte. Prüfen, ob der Zählpunkt trotzdem als Teilnehmer zählt."
    elif meter.role == "auxiliary":
        meter.note = "Der Eigenbedarf zählt als Verbraucher mit eigener Rechnung."
    elif meter.role == "unassigned":
        meter.note = "Der Vertrag lässt die Richtung der PV-Messung offen. Bitte zuordnen."
    return meter


def _role_issues(meters: list[Meter]) -> list[str]:
    issues = []
    roles = [m.role for m in meters]
    if "unassigned" in roles:
        issues.append("Bitte alle offenen Zählpunkte zuordnen.")
    if roles.count("grid_import") != 1 or roles.count("grid_export") != 1:
        issues.append("Genau ein vZEV-Netzbezug und eine vZEV-Netzeinspeisung sind erforderlich.")
    if "consumer" not in roles or "production" not in roles:
        issues.append("Mindestens ein Verbraucher und eine PV-Gesamtproduktion sind erforderlich.")
    participants = [m.code[-6:] for m in meters if m.role in LOADS]
    if len(set(participants)) != len(participants):
        issues.append("Zwei Teilnehmer hätten dieselbe Rechnungsnummer. Bitte die Zählpunkte prüfen.")
    return issues


def _quarters(count: int) -> str:
    return "1 Viertelstunde" if count == 1 else f"{count} Viertelstunden"


def _suggest_exclusion(meters: list[Meter]) -> None:
    """Only suggest a single unaccounted load if removing it closes every comparable slot."""
    if _role_issues(meters):
        return
    active = [m for m in meters if m.role not in OPTIONAL]
    signed = pd.concat({
        m.key: m.data.energy * (-1 if m.role in ("production", "grid_import") else 1)
        for m in active
    }, axis=1).dropna()
    residual = signed.sum(axis=1)
    if not (residual > EPSILON).any():
        return
    matching = [m for m in active if m.role == "consumer"
                and ((residual - signed[m.key]).abs() <= EPSILON).all()]
    if len(matching) == 1 and sum(m.role == "consumer" for m in active) > 1:
        meter = matching[0]
        meter.role = "exclude"
        meter.note = ("Die Abweichung entspricht durchgehend diesem Verbrauch "
                      f"({_quarters(len(signed))} verglichen). Ausschluss bitte prüfen.")


def _load_meters(files: Sequence[InvoiceSource], roles: Any) -> list[Meter]:
    meters: list[Meter] = []
    for i, source in enumerate(files, 1):
        try:
            meter = _read_meter(source)
        except (UnicodeError, csv.Error):
            raise ValueError(f"Datei {i}: Ungültiges CSV-Format oder unbekannte Zeichenkodierung.") from None
        except ValueError as exc:
            raise ValueError(f"Datei {i}: {exc}") from exc
        if any(m.code == meter.code for m in meters):
            raise ValueError(f"Datei {i}: Dieser Zählpunkt ist bereits vorhanden. Bitte nur einmal auswählen.")
        meters.append(meter)
    if len({m.data.index[0][0].year for m in meters}) != 1:
        raise ValueError("Bitte nur Einzelzähler desselben Kalenderjahres kombinieren.")
    _suggest_exclusion(meters)
    if roles is not None:
        if not isinstance(roles, dict) or set(roles) != {m.key for m in meters}:
            raise ValueError("Die Zuordnung passt nicht zu diesen Dateien. Bitte die Vorschau erneuern.")
        for meter in meters:
            role = roles[meter.key]
            if role not in meter.choices and not (role == meter.role == "unassigned"):
                raise ValueError("Unzulässige Zählerrolle für die Messrichtung.")
            if role != meter.role:
                meter.note = "Manuell zugeordnet."
                meter.role = role
    return meters


def _describe(meter: Meter) -> dict[str, Any]:
    energy = meter.data.energy.dropna()
    return {
        "id": meter.key, "filename": meter.filename, "contract": meter.contract,
        "suffix": meter.code[-8:], "column": meter.column, "role": meter.role,
        "choices": meter.choices, "note": meter.note, "reactive": "reactive" in meter.data,
        "first": energy.index[0][0].isoformat(), "last": energy.index[-1][0].isoformat(),
        "totalKwh": round(float(energy.sum()), 3),
    }


def _period_index(period: pd.Period, meters: list[Meter]) -> tuple[pd.DatetimeIndex, bool]:
    clock = pd.date_range(period.start_time, (period + 1).start_time, inclusive="left",
                          freq="15min", tz="Europe/Zurich").tz_localize(None)
    collapsed = not clock.is_unique and not any(
        m.data.index.get_level_values(1).any() for m in meters if m.role not in OPTIONAL
    )
    return clock, collapsed


@dataclass
class Month:
    report: dict[str, Any]
    readings: dict[str, pd.DataFrame]
    clock: pd.DatetimeIndex


def _reconcile(period: pd.Period, meters: list[Meter]) -> Month:
    actual, collapsed = _period_index(period, meters)
    clock = actual.drop_duplicates() if collapsed else actual
    slots = _slots(clock)
    active = [m for m in meters if m.role not in OPTIONAL]
    readings = {m.key: m.data.reindex(slots) for m in active}
    errors: list[str] = []
    warnings: list[str] = []
    if len(clock) < period.days_in_month * 96:
        # A fixed 96-slot spring clock may contain placeholders in the missing hour.
        for meter in active:
            stamps = meter.data.index.get_level_values(0)
            outside = (stamps.month == period.month) & ~stamps.isin(clock)
            if (meter.data.loc[outside].abs() > 0).any().any():
                errors.append("Messwerte liegen in der ausgefallenen Stunde der Sommerzeitumstellung.")
                break
    if collapsed:
        folded = clock.isin(actual[actual.duplicated()])
        warnings.append("Winterzeitumstellung mit nur einer 02-Uhr-Stunde im Export. "
                        "Die beiden Stunden lassen sich nicht getrennt rekonstruieren.")
        if any(readings[m.key].energy[folded].max() > 0 and
               readings[m.key].energy[folded].max() >= readings[m.key].energy[~folded].max()
               for m in active if m.role in (*LOADS, "grid_import")):
            errors.append("Eine Leistungsspitze liegt in der mehrdeutigen Stunde. Bitte den Sammelexport verwenden.")
        if any(readings[m.key].energy[folded].sum() > 0 for m in active if m.role == "production"):
            errors.append("Die Produktion in der doppelten Stunde kann nicht eindeutig verteilt werden.")

    energy = pd.DataFrame({m.key: readings[m.key].energy for m in active})
    grid = next(m for m in active if m.role == "grid_import")
    export = next(m for m in active if m.role == "grid_export")
    loads = [m for m in active if m.role in LOADS]
    producers = [m for m in active if m.role == "production"]
    consumption = energy[[m.key for m in loads]].sum(axis=1, skipna=False)
    production = energy[[m.key for m in producers]].sum(axis=1, skipna=False)
    net = consumption - production
    diff = pd.concat([(energy[grid.key] - net.clip(lower=0)).abs(),
                      (energy[export.key] - (-net).clip(lower=0)).abs()], axis=1).max(axis=1, skipna=False)
    missing = diff.isna()
    mismatch = diff > EPSILON
    if missing.any():
        errors.append(f"In {_quarters(int(missing.sum()))} fehlen Energiewerte.")
    if mismatch.any():
        errors.append(f"Die Bilanz weicht in {_quarters(int(mismatch.sum()))} ab "
                      f"(maximal {diff.max():.6g} kWh).")

    missing_by_meter = {}
    bad = missing | mismatch
    for meter in active:
        data = readings[meter.key]
        absent = data.isna().any(axis=1) if meter.role in (*LOADS, "grid_import") else data.energy.isna()
        if absent.any():
            missing_by_meter[meter.key] = int(absent.sum())
    reactive = [m for m in loads if "reactive" in readings[m.key]]
    q_inputs = [m for m in [grid, *reactive] if "reactive" in readings[m.key]]
    if q_inputs:
        q = pd.DataFrame({m.key: readings[m.key].reactive for m in q_inputs})
        gaps = q.isna().any(axis=1)
        if gaps.any():
            bad |= gaps
            errors.append(f"In {_quarters(int(gaps.sum()))} fehlt die Blindenergie.")
        if grid.key in q and reactive:
            qdiff = q[grid.key] - q[[m.key for m in reactive]].sum(axis=1, skipna=False)
            q_errors = qdiff.abs() > 0.00001
            if q_errors.any():
                bad |= q_errors
                errors.append("Die Blindenergie der Teilnehmer weicht vom Summenzähler ab.")
        elif grid.key not in q:
            errors.append("Blindenergie ist nur für Teilnehmer vorhanden. Die Summenmessung fehlt.")

    for meter in meters:
        if meter.role != "export_check":
            continue
        check = meter.data.energy.reindex(slots)
        delta = (check - energy[export.key]).abs()
        if (delta > EPSILON).any():
            bad |= delta > EPSILON
            errors.append("Die Überschuss-Kontrollmessung stimmt nicht mit der Einspeisung überein.")
        elif delta.notna().any():
            warnings.append(f"Überschuss in {_quarters(int(delta.count()))} identisch. Nur die Netzeinspeisung zählt.")

    if energy[export.key].sum() > 0 and select_feed_in_tariff(
        period_start=period.start_time.isoformat()
    ).energy_rp_per_kwh is None:
        warnings.append("Für dieses Quartal ist kein Energiepreis für die Rücklieferung hinterlegt. "
                        "Ohne manuelle Eingabe fehlt dieser Teil der Gutschrift.")
    report = {
        "period": str(period), "eligible": not errors,
        "expected": len(clock), "compared": int(diff.count()), "mismatches": int(mismatch.sum()),
        "missingByMeter": missing_by_meter,
        "firstProblem": clock[bad.to_numpy()][0].isoformat() if bad.any() else None,
        "errors": errors, "warnings": warnings,
        "totals": None if missing.any() else {
            "consumption": round(float(consumption.sum()), 3),
            "production": round(float(production.sum()), 3),
            "gridImport": round(float(energy[grid.key].sum()), 3),
            "gridExport": round(float(energy[export.key].sum()), 3),
        },
    }
    return Month(report, readings, clock)


@dataclass
class MeterReview:
    meters: list[Meter]
    months: dict[str, Month]
    issues: list[str]
    warnings: list[str]

    def preview(self) -> dict[str, Any]:
        return {
            "format": "meters", "meters": [_describe(m) for m in self.meters],
            "months": [month.report for month in self.months.values()],
            "issues": self.issues, "warnings": self.warnings,
        }

    def selected(self, selection: Any) -> list[tuple[ParsedVzevCsv, dict[str, Any]]]:
        if self.issues:
            raise ValueError(" ".join(self.issues))
        if (not isinstance(selection, dict) or selection.get("confirmed") is not True
                or selection.get("roles") != {m.key: m.role for m in self.meters}):
            raise ValueError("Bitte die Zuordnung aller Einzelzähler prüfen und ausdrücklich bestätigen.")
        periods = selection.get("periods")
        if (not isinstance(periods, list) or not periods or not all(isinstance(p, str) for p in periods)
                or len(set(periods)) != len(periods)):
            raise ValueError("Bitte jeden abzurechnenden Monat genau einmal auswählen.")
        for period in periods:
            if period not in self.months or not self.months[period].report["eligible"]:
                raise ValueError("Ein gewählter Monat ist unvollständig oder widersprüchlich. Bitte die Bilanz prüfen.")
        return [
            (_monthly_input(self.meters, self.months[key]), {
                "roles": [{"id": m.key, "suffix": m.code[-8:], "role": m.role} for m in self.meters],
                "confirmed": True, "month": self.months[key].report, "warnings": self.warnings,
            })
            for key in sorted(periods)
        ]


def review_meters(files: Sequence[InvoiceSource], selection: Any = None) -> MeterReview:
    if selection is not None and not isinstance(selection, dict):
        raise ValueError("Ungültige Zählerzuordnung.")
    meters = _load_meters(files, (selection or {}).get("roles"))
    issues = _role_issues(meters)
    warnings = []
    if len({m.customer for m in meters if m.customer and m.role != "exclude"}) > 1:
        warnings.append("Mehrere Kundennummern. Bitte die Zugehörigkeit zum selben vZEV bestätigen.")
    periods = sorted({
        period for meter in meters if meter.role not in OPTIONAL
        for period in meter.data.energy.dropna().index.get_level_values(0).to_period("M").unique()
    })
    months = {} if issues else {str(p): _reconcile(p, meters) for p in periods}
    return MeterReview(meters, months, issues, warnings)


def preview_billing(files: Sequence[InvoiceSource], selection: Any = None) -> dict[str, Any]:
    if not files:
        raise ValueError("Bitte die CKW-Dateien auswählen.")
    if not single_meter_batch(files):
        return {"format": "monthly"}
    return review_meters(files, selection).preview()


def _monthly_input(meters: list[Meter], month: Month) -> ParsedVzevCsv:
    """Use the invoice engine's native representation, without inventing OBIS codes."""
    # Individual exports label interval starts. The existing billing engine
    # expects interval ends, including 00:00 of the following calendar month.
    columns: dict[str, Any] = {"timestamp": month.clock + pd.Timedelta(minutes=15)}
    channels: list[MeterColumn] = []
    for meter in meters:
        if meter.role in OPTIONAL:
            continue
        data = month.readings[meter.key]
        for field in data:
            if field == "reactive":
                if meter.role not in (*LOADS, "grid_import"):
                    continue
                role = "community_reactive" if meter.role == "grid_import" else "consumer_reactive"
            else:
                role = {
                    "grid_import": "community_import", "grid_export": "community_excess",
                    "production": "producer", "consumer": "consumer", "auxiliary": "consumer",
                }[meter.role]
            key = f"meter_{len(channels)}"
            columns[key] = data[field].to_numpy()
            channels.append(MeterColumn(
                value_index=len(channels) + 1, display_name=meter.contract, metering_code=meter.code,
                line_name="Blindenergie" if field == "reactive" else meter.column,
                obis_code="", unit="kvarh" if field == "reactive" else "kWh",
                initial_reading="", role=role, dataframe_column=key,
            ))

    def by_role(role: str) -> list[MeterColumn]:
        return [channel for channel in channels if channel.role == role]

    return ParsedVzevCsv(
        path=Path(f"CKW-Einzelzaehler-{month.report['period']}"),
        dataframe=pd.DataFrame(columns), meters=channels,
        community_import=by_role("community_import")[0], community_excess=by_role("community_excess")[0],
        producers=by_role("producer"), consumers=by_role("consumer"),
        community_reactive=next(iter(by_role("community_reactive")), None),
        consumer_reactive=by_role("consumer_reactive"), source_encoding="ckw-single-meter",
    )
