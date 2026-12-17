const fs = require("fs");
const { loginAndCaptureSession } = require("./playwrightLogin");
const { getContractedPower: fetchContractedPower } = require("./dataApi");
const { AuthError, ActionError, ApexAccessError, InvalidCredentialsError } = require("./errors");

const SESSION_FILE = process.env.EDISTRIBUCION_SESSION_FILE || "/data/session.json";

// Un ActionError (la acción respondió con error, sin señal de sesión caducada) solo se considera
// "quizá es la sesión" si la sesión ya tiene cierta edad y nadie la ha usado con éxito hace poco —
// y aun así, como mucho un relogin por este motivo cada AMBIGUOUS_RELOGIN_MIN_INTERVAL_MS. Antes
// cualquier error de una acción relogueaba con Chromium (60-90 MB escritos en disco cada vez).
const RECENT_SUCCESS_MS = 10 * 60_000;
const AMBIGUOUS_RELOGIN_MIN_INTERVAL_MS = 30 * 60_000;

// Mantener viva la sesión por HTTP (sin navegador): si nadie la usa en `keepalive_minutes`, se hace
// una llamada Aura ligera (potencia contratada) para que la sesión de Salesforce no caduque por
// inactividad entre sondeos. 0 = desactivado.
const KEEPALIVE_CHECK_MS = 60_000;

// Acceso a Apex denegado (ApexAccessError). "No tiene acceso a la clase de Apex" es también lo que
// contesta Salesforce cuando la sesión ha caído a usuario invitado, así que se prueba UN login fresco
// (como mucho uno cada APEX_RELOGIN_MIN_INTERVAL_MS); si después sigue denegado, ese tipo de dato
// (clave: tipo de dato + contrato, p. ej. consumption:<contId>) queda en PAUSA LARGA: durante APEX_PAUSE_MS se
// responde el mismo error al instante, SIN llamar a e-distribución (1.1.7: antes cada sondeo de HA
// seguía golpeando el portal y cada hora se relanzaba Chromium). La pausa se ve en /status y en el 422.
// 1.1.8: recuperación automática. Salesforce llegó a denegar la clase durante días a sesiones
// válidas (dic-2026) y se curó solo con un login limpio; con pausas de 6 h el add-on tardaba medio
// día en notarlo. Ahora: reintento a los ~30 min, luego 1 h y después cada 2 h (nunca más de ~2 h
// sin probar). Si la denegación dura más de APEX_CLEAN_RESET_AFTER_MS se descarta TODO el estado
// (session.json) y se hace un login limpio; si dura más de APEX_EXIT_AFTER_MS se termina el proceso
// (el watchdog del Supervisor lo relanza con el estado en blanco).
const APEX_RELOGIN_MIN_INTERVAL_MS = 25 * 60_000;
const APEX_PAUSE_STEPS_MS = [30 * 60_000, 60 * 60_000, 120 * 60_000];
const APEX_CLEAN_RESET_AFTER_MS = 2 * 60 * 60_000;
const APEX_EXIT_AFTER_MS = 6 * 60 * 60_000;
function apexPauseMs(failures) {
  return APEX_PAUSE_STEPS_MS[Math.min(Math.max(failures, 1), APEX_PAUSE_STEPS_MS.length) - 1];
}
// Un login normal tarda ~15 s. Sin tope, uno colgado deja _loginPromise pendiente para siempre y
// bloquea todas las peticiones (el watchdog mata Chromium a los 3 min, pero no resuelve la promesa).
const LOGIN_TIMEOUT_MS = 150_000;

function withTimeout(promise, ms) {
  let timer;
  const timeout = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error(`Login sin respuesta tras ${ms / 1000} s`)), ms);
  });
  return Promise.race([promise, timeout]).finally(() => clearTimeout(timer));
}


/** Abrevia identificadores para el log: "…" + 4 últimos caracteres. */
function tail4(v) {
  return v ? `…${String(v).slice(-4)}` : "—";
}

/**
 * Gestiona UNA sesión (una cuenta e-distribución, la configurada en las opciones del add-on).
 * Hace login con Playwright solo cuando hace falta (arranque sin sesión guardada, sesión guardada
 * caducada, o cuando una llamada de datos falla por sesión caducada) — el resto de llamadas van por
 * HTTP puro (ver dataApi.js). Así el navegador no está nunca encendido salvo en el momento puntual
 * de loguear.
 *
 * La sesión (cookies + aura.token, unos pocos KB) se guarda en `/data/session.json` solo cuando
 * cambia (tras un login) para sobrevivir a reinicios normales del add-on sin volver a pasar por
 * Chromium — se valida sola en la primera llamada de datos real (si ya no sirve, `withSession` lo
 * detecta y hace un login fresco automáticamente).
 */
