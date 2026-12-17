import { readFile } from "node:fs/promises";
import { test } from "node:test";
import assert from "node:assert/strict";
import ts from "typescript";

const source = await readFile(new URL("../src/billingImport.ts", import.meta.url), "utf8");
const { outputText } = ts.transpileModule(source, {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext },
});
const { billingFormat, readyForConfirmation } = await import(
  `data:text/javascript;base64,${Buffer.from(outputText).toString("base64")}`
);

test("billing import uses the header, including text exported as .xlsx", async () => {
  const meter = new Blob(["\ufeffKunde: Test\r\n;;\r\nZeitraum;Produktion (kWh)\r\n"]);
  meter.name = "meter.xlsx";
  const legacy = new Blob(["Zählpunkt Webbezeichnung;vZEV Summe Bezug;"]);
  assert.equal(await billingFormat([meter]), "meters");
  assert.equal(await billingFormat([legacy, legacy]), "monthly");
  await assert.rejects(billingFormat([legacy, meter]), /getrennt/);
  await assert.rejects(billingFormat([new Blob(["PK\x03\x04"])]), /Excel/);
  await assert.rejects(billingFormat([new Blob()]), /leere Datei/);
});

test("changed roles and blocked periods must not enable the billing confirmation", () => {
  const preview = {
    issues: [],
    meters: [{ id: "one", role: "consumer" }, { id: "two", role: "exclude" }],
    months: [{ period: "2026-01", eligible: true }, { period: "2026-02", eligible: false }],
  };
  const roles = { one: "consumer", two: "exclude" };
  assert.equal(readyForConfirmation(preview, roles, ["2026-01"]), true);
  assert.equal(readyForConfirmation(preview, roles, []), false);
  assert.equal(readyForConfirmation(preview, roles, ["2026-01", "2026-02"]), false);
  assert.equal(readyForConfirmation(preview, { ...roles, two: "consumer" }, ["2026-01"]), false);
  assert.equal(readyForConfirmation({ ...preview, issues: ["missing"] }, roles, ["2026-01"]), false);
});
