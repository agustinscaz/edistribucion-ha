"""Relleno de histórico en el Dashboard de Energía usando la Statistics API del recorder.

Se ejecuta al configurar cada suministro Y una vez al día en cada ciclo del coordinator (ver
coordinator._async_backfill_statistics_if_needed), usando el consumo mensual ya disponible, para
que el Dashboard de Energía no empiece con el gráfico vacío y los meses nuevos se rellenen solos
aunque Home Assistant lleve semanas sin reiniciarse. Es idempotente (mismo statistic_id + misma
fecha se sobrescribe, no se duplica), así que es seguro llamarlo tantas veces como haga falta.

Esta es la parte más "avanzada" de toda la integración (la Statistics API del recorder no es
trivial y ha cambiado de forma sutil entre versiones de Home Assistant) — por eso todo aquí está
envuelto en manejo de errores generoso: si falla, se registra un aviso y la integración sigue
funcionando con normalidad (solo te quedas sin el relleno retroactivo, no sin los sensores).
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta

from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .costs import energy_cost_configured, estimate_energy_cost, power_cost, surplus_compensation_value

_LOGGER = logging.getLogger(__name__)


def _parse_day(date_str: str) -> datetime:
    """'DD/MM/YYYY' -> medianoche UTC de ese día (los external statistics quieren tz-aware)."""
    naive_midnight = datetime.strptime(date_str, "%d/%m/%Y").replace(hour=0, minute=0, second=0, microsecond=0)
    return dt_util.as_utc(dt_util.as_local(naive_midnight))


def _leading_hour(hour_label: str) -> int | None:
    """'13 - 14 h' -> 13 (el formato de hora que usa el add-on en hourlyByDate)."""
    match = re.match(r"(\d+)", hour_label or "")
    return int(match.group(1)) if match else None


def _parse_hour(date_str: str, hour: int) -> datetime:
    """'DD/MM/YYYY' + hora (0-23) -> ese instante en UTC, tz-aware."""
    naive = datetime.strptime(date_str, "%d/%m/%Y").replace(hour=hour, minute=0, second=0, microsecond=0)
    return dt_util.as_utc(dt_util.as_local(naive))


def _hourly_points(month_data: dict, field: str) -> list[tuple[datetime, float]] | None:
    """Un punto por HORA a partir de `hourlyByDate` — más granular que un punto por día. None si
    no hay datos horarios (para que el llamador haga fallback a `_daily_points`)."""
    hourly = month_data.get("hourlyByDate")
    if not hourly:
        return None
    points: list[tuple[datetime, float]] = []
    for date_str, hours in hourly.items():
        for h in hours:
            hour = _leading_hour(h.get("hour", ""))
            if hour is None or hour > 23:  # "24 - 25 h": 25.ª hora del día del cambio de hora (otoño); ya está contada en su "02 - 03 h"
                continue
            points.append((_parse_hour(date_str, hour), h.get(field) or 0.0))
    return points or None


def _daily_points(month_data: dict, field: str) -> list[tuple[datetime, float]] | None:
    """Un punto por DÍA a partir de `dailyTotals` — usado si no hay `hourlyByDate` disponible."""
    days = month_data.get("dailyTotals")
    if not days:
        return None
    return [(_parse_day(day["date"]), day.get(field) or 0.0) for day in days]


def _merge_duplicate_starts(points: list[tuple[datetime, float]]) -> list[tuple[datetime, float]]:
    """Combina en un único punto (sumando su valor) los que comparten el mismo `start` exacto tras
    convertir a UTC — puede pasar en el día de 25 horas del cambio de horario de octubre (issue
    #15): "02 - 03 h" ocurre DOS veces esa noche en horario local real, y `_parse_hour` (sin `fold`
    para desambiguar) mapea ambas al MISMO instante UTC. Sin este merge, dos `StatisticData` con
    idéntico `start` competirían por la misma fila al escribirse (el recorder hace upsert por
    (statistic_id, start)) — la segunda pisaría a la primera en vez de sumarse, perdiendo esa
    energía del total. Se ordena aquí (no antes) porque el propio merge ya deja como salida una
    lista sin duplicados y ordenada, lista para acumular `running_total`."""
    merged: dict[datetime, float] = {}
    for start, value in points:
        merged[start] = merged.get(start, 0.0) + value
    return sorted(merged.items())


def months_back(base: datetime, n: int) -> list[datetime]:
    """Los `n` meses hasta `base` (incluido su propio mes), como el día 1 de cada uno, en orden
    CRONOLÓGICO (el más antiguo primero) — usado por el servicio de relleno de histórico completo
    (ver __init__.py). El orden importa: para que el arrastre de sum entre meses (ver
    `_carry_over_sum`) quede bien encadenado, hay que rellenar los meses de más antiguo a más
    reciente, nunca al revés ni salteados."""
    results = []
    year, month = base.year, base.month
    for _ in range(n):
        results.append(base.replace(year=year, month=month, day=1))
        month -= 1
        if month == 0:
            month = 12
            year -= 1
    results.reverse()
    return results


def month_reference_dates(month_start: datetime, today: datetime) -> list[str]:
    """Fechas FINALES de ventana para pedir un mes natural completo al add-on.

    `range=3` devuelve los 30 días que TERMINAN en la fecha pasada (no el mes de esa fecha). Pasar el
    día 1 (lo que hacía `rellenar_historico` hasta 1.32.x) traía el mes ANTERIOR y dejaba el mes en
    curso sin rellenar desde el día 2 (hueco del 13 al 16-dic-2026). Se usa el último día del mes (o
    hoy, si es el mes en curso) y, si la ventana de 30 días no llega al día 1 (meses de 31 días), el
    propio día 1 como segunda ventana."""
    first = month_start.replace(day=1)
    nxt = first.replace(year=first.year + (first.month == 12), month=first.month % 12 + 1)
    last_day = (nxt - timedelta(days=1)).day
    ref_day = min(today.day, last_day) if (today.year, today.month) == (first.year, first.month) else last_day
    refs = [first.replace(day=ref_day).strftime("%Y-%m-%d")]
    if ref_day > 30:
        refs.append(first.strftime("%Y-%m-%d"))
    return refs


def merge_month_windows(windows: list[dict], month_start: datetime) -> dict | None:
    """Une varias ventanas del add-on y se queda SOLO con los días del mes natural pedido, sin
    solapes (el relleno acumula `sum` en orden y un día repetido se contaría dos veces)."""
    suffix = f"/{month_start.month:02d}/{month_start.year}"
    hourly: dict = {}
    daily: dict = {}
    for w in windows:
        for date_str, hours in (w.get("hourlyByDate") or {}).items():
            if date_str.endswith(suffix):
                hourly[date_str] = hours
        for d in w.get("dailyTotals") or []:
            if str(d.get("date", "")).endswith(suffix):
                daily[d["date"]] = d
    if not hourly and not daily:
        return None
    key = lambda x: datetime.strptime(x, "%d/%m/%Y")  # noqa: E731
    return {
        "hourlyByDate": {k: hourly[k] for k in sorted(hourly, key=key)},
        "dailyTotals": [daily[k] for k in sorted(daily, key=key)],
    }


def _carry_over_sum(last_saved: tuple[datetime, float] | None, first_point_start: datetime) -> float:
    """Con qué `sum` arrancar el `running_total` de ESTA llamada.

    `month_data` (ver coordinator.py) es siempre el mes EN CURSO — nunca el histórico completo —
    así que reconstruir el `sum` desde 0 en cada llamada solo es correcto la primera vez que se
    crea el statistic_id. El resto de veces hay que arrastrar el `sum` acumulado hasta el cierre
    del mes anterior (`last_saved`, ver `_async_last_saved_stat_before` — busca el último punto
    ESTRICTAMENTE ANTERIOR al primero que se va a (re)escribir ahora, no "lo último guardado en
    general": a partir del segundo día del mes en curso, "lo último guardado en general" ya sería
    una hora de este mismo mes, no el cierre del anterior — usarlo como ancla duplicaría el
    arrastre en cada re-ejecución dentro del mismo mes).

    Como `last_saved` ya viene filtrado a "estrictamente anterior" por la propia consulta, esta
    comprobación es solo un cinturón de seguridad, no la lógica principal."""
    if last_saved is not None and last_saved[0] < first_point_start:
        return last_saved[1]
    return 0.0


_RECENT_WINDOW = timedelta(days=40)  # más que un mes de margen — ver _async_last_saved_stat_before

# statistic_id para los que ya se avisó (una vez, ver async_backfill_energy_statistics) de que el
# arrastre de sum entre meses aplicó — para poder confirmar desde el log que funcionó en un cambio
# de mes real, sin repetir el mismo aviso en cada ciclo diario dentro del mismo mes. Se reinicia en
# cada arranque de Home Assistant (a propósito: así se reconfirma tras un reinicio a mitad de mes).
_carry_over_logged: set[str] = set()


async def _query_last_before(hass: HomeAssistant, statistic_id: str, start_time: datetime, before: datetime) -> tuple[datetime, float] | None:
    """(inicio, sum) del último punto guardado en [start_time, before), o None si no hay ninguno.
    Consulta BLOQUEANTE a la base de datos del recorder, se ejecuta en su executor."""
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.statistics import statistics_during_period

    def _query() -> tuple[datetime, float] | None:
        result = statistics_during_period(
            hass,
            start_time=start_time,
            end_time=before,
            statistic_ids={statistic_id},
            period="hour",
            units=None,
            types={"sum"},
        )
        rows = result.get(statistic_id)
        if not rows:
            return None
        last = rows[-1]  # ordenados ascendente por start — el último es el más reciente antes de `before`
        start = last["start"]
        if isinstance(start, (int, float)):  # timestamp UNIX crudo, no datetime (según versión de HA)
            start = dt_util.utc_from_timestamp(start)
        return start, last["sum"]

    return await get_instance(hass).async_add_executor_job(_query)


async def _async_last_saved_stat_before(hass: HomeAssistant, statistic_id: str, before: datetime) -> tuple[datetime, float] | None:
    """(inicio, sum) del último punto ya guardado ESTRICTAMENTE ANTERIOR a `before`, o None si no
    hay ninguno (primera vez que se crea el statistic_id).

    A propósito NO se usa `get_last_statistics` (da "el último punto guardado en general", sin
    importar cuándo — bug real: a partir del segundo día del mes en curso ese "último punto" ya es
    una hora de ESTE MISMO MES, reescrita el día anterior, no el cierre del mes pasado; usarlo como
    ancla duplicaba el arrastre en cada re-ejecución del mismo mes). `statistics_during_period` sí
    acepta `end_time` (exclusivo) para acotar la búsqueda a "antes de donde voy a escribir ahora",
    sin importar qué día del mes sea este run.

    Se busca primero en los últimos `_RECENT_WINDOW` (margen de sobra sobre un mes) en vez de desde
    el principio de los tiempos — con años de histórico externo por hora, traer TODO el histórico
    solo para quedarse con el último punto es un escaneo/transferencia innecesaria en el caso normal
    (el punto que buscamos casi siempre es de ayer). Si esa ventana reciente no tiene nada (p.ej.
    Home Assistant estuvo apagado semanas seguidas a caballo de un cambio de mes, o incluso meses),
    se repite sin límite de ventana — sin este fallback, un hueco así perdería en silencio el
    arrastre real en vez de solo tardar un poco más esa vez."""
    recent = await _query_last_before(hass, statistic_id, before - _RECENT_WINDOW, before)
    if recent is not None:
        return recent
    return await _query_last_before(hass, statistic_id, dt_util.utc_from_timestamp(0), before)


async def _async_days_with_existing_stats(hass: HomeAssistant, statistic_id: str, start: datetime, end: datetime) -> set:
    """Días (fecha LOCAL) que YA tienen alguna estadística guardada para `statistic_id` dentro de
    [start, end] — usado por `async_backfill_derived_daily_statistics` para no pisar días con
    polling normal al rellenar huecos. Consulta BLOQUEANTE al recorder, se ejecuta en su executor."""
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.statistics import statistics_during_period

    def _query() -> set:
        result = statistics_during_period(hass, start_time=start, end_time=end, statistic_ids={statistic_id}, period="hour", units=None, types={"sum"})
        days = set()
        for row in result.get(statistic_id) or []:
            row_start = row["start"]
            if isinstance(row_start, (int, float)):
                row_start = dt_util.utc_from_timestamp(row_start)
            days.add(dt_util.as_local(row_start).date())
        return days

    return await get_instance(hass).async_add_executor_job(_query)


async def async_backfill_derived_daily_statistics(
    hass: HomeAssistant,
    entity_id: str,
    unit: str | None,
    unit_class: str | None,
    day_values: list[tuple[datetime, float]],
) -> None:
    """Rellena las estadísticas de UN sensor "_hoy" ya existente (identificado por su `entity_id`
    real) para los días de `day_values` (cronológico, un punto DIARIO ya calculado con la MISMA
    fórmula que usa `native_value` del sensor, a partir de `hourlyByDate` del mes en curso) que se
    hayan quedado sin NINGUNA estadística — típicamente un corte de sesión con el add-on caído
    varios días seguidos (issue #20): el dato en sí seguía disponible al recuperarse, pero nada
    volvía a mirar atrás para reconstruir el histórico de esos sensores.

    Son estadísticas del propio sensor (`source="recorder"`, `statistic_id` = su `entity_id`), a
    diferencia de `async_backfill_energy_statistics` (estadísticas EXTERNAS aparte, para el Panel de
    Energía). A propósito NO es idempotente como esa: si un día YA tiene algún dato (aunque sea
    parcial), se deja intacto, para no sustituir el histórico horario real que capturó el propio
    polling de Home Assistant por un único punto diario más basto — solo entra en juego para huecos
    completos (el add-on estuvo caído el día entero)."""
    if not day_values:
        return
    if "recorder" not in hass.config.components:
        return

    try:
        from homeassistant.components.recorder.models import StatisticData, StatisticMetaData
        from homeassistant.components.recorder.statistics import async_import_statistics
    except ImportError as err:  # el recorder no está disponible en esta instalación
        _LOGGER.debug("Recorder/Statistics API no disponible, sin relleno de histórico de %s: %s", entity_id, err)
        return

    try:
        from homeassistant.components.recorder.models import StatisticMeanType

        mean_type_kwargs: dict = {"mean_type": StatisticMeanType.NONE}
    except ImportError:
        mean_type_kwargs = {"has_mean": False}

    try:
        existing_days = await _async_days_with_existing_stats(hass, entity_id, day_values[0][0], dt_util.utcnow())
        missing = [(start, value) for start, value in day_values if start.date() not in existing_days]
        if not missing:
            return

        try:
            last_saved = await _async_last_saved_stat_before(hass, entity_id, missing[0][0])
        except Exception as err:  # noqa: BLE001 — sin poder leerlo, se asume "sin dato previo" (0.0)
            _LOGGER.warning("No se pudo leer el último sum guardado de %s (relleno diario): %s", entity_id, err)
            last_saved = None
        running_total = _carry_over_sum(last_saved, missing[0][0])

        stats: list[StatisticData] = []
        for start, value in missing:
            running_total += value
            stats.append(StatisticData(start=start, sum=running_total, state=value))

        metadata = StatisticMetaData(
            **mean_type_kwargs,
            has_sum=True,
            name=None,
            source="recorder",
            statistic_id=entity_id,
            unit_class=unit_class,
            unit_of_measurement=unit,
        )
        async_import_statistics(hass, metadata, stats)
        _LOGGER.info("Backfill de %d día(s) sin estadísticas para %s", len(missing), entity_id)
    except Exception as err:  # noqa: BLE001 — un fallo aquí no debe romper el ciclo del coordinator
        _LOGGER.warning("No se pudo rellenar el histórico diario de %s: %s", entity_id, err)


async def async_backfill_energy_statistics(
    hass: HomeAssistant,
    cups: str,
    month_data: dict | None,
    *,
    carry_over: dict[str, float] | None = None,
) -> None:
    """`carry_over`, si se pasa, es un dict mutable {statistic_id: running_total} que el llamador
    reutiliza entre llamadas SUCESIVAS y CRONOLÓGICAS para el mismo CUPS (ver el servicio
    `rellenar_historico` en __init__.py, que procesa varios meses seguidos del mismo suministro).

    Por qué: `async_add_external_statistics` ENCOLA la escritura en el hilo del recorder, no
    espera a que se confirme en la base de datos antes de devolver el control. Sin `carry_over`,
    cada llamada relee de la base el `sum` del mes anterior (`_async_last_saved_stat_before`) para
    saber por dónde arrastrar — si esa lectura ocurre antes de que el recorder haya terminado de
    escribir la llamada anterior (nada lo garantiza; no hay pausa entre iteraciones del bucle de
    `rellenar_historico`), el arrastre saldría mal, con el mismo síntoma que el bug de #8 (caída
    espuria del `sum`) pero por una causa distinta (issue #10). Con `carry_over`, el
    `running_total` final de cada mes se guarda en memoria y se reutiliza directamente en la
    siguiente llamada para ese mismo `statistic_id` — sin depender en absoluto de que el recorder
    ya haya persistido nada. El ciclo diario normal del coordinator (una sola llamada, sin bucle)
    sigue sin pasar `carry_over` y sigue leyendo de la base como siempre — ahí no hay ninguna
    llamada "siguiente" con la que pudiera competir."""
    if not month_data or not (month_data.get("hourlyByDate") or month_data.get("dailyTotals")):
        return
    if "recorder" not in hass.config.components:
        return

    try:
        from homeassistant.components.recorder.models import StatisticData, StatisticMetaData
        from homeassistant.components.recorder.statistics import async_add_external_statistics
    except ImportError as err:  # el recorder no está disponible en esta instalación
        _LOGGER.debug("Recorder/Statistics API no disponible, sin relleno de histórico: %s", err)
        return

    try:
        # `has_mean` está deprecado a favor de `mean_type` (HA 2026.11) — pero mean_type no existe
        # en versiones más antiguas que las mínimas soportadas (ver hacs.json), así que se usa si
        # está disponible y si no se cae al campo viejo.
        from homeassistant.components.recorder.models import StatisticMeanType

        mean_type_kwargs: dict = {"mean_type": StatisticMeanType.NONE}
    except ImportError:
        mean_type_kwargs = {"has_mean": False}

    for flow, field, label in (
        ("imported", "importedKwh", "importada"),
        ("exported", "exportedKwh", "exportada"),
    ):
        try:
            points = _hourly_points(month_data, field) or _daily_points(month_data, field)
            if not points:
                continue
            points = _merge_duplicate_starts(points)

            statistic_id = f"{DOMAIN}:{cups.lower()}_{flow}_energy"
            if carry_over is not None and statistic_id in carry_over:
                running_total = carry_over[statistic_id]
            else:
                try:
                    last_saved = await _async_last_saved_stat_before(hass, statistic_id, points[0][0])
                except Exception as err:  # noqa: BLE001 — sin poder leerlo, se asume "sin dato previo" (0.0)
                    _LOGGER.warning("No se pudo leer el último sum guardado de %s (%s): %s", cups, flow, err)
                    last_saved = None
                running_total = _carry_over_sum(last_saved, points[0][0])

                if last_saved is not None and statistic_id not in _carry_over_logged:
                    _LOGGER.info(
                        "Arrastrando sum=%.3f de %s (%s) desde antes de %s",
                        last_saved[1],
                        cups,
                        flow,
                        points[0][0].isoformat(),
                    )
                    _carry_over_logged.add(statistic_id)

            stats: list[StatisticData] = []
            for start, value in points:
                running_total += value
                stats.append(StatisticData(start=start, sum=running_total, state=value))

            metadata = StatisticMetaData(
                **mean_type_kwargs,
                has_sum=True,
                name=f"e-distribución {cups} — energía {label}",
                source=DOMAIN,
                statistic_id=statistic_id,
                # HA 2026.12 exige unit_class en las estadísticas (antes se deducía): "energy" para kWh.
                unit_class="energy",
                unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            )
            async_add_external_statistics(hass, metadata, stats)
            if carry_over is not None:
                carry_over[statistic_id] = running_total
        except Exception as err:  # noqa: BLE001 — un fallo aquí no debe romper el arranque de la integración
            _LOGGER.warning("No se pudo rellenar el histórico de %s (%s): %s", cups, flow, err)


def _cost_days(month_data: dict) -> list[tuple[datetime, dict, float, float]]:
    """Un día por entrada de `hourlyByDate` (orden cronológico): (inicio del día en UTC, ESE
    bloque horario envuelto como fuente para `estimate_energy_cost`/`cost_breakdown`, kWh
    importados, kWh exportados). Sin `hourlyByDate` no hay nada que hacer para tramos/pvpc
    (necesitan el desglose por hora) — mismo límite que ya tiene `_async_backfill_derived_for_cups`
    en coordinator.py."""
    hourly = month_data.get("hourlyByDate") or {}
    if not hourly:
        return []
    days = []
    for date_str in sorted(hourly, key=lambda d: datetime.strptime(d, "%d/%m/%Y")):
        hours = hourly[date_str]
        imported_kwh = sum(h.get("importedKwh") or 0 for h in hours)
        exported_kwh = sum(h.get("exportedKwh") or 0 for h in hours)
        days.append((_parse_day(date_str), {"hourlyByDate": {date_str: hours}}, imported_kwh, exported_kwh))
    return days


async def _async_write_cost_statistic(
    hass: HomeAssistant,
    *,
    cups: str,
    metric: str,
    label: str,
    points: list[tuple[datetime, float]],
    mean_type_kwargs: dict,
    carry_over: dict[str, float] | None,
) -> None:
    from homeassistant.components.recorder.models import StatisticData, StatisticMetaData
    from homeassistant.components.recorder.statistics import async_add_external_statistics

    statistic_id = f"{DOMAIN}:{cups.lower()}_{metric}"
    if carry_over is not None and statistic_id in carry_over:
        running_total = carry_over[statistic_id]
    else:
        try:
            last_saved = await _async_last_saved_stat_before(hass, statistic_id, points[0][0])
        except Exception as err:  # noqa: BLE001 — sin poder leerlo, se asume "sin dato previo" (0.0)
            _LOGGER.warning("No se pudo leer el último sum guardado de %s (%s): %s", cups, metric, err)
            last_saved = None
        running_total = _carry_over_sum(last_saved, points[0][0])
        if last_saved is not None and statistic_id not in _carry_over_logged:
            _LOGGER.info(
                "Arrastrando sum=%.4f de %s (%s) desde antes de %s", last_saved[1], cups, metric, points[0][0].isoformat()
            )
            _carry_over_logged.add(statistic_id)

    stats: list[StatisticData] = []
    for start, value in points:
        running_total += value
        stats.append(StatisticData(start=start, sum=running_total, state=value))

    metadata = StatisticMetaData(
        **mean_type_kwargs,
        has_sum=True,
        name=f"e-distribución {cups} — {label}",
        source=DOMAIN,
        statistic_id=statistic_id,
        unit_class=None,  # moneda: sin conversor de unidades
        unit_of_measurement="EUR",
    )
    async_add_external_statistics(hass, metadata, stats)
    if carry_over is not None:
        carry_over[statistic_id] = running_total


async def async_backfill_cost_statistics(
    hass: HomeAssistant,
    cups: str,
    sp: dict,
    month_data: dict | None,
    pvpc_prices: dict[str, dict[str, float]],
    *,
    carry_over: dict[str, float] | None = None,
) -> None:
    """Como `async_backfill_energy_statistics`, pero para estadísticas EXTERNAS en EUR: coste de
    energía, término de potencia y compensación de excedentes — issue #27, para que el acumulado
    del año (`coordinator.year_to_date_completed_months`) pueda sumar `change` de estas
    estadísticas para los meses ya cerrados, en vez de volver a pedirle el histórico a
    e-distribución (que solo retiene granularidad diaria ~1-2 meses hacia atrás, ver issue #25).

    Por qué estadísticas EXTERNAS propias y no las del propio sensor "_hoy" (`sensor.<cups>_
    coste_estimado_hoy`, `_termino_de_potencia_hoy`, etc.): esos sensores usaban `state_class=TOTAL`
    SIN `last_reset` (desde la v1.31.26, issue #32, los diarios ya lo llevan, pero se mantienen estas
    estadísticas externas porque se reescriben con las correcciones retroactivas), y leyendo `compile_statistics` en
    `homeassistant/components/sensor/recorder.py` se confirma que esa combinación NO compensa el
    reseteo diario a medianoche — sin un reset explícito, el reset solo se detecta la PRIMERA vez
    que se compilan estadísticas para ese sensor; a partir de ahí, cada bajada (incluida la de
    medianoche) se suma tal cual (`_sum += new_state - old_state`), así que el `sum` resultante
    telescopa a `estado_actual − primer_estado_histórico`, no un acumulado real. Con estadísticas
    EXTERNAS, el `running_total` lo arrastra esta propia integración explícitamente (mismo
    mecanismo ya probado para energía en `async_backfill_energy_statistics`), así que sí acumula
    correctamente entre días y meses.

    Recalcula CADA vez el coste de los días que trae `month_data` (con el `sp` VIGENTE ahora
    mismo) — igual que ya hacen los sensores `_mes`, que tampoco recuerdan precios antiguos si las
    Opciones cambian a mitad de mes; un mes que ya salió de la ventana de `month_data` de
    e-distribución deja de recalcularse y su `sum` queda fijo para siempre (igual que ya pasa con
    la energía). Se salta por completo la métrica que no esté configurada para este CUPS (tarifa
    fija sin precio, sin término de potencia, sin compensación de excedentes activada) — para no
    acumular una estadística permanente a puro cero."""
    if not month_data or not month_data.get("hourlyByDate"):
        return
    if "recorder" not in hass.config.components:
        return

    try:
        from homeassistant.components.recorder.models import StatisticMeanType

        mean_type_kwargs: dict = {"mean_type": StatisticMeanType.NONE}
    except ImportError:
        mean_type_kwargs = {"has_mean": False}

    days = _cost_days(month_data)
    if not days:
        return

    if energy_cost_configured(sp):
        try:
            points = [
                (day_start, (estimate_energy_cost(sp, imported_kwh, day_source, pvpc_prices) or {}).get("total") or 0.0)
                for day_start, day_source, imported_kwh, _exported_kwh in days
            ]
            await _async_write_cost_statistic(
                hass,
                cups=cups,
                metric="energy_cost",
                label="coste de energía",
                points=points,
                mean_type_kwargs=mean_type_kwargs,
                carry_over=carry_over,
            )
        except Exception as err:  # noqa: BLE001 — un fallo aquí no debe romper el ciclo del coordinator
            _LOGGER.warning("No se pudo rellenar el histórico de coste de energía de %s: %s", cups, err)

    if power_cost(sp) > 0:
        try:
            daily_power_cost = power_cost(sp)
            points = [(day_start, daily_power_cost) for day_start, _source, _imp, _exp in days]
            await _async_write_cost_statistic(
                hass,
                cups=cups,
                metric="power_cost",
                label="término de potencia",
                points=points,
                mean_type_kwargs=mean_type_kwargs,
                carry_over=carry_over,
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("No se pudo rellenar el histórico de término de potencia de %s: %s", cups, err)

    if sp.get("surplus_compensation") and sp.get("surplus_price"):
        try:
            points = [
                (day_start, surplus_compensation_value(sp, exported_kwh) or 0.0) for day_start, _source, _imp, exported_kwh in days
            ]
            await _async_write_cost_statistic(
                hass,
                cups=cups,
                metric="surplus_compensation",
                label="compensación de excedentes",
                points=points,
                mean_type_kwargs=mean_type_kwargs,
                carry_over=carry_over,
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("No se pudo rellenar el histórico de compensación de excedentes de %s: %s", cups, err)