class EdistribucionSession {
  constructor({ dni, password, baseUrl, keepaliveMinutes = 0 }) {
    this.dni = dni;
    this.password = password;
    this.baseUrl = baseUrl;
    this.state = this._loadPersisted();
    this._loginPromise = null;
    this.loginCount = 0;
    this.lastLoginAt = null;
    this.lastLoginReason = null;
    this.lastLoginError = null; // { message, invalidCredentials } — para el panel de estado
    this.lastSuccessAt = null; // última llamada de datos correcta con la sesión actual
    this.lastAmbiguousReloginAt = 0;
    this.lastApexReloginAt = 0;
    this.keepaliveMs = Math.max(0, Number(keepaliveMinutes) || 0) * 60_000;
    this.keepaliveCount = 0;
    this.lastKeepaliveError = null;
    this.lastOkAt = null; // última llamada de datos correcta (por HTTP o keepalive)
    this.consecutiveFailures = 0; // llamadas de datos fallidas seguidas desde la última correcta
    this.lastError = null; // { message, at } del último fallo de datos
    this.lastCleanResetAt = 0;
    this.apexDenied = new Map(); // clave (tipo de dato) -> { until, failures, since, descriptor, message }
    this._lastPersistedJson = this.state ? JSON.stringify({ ...this.state, dni: this.dni }) : null;
  }

  _loadPersisted() {
    try {
      const saved = JSON.parse(fs.readFileSync(SESSION_FILE, "utf8"));
      if (saved?.baseUrl === this.baseUrl && saved?.dni === this.dni) {
        console.log("Sesión previa cargada desde disco (se validará en la próxima llamada de datos).");
        return saved;
      }
    } catch {
      /* no hay sesión guardada, o no es de esta cuenta/URL — se hará login normal */
    }
    return null;
  }

  _persist(state) {
    const json = JSON.stringify({ ...state, dni: this.dni });
    if (json === this._lastPersistedJson) return; // nada nuevo que escribir
    try {
      // Escritura atómica (tmp + rename en el mismo directorio) para no dejar un JSON a medias.
      const tmp = `${SESSION_FILE}.tmp`;
      fs.writeFileSync(tmp, json, { mode: 0o600 });
      fs.renameSync(tmp, SESSION_FILE);
      this._lastPersistedJson = json;
    } catch (e) {
      console.warn("No se pudo guardar la sesión en disco (se seguirá funcionando, solo no sobrevivirá a un reinicio):", e.message);
    }
  }

  async _login(reason) {
    if (!this._loginPromise) {
      console.log(`Login con Chromium (motivo: ${reason}).`);
      this._loginPromise = withTimeout(loginAndCaptureSession({ dni: this.dni, password: this.password, baseUrl: this.baseUrl }), LOGIN_TIMEOUT_MS)
        .then((captured) => {
          this.state = { ...captured, baseUrl: this.baseUrl };
          this._persist(this.state);
          this.loginCount += 1;
          this.lastLoginAt = new Date();
          this.lastLoginReason = reason;
          this.lastLoginError = null;
          this.lastSuccessAt = null;
          const d = captured.diag ?? {};
          console.log(
            `Login OK: Chromium ${d.chromium ?? "?"}, visId ${tail4(captured.visId)}, contrato activo ${tail4(d.activeContId)}, ` +
              `${d.contracts ?? "?"} contratos (${d.contractsSource ?? "?"}), contexto Aura de ${d.contextSource ?? "?"}` +
              (d.v3Error ? `, lista v3 falló: ${d.v3Error}` : "")
          );
          return this.state;
        })
        .catch((err) => {
          this.lastLoginError = { message: err.message, invalidCredentials: err instanceof InvalidCredentialsError };
          console.warn(`Login fallido: ${String(err.message).slice(0, 300)}`);
          throw err;
        })
        .finally(() => {
          this._loginPromise = null;
        });
    }
    return this._loginPromise;
  }

  async ensureLoggedIn() {
    if (this._loginPromise) return this._loginPromise;
    if (!this.state) await this._login("sin sesión");
    return this.state;
  }

  _sessionLooksValid() {
    const now = Date.now();
    const loginAge = this.lastLoginAt ? now - this.lastLoginAt.getTime() : Infinity;
    const sinceSuccess = this.lastSuccessAt ? now - this.lastSuccessAt.getTime() : Infinity;
    return loginAge < RECENT_SUCCESS_MS || sinceSuccess < RECENT_SUCCESS_MS;
  }

