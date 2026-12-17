export const roleLabels = {
  consumer: "Verbraucher",
  auxiliary: "PV-Eigenbedarf",
  production: "PV-Gesamtproduktion",
  grid_import: "vZEV-Netzbezug",
  grid_export: "vZEV-Netzeinspeisung",
  export_check: "Überschuss nur vergleichen",
  exclude: "Nicht einbeziehen",
  unassigned: "Bitte zuordnen",
};

export type MeterRole = keyof typeof roleLabels;
export type MeterRoles = Record<string, MeterRole>;

export type BillingSelection = {
  files: File[];
  meterImport?: { roles: MeterRoles; periods: string[]; confirmed: true };
};

export type MeterPreview = {
  format: "meters";
  issues: string[];
  warnings: string[];
  meters: Array<{
    id: string;
    filename: string;
    contract: string;
    suffix: string;
    column: string;
    role: MeterRole;
    choices: MeterRole[];
    note: string;
    reactive: boolean;
    first: string;
    last: string;
    totalKwh: number;
  }>;
  months: Array<{
    period: string;
    eligible: boolean;
    expected: number;
    compared: number;
    mismatches: number;
    missingByMeter: Record<string, number>;
    firstProblem: string | null;
    errors: string[];
    warnings: string[];
    totals: { consumption: number; production: number; gridImport: number; gridExport: number } | null;
  }>;
};

// Inspect headers locally. Only the explicit preview action sends meter files.
export async function billingFormat(files: File[]) {
  const formats = await Promise.all(files.map(async (file): Promise<"meters" | "monthly"> => {
    if (!file.size) throw new Error("Die Auswahl enthält eine leere Datei.");
    const header = await file.slice(0, 8192).text();
    if (header.startsWith("PK\x03\x04") || header.includes("\0")) {
      throw new Error("Bitte CSV-Text wählen. Echte Excel-Arbeitsmappen werden nicht unterstützt.");
    }
    return /^\s*"?Zeitraum"?\s*;/im.test(header) ? "meters" : "monthly";
  }));
  if (new Set(formats).size > 1) {
    throw new Error("Bitte Einzelzähler und vZEV-Monatsdateien getrennt auswählen.");
  }
  return formats[0];
}

export function readyForConfirmation(preview: MeterPreview, roles: MeterRoles, periods: string[]) {
  return preview.issues.length === 0 && periods.length > 0
    && preview.meters.every((meter) => meter.role !== "unassigned" && roles[meter.id] === meter.role)
    && periods.every((period) => preview.months.some((month) => month.period === period && month.eligible));
}
