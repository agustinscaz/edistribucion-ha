const { chromium } = require("playwright");
const { InvalidCredentialsError, PasswordChangeRequiredError } = require("./errors");
const { getMeasureContracts } = require("./dataApi");

const CHROMIUM_LOW_WRITE_ARGS = [
  "--disk-cache-size=1",
  "--media-cache-size=1",
  "--disable-gpu-shader-disk-cache",
  "--disable-application-cache",
  "--no-first-run",
  "--no-pings",
  "--disable-sync",
  "--metrics-recording-only",
];

/** "HeadlessChrome/131.0..." -> "Chrome/131.0...": las llamadas HTTP posteriores llevan el UA del
 * MISMO navegador que hizo el login (antes era un Chrome 151 fijo, distinto del Chromium real). */
function browserUserAgent(rawUa) {
  return String(rawUa || "").replace(/HeadlessChrome\//, "Chrome/") || null;
}

/** Contrato "activo": Status__c "3" (en vigor) en la lista v3; si no viene, sin fecha de fin. */
function isActiveContract(c) {
  if (c.Status__c !== undefined && c.Status__c !== null && c.Status__c !== "") return String(c.Status__c) === "3";
  return !c.Version_end_date__c;
}

/**
 * Hace login real contra la Zona Privada de e-distribución usando un navegador Chromium real
 * (Playwright) y devuelve todo lo necesario para hacer las llamadas de datos SIGUIENTES por HTTP
 * puro, sin navegador — ver dataApi.js.
 *
 * Por qué hace falta un navegador para el login pero no para lo demás: el login pasa por una
 * verificación de "sesión terminada correctamente" (`__Host-ERIC_PROD-*`, una cookie de riesgo/
 * antibot de 60s de vida) que solo se concede en peticiones de NAVEGACIÓN completas (document).
 * Una vez logueado, el `aura.token` + cookies de sesión siguen siendo válidos para construir
 * manualmente otras acciones Apex por fetch.
 *
 * 1.1.7: cada login usa un navegador y un contexto NUEVOS y vacíos (sin userDataDir, sin
 * storageState, sin cookies previas); `aura.token`/`aura.context` salen del POST de getLoginInfo que
 * hace la propia página tras el login (ya no de wp-downloadcertificates), sin interceptar por CDP; y
 * la lista de contratos sale de `WP_Measure_v3_CTRL.getListCups` (la que usa hoy la SPA). La página
 * de certificados queda solo como respaldo si v3 falla o no trae el cupsId.
 *
 * @returns {Promise<{ cookieHeader, auraToken, auraContext, visId, name, supplyPoints, userAgent, diag }>}
 */
async function loginAndCaptureSession({ dni, password, baseUrl }) {
  // Todo lo que escribe Chromium (perfil temporal, artefactos, shm) va a os.tmpdir() = /tmp, que el
  // add-on monta como tmpfs (`tmpfs: true` en config.yaml): RAM, no disco.
  const browser = await chromium.launch({ headless: true, args: CHROMIUM_LOW_WRITE_ARGS });
  try {
    const context = await browser.newContext(); // efímero: se descarta entero al cerrar el navegador
    const page = await context.newPage();

    // Cambio de contraseña forzado por e-distribución (confirmado el 05-sep-2026): se detecta por
    // navegación para fallar YA y no tras agotar la espera de getLoginInfo.
    let resolvePasswordChangeDetected;
    const passwordChangeDetectedPromise = new Promise((resolve) => {
      resolvePasswordChangeDetected = resolve;
    });
    page.on("framenavigated", (frame) => {
      if (frame === page.mainFrame() && /\/ChangePassword\b/i.test(frame.url())) resolvePasswordChangeDetected(frame.url());
    });

    // aura.token + aura.context: del POST de getLoginInfo que lanza la propia página autenticada.
    let loginInfoPostData = null;
    page.on("request", (req) => {
      if (!loginInfoPostData && req.method() === "POST" && req.url().includes("WP_Monitor_CTRL.getLoginInfo")) {
        loginInfoPostData = req.postData();
      }
    });

    await page.goto(`${baseUrl}/areaprivada/s/login/?language=es`, { waitUntil: "domcontentloaded", timeout: 30000 });
    await page.waitForTimeout(1200);
    try {
      await page.getByRole("button", { name: /aceptar todo/i }).click({ timeout: 3000 });
    } catch {
      /* banner de cookies no siempre aparece */
    }

    await page.locator("#input-8").fill(dni);
    await page.locator("#input-9").fill(password);

    // Respuesta de la acción de login: si las credenciales son malas, la página NO navega y el
    // cuerpo se puede leer (returnValue = string de error). Si son buenas, la página navega a
    // frontdoor.jsp y el cuerpo deja de estar disponible: eso ya es señal de éxito.
    const loginResponsePromise = page
      .waitForResponse((res) => res.request().method() === "POST" && res.url().includes("LightningLoginForm.login"), { timeout: 30000 })
      .catch((e) => e);
    const loginInfoPromise = page
      .waitForResponse((res) => res.request().method() === "POST" && res.url().includes("WP_Monitor_CTRL.getLoginInfo"), { timeout: 25000 })
      .catch((e) => e);

    await page.getByRole("button", { name: /entrar/i }).click();

    const loginRes = await loginResponsePromise;
    if (!(loginRes instanceof Error)) {
      let loginJson = null;
      try {
        loginJson = JSON.parse(await loginRes.text());
      } catch {
        /* cuerpo no disponible: la página ya navegó (login correcto) */
      }
      const a = loginJson?.actions?.[0];
      if (a && a.state !== "SUCCESS") throw new Error(`Login rechazado: ${JSON.stringify(a.error ?? loginJson).slice(0, 400)}`);
      if (a && typeof a.returnValue === "string" && a.returnValue) throw new InvalidCredentialsError(a.returnValue);
    }

    const passwordChangeRacePromise = passwordChangeDetectedPromise.then((url) => {
      throw new PasswordChangeRequiredError(
        `e-distribución exige cambiar la contraseña de la cuenta antes de continuar (redirigido a ${url}). ` +
          "Iniciá sesión manualmente en la Zona Privada, cambiala, y actualizá la nueva contraseña en las opciones del add-on."
      );
    });
    passwordChangeRacePromise.catch(() => {});
    const loginInfoRes = await Promise.race([loginInfoPromise, passwordChangeRacePromise]);
    if (loginInfoRes instanceof Error) {
      if (page.url().includes("/login")) throw new InvalidCredentialsError("Credenciales incorrectas (sigue en la página de login tras enviar el formulario)");
      throw loginInfoRes;
    }
    const loginInfoJson = await loginInfoRes.json();
    const loginInfoAction = loginInfoJson.actions?.[0];
    if (!loginInfoAction || loginInfoAction.state !== "SUCCESS") {
      throw new Error(`No se pudo leer la info de cuenta tras el login: ${JSON.stringify(loginInfoAction?.error ?? loginInfoJson).slice(0, 400)}`);
    }
    const loginInfo = loginInfoAction.returnValue;
    const visId = loginInfo?.WP_LastLoginAs__c ?? loginInfo?.authList?.[0]?.value ?? null;
    if (!visId) throw new Error("Login OK pero no se pudo determinar 'visId' (¿cambió la respuesta de getLoginInfo?)");

    if (!loginInfoPostData) throw new Error("No se pudo capturar el POST de getLoginInfo para leer el aura.token");
    const params = new URLSearchParams(loginInfoPostData);
    const auraToken = params.get("aura.token");
    const auraContext = JSON.parse(params.get("aura.context") || "null");
    if (!auraToken || !auraContext) throw new Error("No se pudo extraer aura.token/aura.context del POST de getLoginInfo");

    // Deja que la página termine de asentarse (cookies de la navegación post-login).
    await page.waitForLoadState("networkidle", { timeout: 15000 }).catch(() => {});

    const userAgent = browserUserAgent(await page.evaluate(() => navigator.userAgent).catch(() => null));
    const cookieHeader = (await context.cookies()).map((c) => `${c.name}=${c.value}`).join("; ");
    const session = { cookieHeader, auraToken, auraContext, visId, baseUrl, userAgent };

    // Contratos: lista v3 (la de la SPA de medidas), por HTTP con la sesión recién creada.
    let supplyPoints = [];
    let contractsSource = "WP_Measure_v3_CTRL.getListCups";
    let v3Error = null;
    try {
      const lst = await getMeasureContracts(session);
      supplyPoints = lst.map((c) => ({
        cups: c.CUPs__r?.Name ?? c.Name ?? null,
        cupsId: c.CUPs__c ?? c.CUPs__r?.Id ?? null,
        contId: c.Id,
        address: c.Provisioning_address__c ?? c.CUPs__r?.Provisioning_address__c ?? null,
        tariff: c.Tariff_Code_Description__c ?? c.rate ?? null,
        status: c.Status__c ?? null,
        active: isActiveContract(c),
        startDate: c.Version_start_date__c ?? null,
        endDate: c.Version_end_date__c ?? null,
      }));
    } catch (e) {
      v3Error = e;
    }

    // Respaldo: página de certificados (la ruta de 1.1.6) si v3 falló, vino vacía o le falta el
    // cupsId/la dirección de algún contrato (hacen falta para el maxímetro y el panel de HA).
    if (!supplyPoints.length || supplyPoints.some((s) => !s.cupsId || !s.address)) {
      try {
        const supplyResPromise = page.waitForResponse(
          (res) => res.request().method() === "POST" && res.url().includes("WP_DescargaCertificadosLectura_CTRL.getListCups"),
          { timeout: 20000 }
        );
        await page.goto(`${baseUrl}/areaprivada/s/wp-downloadcertificates`, { waitUntil: "networkidle", timeout: 30000 }).catch(() => {});
        const supplyAction = (await (await supplyResPromise).json()).actions?.[0];
        if (supplyAction?.state === "SUCCESS") {
          const cert = (supplyAction.returnValue?.data?.lstCups ?? []).map((c) => ({
            cups: c.Name,
            cupsId: c.CUPs__c,
            contId: c.Id,
            address: c.Provisioning_address__c,
            tariff: c.rate,
            status: null,
            active: !c.Version_end_date__c,
            startDate: c.Version_start_date__c ?? null,
            endDate: c.Version_end_date__c ?? null,
          }));
          if (!supplyPoints.length) {
            supplyPoints = cert;
            contractsSource = "WP_DescargaCertificadosLectura_CTRL.getListCups (respaldo)";
          } else {
            for (const sp of supplyPoints) {
              const m = cert.find((c) => c.contId === sp.contId) ?? cert.find((c) => c.cups && c.cups === sp.cups);
              if (m) {
                sp.cupsId = sp.cupsId ?? m.cupsId;
                sp.address = sp.address ?? m.address;
                sp.cups = sp.cups ?? m.cups;
              }
            }
            contractsSource += " + certificados (cupsId/dirección)";
          }
        }
      } catch {
        /* respaldo opcional */
      }
    }
    if (!supplyPoints.length) {
      throw new Error(`No se pudo listar contratos tras el login${v3Error ? `: ${String(v3Error.message).slice(0, 300)}` : ""}`);
    }

    // Cookies finales (la navegación de respaldo puede haber renovado alguna).
    session.cookieHeader = (await context.cookies()).map((c) => `${c.name}=${c.value}`).join("; ");

    const diag = {
      chromium: browser.version(),
      contextSource: "getLoginInfo",
      contractsSource,
      contracts: supplyPoints.length,
      activeContId: supplyPoints.find((s) => s.active)?.contId ?? null,
      v3Error: v3Error ? String(v3Error.message).slice(0, 300) : null,
    };
    return { ...session, name: loginInfo.Name, supplyPoints, diag };
  } finally {
    await browser.close().catch(() => {});
  }
}

module.exports = { loginAndCaptureSession, isActiveContract, browserUserAgent };