  _noteApexDenied(key, e) {
    const prev = this.apexDenied.get(key);
    const failures = (prev?.failures ?? 0) + 1;
    const until = Date.now() + apexPauseMs(failures);
    this.apexDenied.set(key, { until, failures, since: prev?.since ?? new Date(), descriptor: e.descriptor, message: e.message });
    console.warn(`Acceso a Apex denegado (${key}: ${e.descriptor}), fallo ${failures}; pausa hasta ${new Date(until).toISOString()} sin llamar al portal. ${e.message}`);
  }

  /** Durante la pausa se responde el mismo error sin llamar a e-distribución. */
  _apexBackoffError(key) {
    const d = this.apexDenied.get(key);
    if (!d) return null;
    if (Date.now() >= d.until) return null;
    const err = new ApexAccessError(`${d.message} (en pausa hasta ${new Date(d.until).toISOString()})`, d.descriptor);
    err.retryAfter = new Date(d.until).toISOString();
    return err;
  }

  /** Estado de las pausas por acceso denegado (para /status y el panel). */
  apexStatus() {
    return [...this.apexDenied].map(([key, d]) => ({
      key,
      descriptor: d.descriptor,
      failures: d.failures,
      since: d.since,
      pausedUntil: new Date(d.until).toISOString(),
      active: Date.now() < d.until,
      message: d.message.slice(0, 500),
    }));
  }

  /** Ejecuta `fn(state)`; si falla por sesión caducada, hace un login fresco y reintenta UNA vez.
   * `key` agrupa las pausas por acceso Apex denegado (un tipo de dato denegado no frena a los demás). */
  _noteOk() {
    this.lastOkAt = new Date();
    this.consecutiveFailures = 0;
  }

  _noteFailure(e) {
    this.consecutiveFailures += 1;
    this.lastError = { message: String(e?.message ?? e).slice(0, 400), at: new Date() };
  }

  async withSession(fn, key = "general") {
    try {
      const out = await this._withSession(fn, key);
      this._noteOk();
      return out;
    } catch (e) {
      this._noteFailure(e);
      throw e;
    }
  }

  async _withSession(fn, key) {
    const paused = this._apexBackoffError(key);
    if (paused) throw paused;
    const state = await this.ensureLoggedIn();
    try {
      const result = await fn(state);
      if (state === this.state) this.lastSuccessAt = new Date();
      this.apexDenied.delete(key);
      return result;
    } catch (e) {
      if (e instanceof ApexAccessError) return this._retryAfterApexDenied(fn, state, e, key);
      let reason;
      if (e instanceof AuthError) {
        reason = `sesión caducada: ${e.message.slice(0, 160)}`;
      } else if (e instanceof ActionError) {
        // Error de la propia acción (p.ej. sin datos para esa fecha): casi nunca es la sesión.
        if (this._sessionLooksValid()) throw e;
        if (Date.now() - this.lastAmbiguousReloginAt < AMBIGUOUS_RELOGIN_MIN_INTERVAL_MS) throw e;
        this.lastAmbiguousReloginAt = Date.now();
        reason = `error ambiguo con sesión inactiva: ${e.message.slice(0, 160)}`;
      } else {
        throw e;
      }
      const fresh = await this._relogin(state, reason);
      const result = await fn(fresh);
      if (fresh === this.state) this.lastSuccessAt = new Date();
      return result;
    }
  }

  /** Acceso a Apex denegado: puede ser una sesión degradada a invitado. UN login fresco y un
   * reintento (como mucho uno cada APEX_RELOGIN_MIN_INTERVAL_MS); si sigue denegado, o si ya se
   * relogueó hace poco por esto, pausa larga de ese tipo de dato (sin reintentos en cadena). */
  async _retryAfterApexDenied(fn, staleState, error, key) {
    const alreadyRenewing = this._loginPromise || (this.state && this.state !== staleState);
    if (!alreadyRenewing) {
      this._maybeCleanReset(key);
      if (Date.now() - this.lastApexReloginAt < APEX_RELOGIN_MIN_INTERVAL_MS) {
        this._noteApexDenied(key, error);
        throw this._apexBackoffError(key) ?? error;
      }
      this.lastApexReloginAt = Date.now();
    }
    const fresh = await this._relogin(staleState, `acceso a Apex denegado: ${error.descriptor}`);
    try {
      const result = await fn(fresh);
      if (fresh === this.state) this.lastSuccessAt = new Date();
      this.apexDenied.delete(key);
      return result;
    } catch (e) {
      if (e instanceof ApexAccessError) {
        this._noteApexDenied(key, e);
        throw this._apexBackoffError(key) ?? e;
      }
      throw e;
    }
  }

