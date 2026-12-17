import { useState } from "react";
import { Upload } from "lucide-react";
import { apiFetch } from "./access";
import {
  billingFormat, readyForConfirmation, roleLabels,
  type BillingSelection, type MeterPreview, type MeterRole, type MeterRoles,
} from "./billingImport";

const energy = new Intl.NumberFormat("de-CH", { minimumFractionDigits: 3, maximumFractionDigits: 3 });
const monthName = new Intl.DateTimeFormat("de-CH", { year: "numeric", month: "long", timeZone: "UTC" });

function monthLabel(period: string) {
  return monthName.format(new Date(period + "-01T00:00:00Z"));
}

function shortDate(stamp: string) {
  return stamp.slice(0, 10).split("-").reverse().join(".") + " " + stamp.slice(11, 16);
}

type Props = {
  busy: boolean;
  onChoose: () => void;
  onReady: (selection: BillingSelection | null) => void;
};

export function BillingFiles({ busy, onChoose, onReady }: Props) {
  const [files, setFiles] = useState<File[]>([]);
  const [format, setFormat] = useState<"meters" | "monthly" | null>(null);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const [preview, setPreview] = useState<MeterPreview | null>(null);
  const [roles, setRoles] = useState<MeterRoles>({});
  const [periods, setPeriods] = useState<string[]>([]);
  const [confirmed, setConfirmed] = useState(false);
  const changed = preview?.meters.some((meter) => roles[meter.id] !== meter.role);
  const participants = preview?.meters.filter((meter) => ["consumer", "auxiliary"].includes(meter.role)) ?? [];
  const excluded = preview?.meters.filter((meter) => meter.role === "exclude") ?? [];
  const invoiceCount = participants.length * periods.length;

  function resetConfirmation() {
    setConfirmed(false);
    onReady(null);
  }

  async function choose(selection: File[]) {
    onChoose();
    resetConfirmation();
    setFormat(null);
    setFiles(selection);
    setRoles({});
    setPeriods([]);
    setPreview(null);
    setError("");
    if (!selection.length) return;
    setPending(true);
    try {
      const kind = await billingFormat(selection);
      setFormat(kind);
      if (kind === "monthly") onReady({ files: selection });
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Die Dateien konnten nicht gelesen werden.");
    } finally {
      setPending(false);
    }
  }

  async function review() {
    resetConfirmation();
    setPeriods([]);
    setPending(true);
    setError("");
    try {
      const body = new FormData();
      files.forEach((file) => body.append("csv_file", file));
      if (preview) body.append("meter_import", JSON.stringify({ roles }));
      const response = await apiFetch("/api/vzev/invoices/preview", { method: "POST", body });
      if (!response.ok) {
        const problem = await response.json().catch(() => ({}));
        throw new Error(problem.detail || "Die Vorschau konnte nicht erstellt werden.");
      }
      const result = await response.json() as MeterPreview | { format: "monthly" };
      if (result.format !== "meters") throw new Error("Kein Einzelzähler-Export erkannt.");
      setRoles(Object.fromEntries(result.meters.map((meter) => [meter.id, meter.role])));
      setPreview(result);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Die Prüfung ist fehlgeschlagen.");
    } finally {
      setPending(false);
    }
  }

  return (
    <fieldset className="billingFileRow" disabled={busy || pending}>
      <legend>CKW-Dateien</legend>
      <label className="fileInput billingFileInput">
        <Upload size={18} />
        <input type="file" accept=".csv,.xlsx,text/csv" multiple onChange={(event) => {
          const selection = Array.from(event.currentTarget.files ?? []);
          event.currentTarget.value = "";
          void choose(selection);
        }} />
        <span>{files.length ? "Dateiauswahl ersetzen" : "Eine oder mehrere Dateien auswählen"}</span>
      </label>
      {files.length > 0 && (
        <details className="billingSelection" open={!preview}>
          <summary>{files.length} {files.length === 1 ? "Datei" : "Dateien"}
            {format === "meters" ? " · Einzelzähler" : format === "monthly" ? " · Monatsexport" : ""}
          </summary>
          <ol className="billingSelectedFiles">
            {files.map((file, index) => <li key={index}>{file.name}</li>)}
          </ol>
        </details>
      )}
      {format === "meters" && !preview && (
        <div className="meterStart">
          <p>Für die Vorschau prüft Communi die Dateien auf dem Server, ohne sie als Projekt zu speichern.</p>
          <button type="button" onClick={review}>Einzelzähler prüfen</button>
        </div>
      )}
      {pending && <p role="status">Dateien werden geprüft …</p>}
      {preview && (
        <section className="meterReview" aria-label="Einzelzähler prüfen">
          <h3>1. Zählpunkte zuordnen</h3>
          <p>Prüfe die Vorschläge anhand der Verträge. Verbraucher und PV-Eigenbedarf erhalten je eine
            Rechnung. Eine Kontrollmessung zählt nie ein zweites Mal.</p>
          <div className="meterList">
            {preview.meters.map((meter) => (
              <div className="meterLine" key={meter.id}>
                <div>
                  <strong>{meter.contract}</strong>
                  <small>{meter.filename} · Zählpunkt …{meter.suffix}</small>
                  <small>{meter.column}{meter.reactive ? " mit Blindenergie" : ""}</small>
                </div>
                <div className="meterCoverage">
                  <strong>{energy.format(meter.totalKwh)} kWh</strong>
                  <small>{shortDate(meter.first)} bis {shortDate(meter.last)}</small>
                </div>
                <select value={roles[meter.id]} aria-label={`Rolle für ${meter.contract} …${meter.suffix}`}
                  onChange={(event) => {
                    resetConfirmation();
                    setPeriods([]);
                    setError("");
                    setRoles({ ...roles, [meter.id]: event.target.value as MeterRole });
                  }}>
                  {meter.role === "unassigned" && <option value="unassigned" disabled>Bitte zuordnen</option>}
                  {meter.choices.map((role) => <option key={role} value={role}>{roleLabels[role]}</option>)}
                </select>
                {meter.note && roles[meter.id] === meter.role && <p className="meterNote">{meter.note}</p>}
              </div>
            ))}
          </div>
          {changed ? (
            <button type="button" onClick={review}>Geänderte Zuordnung prüfen</button>
          ) : (
            <>
              {preview.issues.map((issue) => <p role="alert" className="alert error" key={issue}>{issue}</p>)}
              {preview.warnings.map((warning) => <p className="alert" key={warning}>{warning}</p>)}
              {preview.months.length > 0 && (
                <>
                  <h3>2. Abrechnungsmonate auswählen</h3>
                  <p>Für jede Viertelstunde müssen Verbrauch und Einspeisung zusammen dem Netzbezug
                    plus PV-Produktion entsprechen. Monate mit Lücken oder Abweichungen bleiben gesperrt.</p>
                </>
              )}
              {preview.months.map((month) => (
                <div key={month.period} className={`meterMonth ${month.eligible ? "" : "blocked"}`}>
                  <label>
                    <input type="checkbox" disabled={!month.eligible} checked={periods.includes(month.period)}
                      onChange={(event) => {
                        resetConfirmation();
                        setPeriods(event.target.checked
                          ? [...periods, month.period] : periods.filter((p) => p !== month.period));
                      }} />
                    <strong>{monthLabel(month.period)}</strong>
                    <span>{!month.eligible ? "Gesperrt" : periods.includes(month.period) ? "Ausgewählt" : "Auswählbar"}</span>
                  </label>
                  <p>{month.compared} von {month.expected} Viertelstunden verglichen
                    {month.firstProblem && ` · Erste Lücke oder Abweichung am ${shortDate(month.firstProblem)}`}</p>
                  {month.totals && <div className="meterTotals">
                    <span>Verbrauch <b>{energy.format(month.totals.consumption)} kWh</b></span>
                    <span>PV-Produktion <b>{energy.format(month.totals.production)} kWh</b></span>
                    <span>Netzbezug <b>{energy.format(month.totals.gridImport)} kWh</b></span>
                    <span>Einspeisung <b>{energy.format(month.totals.gridExport)} kWh</b></span>
                  </div>}
                  {month.errors.map((issue) => <p key={issue} className="meterIssue">{issue}</p>)}
                  {Object.keys(month.missingByMeter).length > 0 && <details>
                    <summary>Fehlende Viertelstunden je Zählpunkt</summary>
                    {preview.meters.filter((m) => month.missingByMeter[m.id]).map((m) =>
                      <p key={m.id}>{m.contract} · {month.missingByMeter[m.id]}</p>)}
                  </details>}
                  {month.warnings.map((warning, index) => <p className="meterNote" key={index}>{warning}</p>)}
                </div>
              ))}
              {readyForConfirmation(preview, roles, periods) && (
                <div className="meterDecision">
                  <h3>3. Zuordnung bestätigen</h3>
                  <p id="billing-count" role="status" aria-atomic="true">
                    <strong>{periods.length} {periods.length === 1 ? "Monat" : "Monate"} ·{" "}
                      {invoiceCount} {invoiceCount === 1 ? "Rechnung" : "Rechnungen"}</strong>
                    {" · "}{preview.months.filter((month) => periods.includes(month.period))
                      .map((month) => monthLabel(month.period)).join(", ")}
                  </p>
                  <p><strong>Je eine Rechnung pro Monat erhalten</strong> {participants.map((m) => m.contract).join(", ")}.</p>
                  {excluded.length > 0 && <p><strong>Ausgeschlossen bleiben</strong> {excluded.map((m) => m.contract).join(", ")}.</p>}
                  <p>Bei der Erstellung werden alle ausgewählten Originaldateien inklusive der ausgeschlossenen
                    Zählpunkte im Abrechnungsprojekt abgelegt. Für Gäste gilt die Dauer der Gastsitzung.</p>
                  <label className="meterConfirm">
                    <input type="checkbox" checked={confirmed} aria-describedby="billing-count" onChange={(event) => {
                      setConfirmed(event.target.checked);
                      onReady(event.target.checked ? { files, meterImport: { roles, periods, confirmed: true } } : null);
                    }} />
                    <span>Ich habe die Zählpunkte und Hinweise geprüft und bestätige die Zuordnung für die ausgewählten Monate.</span>
                  </label>
                </div>
              )}
            </>
          )}
        </section>
      )}
      {error && <p role="alert" className="alert error">{error}</p>}
    </fieldset>
  );
}
