// Herramienta de diagnóstico (NO se usa en producción): ejecuta la lógica REAL del add-on (login +
// contratos + potencia contratada + curva por defecto + mes) contra la Zona Privada y muestra un
// resumen sin datos sensibles. Unas 4-5 llamadas Apex propias además de las de la página; nunca el
// contador.
//   EDISTRIBUCION_DNI=... EDISTRIBUCION_PASSWORD=... node tools/check-login.js
// Imprime: estado de cada paso, versión de Chromium, ids abreviados (4 últimos caracteres), CUPS
// enmascarado, minDate/maxDate y último día con datos. Nunca token, cookies ni credenciales.
const { loginAndCaptureSession } = require("../src/playwrightLogin");
const { getContractedPower, getDefaultConsumption, getConsumptionByRange, measureRouteState } = require("../src/dataApi");

const t4 = (v) => (v ? `…${String(v).slice(-4)}` : "—");
const maskCups = (c) => (c ? `${String(c).slice(0, 6)}…XXXX` : "—");
const mask = (s) => String(s ?? "").replace(/ES\d{4}[0-9A-Z]{8,}/g, (m) => maskCups(m)).replace(/[A-Za-z0-9_\-.]{60,}/g, "[largo]");

async function step(label, fn) {
  try {
    const out = await fn();
    console.log(`${label}: SUCCESS ${mask(JSON.stringify(out))}`);
    return out;
  } catch (e) {
    console.log(`${label}: ERROR ${e.constructor?.name ?? "Error"} ${mask(e.message).slice(0, 600)}`);
    return null;
  }
}

(async () => {
  const dni = process.env.EDISTRIBUCION_DNI;
  const password = process.env.EDISTRIBUCION_PASSWORD;
  const baseUrl = process.env.EDISTRIBUCION_BASE_URL || "https://zonaprivada.edistribucion.com";
  if (!dni || !password) {
    console.log("Faltan EDISTRIBUCION_DNI / EDISTRIBUCION_PASSWORD");
    process.exit(2);
  }
  let state = null;
  await step("login", async () => {
    const s = await loginAndCaptureSession({ dni, password, baseUrl });
    state = { ...s, baseUrl };
    return {
      ...s.diag,
      activeContId: t4(s.diag?.activeContId),
      visId: t4(s.visId),
      userAgentChrome: (s.userAgent || "").match(/Chrome\/[\d.]+/)?.[0] ?? null,
      contracts: s.supplyPoints.map((p) => ({ cups: maskCups(p.cups), contId: t4(p.contId), cupsId: t4(p.cupsId), status: p.status, active: p.active, end: p.endDate })),
    };
  });
  if (!state) return;
  const sp = state.supplyPoints.find((p) => p.active) ?? state.supplyPoints[0];
  await step("potencia contratada (getATRDetail)", () => getContractedPower(state, sp.contId));
  const summarize = (r) => {
    const days = r.dailyTotals ?? [];
    return {
      route: measureRouteState.lastRoute,
      fallback: measureRouteState.lastFallbackReason,
      startDate: r.startDate,
      endDate: r.endDate,
      days: days.length,
      firstDay: days[0]?.date ?? null,
      lastDay: days[days.length - 1]?.date ?? null,
      lastDayTotals: days[days.length - 1] ?? null,
      totalImportedKwh: r.totalImportedKwh,
      totalExportedKwh: r.totalExportedKwh,
      partialDays: r.partialDays,
      // forma de la respuesta: días en lstData, claves, y para los últimos días horas válidas (a1/a2) y suma de las horas
      shape: measureRouteState.lastShape,
    };
  };
  await step("curva por defecto (getInfo)", async () => summarize(await getDefaultConsumption(state, sp.contId)));
  await step("mes (getChartPointsByRange type 3)", async () => summarize(await getConsumptionByRange(state, sp.contId, "3")));
})()
  .catch((e) => console.log(`ERROR_SCRIPT ${mask(e.message).slice(0, 300)}`))
  .finally(() => console.log("FIN"));