  /** Denegación persistente: tras 2 h se descarta la sesión guardada en disco (login limpio) y, tras
   * 6 h, se termina el proceso para que el Supervisor lo relance con el estado en blanco. */
  _maybeCleanReset(key) {
    const d = this.apexDenied.get(key);
    if (!d?.since) return;
    const age = Date.now() - new Date(d.since).getTime();
    if (age >= APEX_EXIT_AFTER_MS && process.env.EDISTRIBUCION_NO_EXIT !== "1") {
      console.error(`Acceso Apex denegado desde hace ${Math.round(age / 3_600_000)} h (${key}): se termina el proceso para que el Supervisor lo relance limpio.`);
      setTimeout(() => process.exit(3), 500);
    }
    if (age >= APEX_CLEAN_RESET_AFTER_MS && Date.now() - this.lastCleanResetAt >= APEX_CLEAN_RESET_AFTER_MS) {
      this.lastCleanResetAt = Date.now();
      this.lastApexReloginAt = 0; // salta el límite de reloguins de esta vez
      try {
        fs.unlinkSync(SESSION_FILE);
      } catch {
        /* no había sesión guardada */
      }
      this._lastPersistedJson = null;
      console.warn(`Acceso Apex denegado desde hace ${Math.round(age / 60_000)} min (${key}): sesión guardada descartada, login limpio.`);
    }
  }

  /** Login fresco, salvo que otra petición concurrente ya lo esté haciendo o lo haya hecho mientras
   * esta fallaba (en ese caso se reutiliza, no se abre un segundo Chromium). */
  async _relogin(staleState, reason) {
    if (this._loginPromise) return this._loginPromise;
    if (this.state && this.state !== staleState) return this.state;
    this.state = null;
    return this._login(reason);
  }

  async getInfo() {
    const state = await this.ensureLoggedIn();
    return { name: state.name, visId: state.visId };
  }

  async getSupplyPoints({ forceRefresh = false } = {}) {
    if (forceRefresh) {
      this.state = null;
      await this._login("forzado (relogin manual)");
    }
    const state = await this.ensureLoggedIn();
    return state.supplyPoints;
  }

  /** Potencia contratada real (punta/valle, kW) + metadatos del contrato, sacados directamente de
   * la distribuidora — no hace falta que el usuario los teclee. */
  async getContractedPower(contId) {
    return this.withSession((state) => fetchContractedPower(state, contId), `contracted-power:${contId}`);
  }

  /** Llamada HTTP ligera para que la sesión no caduque por inactividad. Nunca abre el navegador:
   * si la sesión ya no vale, lo dirá la próxima petición real, que es la que reloguea. */
  async _keepaliveTick() {
    if (!this.keepaliveMs || !this.state || this._loginPromise) return;
    const last = Math.max(this.lastSuccessAt?.getTime() ?? 0, this.lastLoginAt?.getTime() ?? 0);
    if (!last || Date.now() - last < this.keepaliveMs) return;
    const sp = (this.state.supplyPoints ?? []).find((s) => s.active) ?? this.state.supplyPoints?.[0];
    if (!sp) return;
    const state = this.state;
    if (this._apexBackoffError(`contracted-power:${sp.contId}`)) return;
    try {
      await fetchContractedPower(state, sp.contId);
      if (state === this.state) this.lastSuccessAt = new Date();
      this._noteOk();
      this.keepaliveCount += 1;
      this.lastKeepaliveError = null;
    } catch (e) {
      this.lastKeepaliveError = e.message;
      this._noteFailure(e);
      if (e instanceof ApexAccessError) {
        this._noteApexDenied(`contracted-power:${sp.contId}`, e); // sesión válida (el portal contestó): ni se invalida ni se reloguea
      } else if (e instanceof AuthError) {
        console.warn(`Keepalive: la sesión ya no es válida (${e.message.slice(0, 160)}); se relogueará en la próxima petición.`);
        if (state === this.state) this.state = null;
      }
    }
  }

  startKeepalive() {
    if (!this.keepaliveMs) return;
    setInterval(() => {
      this._keepaliveTick().catch(() => {});
    }, KEEPALIVE_CHECK_MS).unref();
  }
}

module.exports = { EdistribucionSession };
