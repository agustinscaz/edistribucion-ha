# Changelog

## 1.1.8

- Recuperación automática ante `apex_access_denied` (dic-2026: e-distribución denegó las clases Apex a sesiones válidas durante días y las pausas de 6 h lo alargaban): reintento con login nuevo a los ~30 min, luego 1 h y después cada 2 h (antes 6 h). Si la denegación dura más de 2 h se descarta `/data/session.json` y se hace un login limpio; si dura más de 6 h el proceso termina y el watchdog del Supervisor (`watchdog` en config.yaml) lo relanza en blanco. Todo queda en el log.
- `/status` expone `last_ok`, `consecutive_failures` y `last_error` (además de `apexPaused`).

## 1.1.7

- Login: navegador y contexto nuevos y vacíos en cada login; `aura.token`/`aura.context` del POST de `getLoginInfo` (sin interceptar por CDP); las llamadas HTTP llevan el User-Agent del Chromium real.
- Contratos desde `WP_Measure_v3_CTRL.getListCups` (activo = `Status__c` "3" o sin fecha de fin); la página de certificados queda como respaldo para cupsId/dirección.
- Consumo con `WP_Measure_v3_CTRL` (`getInfo` ← `c:WP_Measure_Detail_v4`, `getChartPointsByRange` ← `c:WP_Measure_Detail_Filter_By_Dates_v3`, página `/s/wp-measure-detail-v4`), sin `authPetId`; si e-distribución la rechaza, se usa `WP_Measure_CTRL`. Un día con alguna hora sin dato válido (`valid:false` o sin muestra) no se publica: no entra en `dailyTotals` ni en `hourlyByDate` y se lista en `partialDays` con sus horas válidas.
- Acceso Apex denegado: como mucho un relogin cada 6 h y, si sigue, pausa de 6 h por tipo de dato y contrato sin llamar al portal. Nuevo `/status` (JSON) y `retry_after` en el 422.
- Log de diagnóstico tras el login (versión de Chromium, ids abreviados, origen del contexto y de los contratos) y mensaje completo de la clase en los errores.
- Nunca se llama a acciones de contador/ICP/reconexión (bloqueado en `callAuraAction`).
- `tools/check-login.js`: prueba la lógica real fuera de HA sin imprimir secretos.
