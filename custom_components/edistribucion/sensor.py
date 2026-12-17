"""Sensores de e-distribución: importado/exportado (hoy/semana/mes), potencia contratada y coste
estimado (con desglose por tramo, importado y exportado)."""

from __future__ import annotations

from datetime import date, datetime, timedelta

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, UnitOfEnergy, UnitOfPower
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import DOMAIN, TARIFF_FIJA, TARIFF_PVPC, TARIFF_TRAMOS, TARIFF_TYPES
from .coordinator import EdistribucionCoordinator
from .costs import (
    LLANO,
    PUNTA,
    VALLE,
    apply_iee,
    apply_iva,
    average_price_per_kwh,
    cost_breakdown,
    current_period,
    energy_cost_configured as _energy_cost_configured,
    estimate_cost_as_tariff,
    estimate_energy_cost,
    next_period_change,
    power_cost,
    self_consumption_ratio,
    surplus_compensation_value,
    tramo_prices_today,
)
from .device import hub_device_info
from .esios import DEFAULT_PVPC_ZONE

_TARIFF_LABELS = {TARIFF_FIJA: "fija", TARIFF_TRAMOS: "tramos", TARIFF_PVPC: "pvpc"}

# Hora legal española con la que se calculan los periodos de la 2.0TD. Se usa la zona horaria de
# Home Assistant si es una de las españolas (Canarias aplica el horario de tramos en SU hora local);
# con cualquier otra (p.ej. HA configurado en UTC por error), Europe/Madrid.
_SPANISH_TIME_ZONES = {"Europe/Madrid", "Atlantic/Canary", "Africa/Ceuta"}
_DEFAULT_TARIFF_TIME_ZONE = "Europe/Madrid"


def _tariff_now() -> datetime:
    """Ahora mismo en la hora local española (ver `_SPANISH_TIME_ZONES`)."""
    now = dt_util.now()
    tz = dt_util.DEFAULT_TIME_ZONE
    if str(getattr(tz, "key", tz)) not in _SPANISH_TIME_ZONES:
        tz = dt_util.get_time_zone(_DEFAULT_TARIFF_TIME_ZONE)
    return now.astimezone(tz)


def _sp_without_holidays(sp: dict) -> dict:
    """Los sensores de "tramo ahora" solo tratan sábado y domingo como valle: los festivos entre
    semana cuentan como laborables (decisión del mantenedor, v1.32.0), aunque el CUPS tenga una
    región de festivos configurada para el desglose histórico de costes."""
    return {**sp, "holiday_region": None}


class _ClockRefreshMixin:
    """Reescribe el estado a cada hora en punto, sin esperar al siguiente sondeo del coordinator.

    Para sensores cuyo valor depende de la HORA (periodo tarifario vigente, precio PVPC de la hora
    en curso, próximo cambio de tramo) y no de los datos descargados: antes solo cambiaban cuando
    llegaba un sondeo (cada `scan_interval`), así que el cambio de tramo podía llegar hasta 15 min
    tarde. Todos los cambios de periodo de la 2.0TD (y de precio PVPC) caen en hora en punto, así
    que basta un disparo horario; si el estado no cambia, Home Assistant no registra nada nuevo."""

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(async_track_time_change(self.hass, self._async_clock_tick, minute=0, second=0))

    @callback
    def _async_clock_tick(self, _now: datetime) -> None:
        self.async_write_ha_state()


def _latest_daily_total(consumption: dict | None) -> dict | None:
    """El add-on devuelve varios días (dailyTotals, DD/MM/YYYY) — nos quedamos con el más reciente."""
    if not consumption or not consumption.get("dailyTotals"):
        return None
    return max(
        consumption["dailyTotals"],
        key=lambda d: datetime.strptime(d["date"], "%d/%m/%Y"),
    )


def _latest_day_hourly(consumption: dict | None) -> dict | None:
    """Como `_latest_daily_total` pero con el `hourlyByDate` recortado solo al día más reciente —
    para que el coste "de hoy" no incluya el día extra que trae de más el consumo por defecto."""
    if not consumption or not consumption.get("hourlyByDate"):
        return None
    latest_date = max(consumption["hourlyByDate"], key=lambda d: datetime.strptime(d, "%d/%m/%Y"))
    return {"hourlyByDate": {latest_date: consumption["hourlyByDate"][latest_date]}}


def _second_latest_daily_total(month: dict | None) -> dict | None:
    """El día INMEDIATAMENTE ANTERIOR al más reciente de `dailyTotals` de un bundle "mes" — a
    diferencia de `_latest_daily_total` sobre `consumption` (que puede ser "hoy" sin procesar
    todavía, ver issue #26), este se apoya en `month` (que sí incluye la fecha de hoy con ceros
    cuando no está procesada) para aterrizar de forma fiable en un día YA CERRADO, sin depender de
    que el add-on ya tenga datos reales de hoy."""
    if not month or not month.get("dailyTotals"):
        return None
    days = sorted(month["dailyTotals"], key=lambda d: datetime.strptime(d["date"], "%d/%m/%Y"), reverse=True)
    return days[1] if len(days) > 1 else None


def _second_latest_day_hourly(month: dict | None) -> dict | None:
    """Como `_second_latest_daily_total` pero con `hourlyByDate` recortado solo a ese día."""
    if not month or not month.get("hourlyByDate"):
        return None
    dates = sorted(month["hourlyByDate"], key=lambda d: datetime.strptime(d, "%d/%m/%Y"), reverse=True)
    if len(dates) < 2:
        return None
    date = dates[1]
    return {"hourlyByDate": {date: month["hourlyByDate"][date]}}


def _today_date_attributes(consumption: dict | None) -> dict:
    """Fecha real (DD/MM/YYYY) del día que devuelve `consumption` (sin `range`, el que alimenta los
    sensores "_hoy"). Issue #26: cuando e-distribución todavía no ha procesado el día en curso, el
    add-on no lo señala con un valor vacío (como sí hacen `week`/`month`, que incluyen la fecha de
    hoy con ceros) — en su lugar devuelve directamente el último día CERRADO con datos reales, sin
    ninguna marca de que es un día distinto. Este atributo permite distinguir desde HA "esto es hoy
    en vivo" de "esto es el último día cerrado, probablemente ayer", sin tener que activar logs."""
    day = _latest_daily_total(consumption)
    if not day:
        return {}
    return {"fecha_real": day["date"]}


def _local_day_start(date_str: str | None) -> datetime | None:
    """'DD/MM/YYYY' -> las 00:00 LOCALES de ese día (tz-aware), o None si no hay fecha válida."""
    if not date_str:
        return None
    try:
        day = datetime.strptime(date_str, "%d/%m/%Y").date()
    except ValueError:
        return None
    return dt_util.start_of_local_day(day)


class _DayDataLastResetMixin:
    """`last_reset` de los sensores DIARIOS ("_hoy", "_ayer", tramos de hoy): el inicio del día local
    AL QUE PERTENECEN LOS DATOS que muestra el sensor (`fecha_real`), no el del reloj.

    Sin `last_reset`, `state_class=TOTAL` hace que el motor de estadísticas de HA vea la vuelta a un
    valor bajo del día siguiente como un descenso real (consumo negativo; issue #32), y el panel de
    Energía sale con sumas absurdas. Con `last_reset` HA abre un ciclo nuevo y suma el valor nuevo
    desde 0 (ver `homeassistant/components/sensor/recorder.py`, compile_statistics).

    Por qué la fecha de los datos y no la medianoche del reloj: e-distribución publica con retraso
    (el sensor puede seguir mostrando el último día cerrado horas después de medianoche, #26) y
    revisa valores ya publicados. Atando `last_reset` al día de los datos, una corrección dentro del
    mismo día NO abre ciclo nuevo (HA la aplica como delta del mismo ciclo, que es lo correcto) y el
    ciclo nuevo empieza justo cuando el sensor pasa de verdad a otro día.

    El mixin va ANTES de `_EdistribucionBaseSensor` en las bases para que su `last_reset` gane."""

    @property
    def _reset_date_str(self) -> str | None:
        day = _latest_daily_total(self._bundle.get("consumption"))
        return day["date"] if day else None

    @property
    def last_reset(self) -> datetime | None:
        return _local_day_start(self._reset_date_str)


class _CalendarDayLastResetMixin:
    """`last_reset` = inicio del día local natural. Para sensores cuyo valor es fijo por día y no
    depende de los datos de e-distribución (término de potencia de hoy): cada día el valor
    "vuelve" y HA debe contarlo como un día nuevo, no como una bajada."""

    @property
    def last_reset(self) -> datetime | None:
        return dt_util.start_of_local_day()


class _YearLastResetMixin:
    """`last_reset` = 1 de enero local del año en curso, para los sensores acumulados `_año`: con él
    el cambio de año se cuenta como ciclo nuevo y no como una caída del acumulado."""

    @property
    def last_reset(self) -> datetime | None:
        return dt_util.start_of_local_day(date(dt_util.now().year, 1, 1))


def _month_range_attributes(month: dict | None) -> dict:
    """Fechas reales (`startDate`/`endDate`, ya devueltas por el add-on en `mapParamsWS_v2`) que
    cubre un bundle "mes" — para poder confirmar desde HA, sin leer código, si `range=3` da el mes
    calendario a la fecha o una ventana rolling de N días (ver issue #21)."""
    if not month:
        return {}
    start, end = month.get("startDate"), month.get("endDate")
    if not start or not end:
        return {}
    return {"rango_real": f"{start} a {end}"}


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    coordinator: EdistribucionCoordinator = hass.data[DOMAIN][entry.entry_id]

    entities: list[SensorEntity] = [
        EdistribucionLastUpdateSensor(coordinator, entry.entry_id),
        EdistribucionNextUpdateSensor(coordinator, entry.entry_id),
        EdistribucionLastDataOkSensor(coordinator, entry.entry_id),
        EdistribucionDataFailuresSensor(coordinator, entry.entry_id),
        EdistribucionLastDataErrorSensor(coordinator, entry.entry_id),
    ]
    for cont_id, bundle in coordinator.data.items():
        sp = bundle["supply_point"]
        entities.append(EdistribucionImportedEnergySensor(coordinator, cont_id, sp))
        entities.append(EdistribucionExportedEnergySensor(coordinator, cont_id, sp))
        for period_key, period_label in (("week", "week"), ("month", "month")):
            entities.append(_EdistribucionPeriodEnergySensor(coordinator, cont_id, sp, period_key, "imported", f"imported_energy_{period_label}"))
            entities.append(_EdistribucionPeriodEnergySensor(coordinator, cont_id, sp, period_key, "exported", f"exported_energy_{period_label}"))
        entities.append(EdistribucionContractedPowerSensor(coordinator, cont_id, sp))
        entities.append(EdistribucionMonthVsLastYearSensor(coordinator, cont_id, sp))
        if _energy_cost_configured(sp):
            entities.append(EdistribucionEstimatedCostTodaySensor(coordinator, cont_id, sp))
            entities.append(EdistribucionEstimatedCostWeekSensor(coordinator, cont_id, sp))
            entities.append(EdistribucionEstimatedCostMonthSensor(coordinator, cont_id, sp))
            entities.append(EdistribucionAveragePriceMonthSensor(coordinator, cont_id, sp))
            entities.append(EdistribucionYearToDateCostSensor(coordinator, cont_id, sp))
        if sp.get("tariff_type") == TARIFF_PVPC:
            entities.append(EdistribucionCurrentPvpcPriceSensor(coordinator, cont_id, sp))
        active_tariff = sp.get("tariff_type") or TARIFF_TRAMOS
        for simulated_tariff in TARIFF_TYPES:
            if simulated_tariff == active_tariff:
                continue  # ya lo cubre el sensor de coste estimado normal, no lo dupliques
            if simulated_tariff == TARIFF_FIJA and not sp.get("fixed_price"):
                continue
            if simulated_tariff == TARIFF_TRAMOS and not (sp.get("price_punta") or sp.get("price_llano") or sp.get("price_valle")):
                continue
            entities.append(EdistribucionSimulatedCostMonthSensor(coordinator, cont_id, sp, simulated_tariff))
        if power_cost(sp) > 0:
            entities.append(EdistribucionPowerCostTodaySensor(coordinator, cont_id, sp))
            entities.append(EdistribucionPowerCostWeekSensor(coordinator, cont_id, sp))
            entities.append(EdistribucionPowerCostMonthSensor(coordinator, cont_id, sp))
            entities.append(EdistribucionPowerCostYearSensor(coordinator, cont_id, sp))
            if _energy_cost_configured(sp):
                entities.append(EdistribucionEstimatedCostTodayWithPowerSensor(coordinator, cont_id, sp))
                entities.append(EdistribucionEstimatedCostWeekWithPowerSensor(coordinator, cont_id, sp))
                entities.append(EdistribucionEstimatedCostMonthWithPowerSensor(coordinator, cont_id, sp))
                entities.append(EdistribucionEstimatedCostYearWithPowerSensor(coordinator, cont_id, sp))
        if sp.get("surplus_compensation") and sp.get("surplus_price"):
            entities.append(EdistribucionSurplusPriceSensor(coordinator, cont_id, sp))
            entities.append(EdistribucionSurplusCompensationTodaySensor(coordinator, cont_id, sp))
            entities.append(EdistribucionSurplusCompensationWeekSensor(coordinator, cont_id, sp))
            entities.append(EdistribucionSurplusCompensationMonthSensor(coordinator, cont_id, sp))
            entities.append(EdistribucionSurplusCompensationYearSensor(coordinator, cont_id, sp))
            if power_cost(sp) > 0 and _energy_cost_configured(sp):
                entities.append(EdistribucionNetBalanceTodaySensor(coordinator, cont_id, sp))
                entities.append(EdistribucionNetBalanceYesterdaySensor(coordinator, cont_id, sp))
                entities.append(EdistribucionNetBalanceWeekSensor(coordinator, cont_id, sp))
                entities.append(EdistribucionNetBalanceMonthSensor(coordinator, cont_id, sp))
                entities.append(EdistribucionNetBalanceYearSensor(coordinator, cont_id, sp))
            for period_key in ("today", "month"):
                for tramo in (PUNTA, LLANO, VALLE):
                    entities.append(_EdistribucionExportTramoSensor(coordinator, cont_id, sp, period_key, tramo, "kwh"))
                    entities.append(_EdistribucionExportTramoSensor(coordinator, cont_id, sp, period_key, tramo, "compensation"))
        if active_tariff == TARIFF_TRAMOS and _energy_cost_configured(sp):
            for period_key in ("today", "month"):
                for tramo in (PUNTA, LLANO, VALLE):
                    entities.append(_EdistribucionTramoSensor(coordinator, cont_id, sp, period_key, tramo, "kwh"))
                    entities.append(_EdistribucionTramoSensor(coordinator, cont_id, sp, period_key, tramo, "cost"))
            entities.append(EdistribucionCurrentTramoPriceSensor(coordinator, cont_id, sp))
            entities.append(EdistribucionNextTramoPeriodChangeSensor(coordinator, cont_id, sp))
        # Sin gate por dato en vivo (issue #11): a diferencia del resto de condiciones de esta
        # función (todas sobre configuración/Opciones, que SÍ disparan un reload al cambiar vía
        # `_async_update_listener`), esta dependía de si YA se había exportado algo en el momento
        # del arranque — un CUPS sin excedente ese día podía quedarse sin estos dos sensores para
        # siempre hasta reiniciar HA a mano, aunque más adelante empezara a exportar (instalar
        # solar, activar una batería...). `self_consumption_ratio` ya maneja bien "nunca exportado"
        # devolviendo 0.0% (no None/crash), así que no hace falta el gate: se crean siempre, igual
        # que imported_energy_today/exported_energy_today.
        entities.append(EdistribucionSelfConsumptionTodaySensor(coordinator, cont_id, sp))
        entities.append(EdistribucionSelfConsumptionMonthSensor(coordinator, cont_id, sp))

    async_add_entities(entities)


class EdistribucionLastUpdateSensor(CoordinatorEntity[EdistribucionCoordinator], SensorEntity):
    """Marca de tiempo de la última vez que se pudo hablar con el add-on sin error."""

    _attr_has_entity_name = True
    entity_description = SensorEntityDescription(
        key="last_update",
        translation_key="last_update",
        device_class=SensorDeviceClass.TIMESTAMP,
    )

    def __init__(self, coordinator: EdistribucionCoordinator, entry_id: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry_id}_last_update"
        self._attr_device_info = hub_device_info(entry_id)

    @property
    def native_value(self):
        return self.coordinator.last_success_time

    @property
    def available(self) -> bool:
        return True


class EdistribucionLastDataOkSensor(CoordinatorEntity[EdistribucionCoordinator], SensorEntity):
    """Última vez que e-distribución devolvió datos de consumo (no solo que el add-on respondiera)."""

    _attr_has_entity_name = True
    entity_description = SensorEntityDescription(
        key="last_data_ok",
        translation_key="last_data_ok",
        device_class=SensorDeviceClass.TIMESTAMP,
    )

    def __init__(self, coordinator: EdistribucionCoordinator, entry_id: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry_id}_last_data_ok"
        self._attr_device_info = hub_device_info(entry_id)

    @property
    def native_value(self):
        return self.coordinator.last_data_ok_time

    @property
    def available(self) -> bool:
        return True


class EdistribucionDataFailuresSensor(CoordinatorEntity[EdistribucionCoordinator], SensorEntity):
    """Actualizaciones seguidas en las que e-distribución no ha dado datos de consumo."""

    _attr_has_entity_name = True
    entity_description = SensorEntityDescription(
        key="data_failures",
        translation_key="data_failures",
        state_class=SensorStateClass.MEASUREMENT,
    )

    def __init__(self, coordinator: EdistribucionCoordinator, entry_id: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry_id}_data_failures"
        self._attr_device_info = hub_device_info(entry_id)

    @property
    def native_value(self):
        return self.coordinator.data_failures

    @property
    def available(self) -> bool:
        return True


class EdistribucionLastDataErrorSensor(CoordinatorEntity[EdistribucionCoordinator], SensorEntity):
    """Mensaje del último fallo de datos (p. ej. acceso Apex denegado); vacío si todo va bien."""

    _attr_has_entity_name = True
    entity_description = SensorEntityDescription(
        key="last_data_error",
        translation_key="last_data_error",
    )

    def __init__(self, coordinator: EdistribucionCoordinator, entry_id: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry_id}_last_data_error"
        self._attr_device_info = hub_device_info(entry_id)

    @property
    def native_value(self):
        return self.coordinator.last_data_error or "Sin errores"

    @property
    def available(self) -> bool:
        return True


class EdistribucionNextUpdateSensor(CoordinatorEntity[EdistribucionCoordinator], SensorEntity):
    """Estimación de cuándo tocará la siguiente actualización (última correcta + intervalo)."""

    _attr_has_entity_name = True
    entity_description = SensorEntityDescription(
        key="next_update",
        translation_key="next_update",
        device_class=SensorDeviceClass.TIMESTAMP,
    )

    def __init__(self, coordinator: EdistribucionCoordinator, entry_id: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry_id}_next_update"
        self._attr_device_info = hub_device_info(entry_id)

    @property
    def native_value(self):
        if not self.coordinator.last_success_time:
            return None
        return self.coordinator.last_success_time + self.coordinator.update_interval

    @property
    def available(self) -> bool:
        return True


class _EdistribucionBaseSensor(CoordinatorEntity[EdistribucionCoordinator], SensorEntity):
    """Sensor de un punto de suministro concreto (identificado por contId)."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: EdistribucionCoordinator, cont_id: str, supply_point: dict) -> None:
        super().__init__(coordinator)
        self._cont_id = cont_id
        cups = supply_point.get("cups", cont_id)
        name = supply_point.get("alias") or f"e-distribución {cups}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, cont_id)},
            name=name,
            manufacturer="e-distribución",
            model=supply_point.get("tariff"),
            via_device=(DOMAIN, coordinator.entry_id),
        )

    @property
    def _bundle(self) -> dict:
        return self.coordinator.data.get(self._cont_id, {})


def _freshness_attributes(coordinator: EdistribucionCoordinator, cont_id: str, flow: str) -> dict:
    """Cuándo cambió por última vez este valor — la curva horaria de e-distribución se publica con
    retraso, así que "hoy" puede quedarse igual varias horas sin que sea un fallo de la integración
    (ver coordinator._track_value_freshness). Permite distinguir eso de un dato realmente atascado
    sin tener que mirar el histórico a mano.

    OJO: `ultimo_cambio` es "cuándo lo detectó por primera vez ESTE coordinator", no "cuándo cambió
    de verdad del lado de e-distribución" — solo hay polling (cada `scan_interval`, minutos), no
    push, así que tiene ese margen de error. Es una COTA INFERIOR de antigüedad ("como mínimo así
    de viejo"), no una medición exacta al segundo."""
    last_change = coordinator.last_value_change(cont_id, flow)
    if last_change is None:
        return {}
    return {
        "ultimo_cambio": last_change.isoformat(),
        "minutos_sin_cambiar": round((dt_util.utcnow() - last_change).total_seconds() / 60),
    }


class EdistribucionImportedEnergySensor(_DayDataLastResetMixin, _EdistribucionBaseSensor):
    entity_description = SensorEntityDescription(
        key="imported_energy_today",
        translation_key="imported_energy_today",
        device_class=SensorDeviceClass.ENERGY,
        # TOTAL, no TOTAL_INCREASING: la curva horaria de e-distribución llega con retraso y se
        # REVISA — el acumulado del día puede bajar legítimamente cuando llega un dato más preciso
        # para una hora ya pasada. Con TOTAL_INCREASING, HA interpreta esa bajada como un reseteo
        # de contador real y mete un offset espurio en el "sum" de Long-Term Statistics (issue #8).
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=2,
    )

    def __init__(self, coordinator, cont_id, supply_point) -> None:
        super().__init__(coordinator, cont_id, supply_point)
        self._attr_unique_id = f"{cont_id}_imported_energy_today"

    @property
    def native_value(self) -> float | None:
        day = _latest_daily_total(self._bundle.get("consumption"))
        return day["importedKwh"] if day else None

    @property
    def extra_state_attributes(self) -> dict:
        return {
            **_freshness_attributes(self.coordinator, self._cont_id, "imported"),
            **_today_date_attributes(self._bundle.get("consumption")),
        }


class EdistribucionExportedEnergySensor(_DayDataLastResetMixin, _EdistribucionBaseSensor):
    entity_description = SensorEntityDescription(
        key="exported_energy_today",
        translation_key="exported_energy_today",
        device_class=SensorDeviceClass.ENERGY,
        # TOTAL, no TOTAL_INCREASING — mismo motivo que en EdistribucionImportedEnergySensor
        # (issue #8): la curva horaria se revisa con retraso y el acumulado del día puede bajar
        # legítimamente sin que haya habido un reseteo de contador real.
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=2,
    )

    def __init__(self, coordinator, cont_id, supply_point) -> None:
        super().__init__(coordinator, cont_id, supply_point)
        self._attr_unique_id = f"{cont_id}_exported_energy_today"

    @property
    def native_value(self) -> float | None:
        day = _latest_daily_total(self._bundle.get("consumption"))
        return day["exportedKwh"] if day else None

    @property
    def extra_state_attributes(self) -> dict:
        return {
            **_freshness_attributes(self.coordinator, self._cont_id, "exported"),
            **_today_date_attributes(self._bundle.get("consumption")),
        }


class _EdistribucionPeriodEnergySensor(_EdistribucionBaseSensor):
    """Total importado/exportado de un periodo (semana/mes). El detalle día a día del periodo
    queda disponible como atributo `daily_totals` (fecha + kWh de ese día)."""

    _attr_state_class = SensorStateClass.TOTAL
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator, cont_id, supply_point, period_key: str, flow: str, translation_key: str) -> None:
        super().__init__(coordinator, cont_id, supply_point)
        self._period_key = period_key  # "week" | "month"
        self._flow = flow  # "imported" | "exported"
        self._attr_unique_id = f"{cont_id}_{flow}_energy_{period_key}"
        self._attr_translation_key = translation_key

    @property
    def _period(self) -> dict | None:
        return self._bundle.get(self._period_key)

    @property
    def native_value(self) -> float | None:
        period = self._period
        if not period:
            return None
        return period.get(f"total{self._flow.capitalize()}Kwh")

    @property
    def extra_state_attributes(self) -> dict:
        period = self._period
        if not period:
            return {}
        field = f"{self._flow}Kwh"
        # `or []`: mismo motivo que en EdistribucionPowerCostMonthSensor._days_elapsed (issue #9).
        attrs = {"daily_totals": [{"date": d["date"], "kwh": d.get(field)} for d in period.get("dailyTotals") or []]}
        # rango_real (issue #21/#28): igual que en los sensores de coste, para poder confirmar desde
        # HA si "semana"/"mes" es calendario a la fecha o una ventana rolling de N días — sin esto
        # había que leer el código para saberlo, y el nombre del sensor por sí solo es engañoso.
        attrs.update(_month_range_attributes(period))
        return attrs

    @property
    def available(self) -> bool:
        return super().available and self._period is not None


class EdistribucionContractedPowerSensor(_EdistribucionBaseSensor):
    """Potencia contratada (punta) leída EN VIVO de e-distribución — no es un valor que teclees tú,
    así que refleja cambios reales de contrato sin tener que enterarte por la factura. La de valle,
    y los metadatos del contrato (código, estado, comercializadora, tarifa), van como atributos."""

    entity_description = SensorEntityDescription(
        key="contracted_power",
        translation_key="contracted_power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        suggested_display_precision=2,
    )

    def __init__(self, coordinator, cont_id, supply_point) -> None:
        super().__init__(coordinator, cont_id, supply_point)
        self._attr_unique_id = f"{cont_id}_contracted_power"

    @property
    def native_value(self) -> float | None:
        contract = self._bundle.get("contract")
        return contract.get("contractedPowerPuntaKw") if contract else None

    @property
    def extra_state_attributes(self) -> dict:
        contract = self._bundle.get("contract")
        if not contract:
            return {}
        return {
            "potencia_valle_kw": contract.get("contractedPowerValleKw"),
            "codigo_contrato": contract.get("contractCode"),
            "estado_contrato": contract.get("status"),
            "comercializadora": contract.get("marketer"),
            "tarifa": contract.get("tariff"),
        }

    @property
    def available(self) -> bool:
        return super().available and self._bundle.get("contract") is not None


class _EdistribucionEstimatedCostSensor(_EdistribucionBaseSensor):
    """Coste estimado de energía según el tipo de tarifa configurado para este CUPS (fija/tramos/
    pvpc, ver opciones), CON el IEE y el IVA de este CUPS aplicados EN ESE ORDEN (ver
    costs.apply_iee/apply_iva — 0% cada uno si no se han configurado). Sigue siendo una ESTIMACIÓN:
    no incluye el término de potencia ni la compensación de excedentes (esos van en sensores aparte,
    ver EdistribucionPowerCostTodaySensor/MonthSensor y EdistribucionSurplusCompensation*Sensor) ni
    el alquiler de equipos de medida — para tener una idea, no para cuadrar con la factura real."""

    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_native_unit_of_measurement = "EUR"
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator, cont_id, supply_point, translation_key: str) -> None:
        super().__init__(coordinator, cont_id, supply_point)
        self._attr_translation_key = translation_key

    @property
    def _imported_kwh(self) -> float | None:
        raise NotImplementedError

    @property
    def _hourly_source(self) -> dict | None:
        raise NotImplementedError

    @property
    def _breakdown(self) -> dict | None:
        sp = self._bundle.get("supply_point") or {}
        return estimate_energy_cost(sp, self._imported_kwh, self._hourly_source, self.coordinator.pvpc_prices)

    @property
    def native_value(self) -> float | None:
        breakdown = self._breakdown
        return breakdown["total"] if breakdown else None

    @property
    def extra_state_attributes(self) -> dict:
        return self._breakdown or {}


class EdistribucionEstimatedCostTodaySensor(_DayDataLastResetMixin, _EdistribucionEstimatedCostSensor):
    # device_class=MONETARY (heredado de _EdistribucionEstimatedCostSensor) solo admite None o
    # TOTAL como state_class — TOTAL_INCREASING es inválido para "monetary" y HA rechaza la
    # entidad entera al añadirla ("Error adding entity ... impossible considering device class").
    _attr_state_class = SensorStateClass.TOTAL

    def __init__(self, coordinator, cont_id, supply_point) -> None:
        super().__init__(coordinator, cont_id, supply_point, "estimated_cost_today")
        self._attr_unique_id = f"{cont_id}_estimated_cost_today"

    @property
    def _imported_kwh(self) -> float | None:
        day = _latest_daily_total(self._bundle.get("consumption"))
        return day["importedKwh"] if day else None

    @property
    def _hourly_source(self) -> dict | None:
        return _latest_day_hourly(self._bundle.get("consumption"))

    @property
    def extra_state_attributes(self) -> dict:
        return {
            **super().extra_state_attributes,
            **_freshness_attributes(self.coordinator, self._cont_id, "imported"),
            **_today_date_attributes(self._bundle.get("consumption")),
        }


class EdistribucionEstimatedCostMonthSensor(_EdistribucionEstimatedCostSensor):
    _attr_state_class = SensorStateClass.TOTAL

    def __init__(self, coordinator, cont_id, supply_point) -> None:
        super().__init__(coordinator, cont_id, supply_point, "estimated_cost_month")
        self._attr_unique_id = f"{cont_id}_estimated_cost_month"

    @property
    def _imported_kwh(self) -> float | None:
        month = self._bundle.get("month")
        return month.get("totalImportedKwh") if month else None

    @property
    def _hourly_source(self) -> dict | None:
        return self._bundle.get("month")

    @property
    def extra_state_attributes(self) -> dict:
        return {**super().extra_state_attributes, **_month_range_attributes(self._bundle.get("month"))}


class EdistribucionEstimatedCostWeekSensor(_EdistribucionEstimatedCostSensor):
    _attr_state_class = SensorStateClass.TOTAL

    def __init__(self, coordinator, cont_id, supply_point) -> None:
        super().__init__(coordinator, cont_id, supply_point, "estimated_cost_week")
        self._attr_unique_id = f"{cont_id}_estimated_cost_week"

    @property
    def _imported_kwh(self) -> float | None:
        week = self._bundle.get("week")
        return week.get("totalImportedKwh") if week else None

    @property
    def _hourly_source(self) -> dict | None:
        return self._bundle.get("week")

    @property
    def extra_state_attributes(self) -> dict:
        # rango_real también en semana (issue #21), no solo en mes — mismo motivo: "semana" puede
        # ser una ventana rolling de N días, no lunes-a-la-fecha, y sin esto había que inferirlo del
        # número (coste_diario × 7 siempre, sin importar qué día de la semana es hoy).
        return {**super().extra_state_attributes, **_month_range_attributes(self._bundle.get("week"))}


class _EdistribucionTramoSensor(_DayDataLastResetMixin, _EdistribucionBaseSensor):
    """kWh o coste de UN tramo (punta/llano/valle) de la tarifa 'tramos' (ver costs.cost_breakdown)
    — mismo cálculo que ya usa EdistribucionEstimatedCostTodaySensor/MonthSensor (que lo trae solo
    como atributo anidado), pero como entidad propia por tramo, para poder graficar o automatizar
    sobre un tramo concreto sin tener que leer un atributo. Solo se crea con tarifa 'tramos' activa
    y algún precio de tramo configurado (ver async_setup_entry) — punta/llano/valle no existen en
    fija/pvpc. El coste de cada tramo lleva el IEE y el IVA de este CUPS aplicados (kind="cost"),
    igual que el total del sensor de coste estimado — kind="kwh" no se ve afectado, claro."""

    _attr_suggested_display_precision = 2

    def __init__(self, coordinator, cont_id, supply_point, period_key: str, tramo: str, kind: str) -> None:
        super().__init__(coordinator, cont_id, supply_point)
        self._period_key = period_key  # "today" | "month"
        self._tramo = tramo  # "punta" | "llano" | "valle"
        self._kind = kind  # "kwh" | "cost"
        translation_key = f"{tramo}_{kind}_{period_key}"
        self._attr_translation_key = translation_key
        self._attr_unique_id = f"{cont_id}_{translation_key}"
        if kind == "kwh":
            self._attr_device_class = SensorDeviceClass.ENERGY
            self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
            # TOTAL siempre, también en "today": la curva horaria de la que sale este tramo se
            # revisa con retraso (mismo motivo que EdistribucionImportedEnergySensor, issue #8) —
            # TOTAL_INCREASING aquí metería el mismo offset espurio en Long-Term Statistics.
            self._attr_state_class = SensorStateClass.TOTAL
        else:
            # device_class=MONETARY solo admite None o TOTAL como state_class (ver v1.21.1).
            self._attr_device_class = SensorDeviceClass.MONETARY
            self._attr_native_unit_of_measurement = "EUR"
            self._attr_state_class = SensorStateClass.TOTAL

    @property
    def _reset_date_str(self) -> str | None:
        # Solo "hoy" es un contador diario; el de "mes" es una ventana móvil, sin reset limpio.
        if self._period_key != "today":
            return None
        return super()._reset_date_str

    @property
    def _hourly_source(self) -> dict | None:
        if self._period_key == "today":
            return _latest_day_hourly(self._bundle.get("consumption"))
        return self._bundle.get("month")

    @property
    def native_value(self) -> float | None:
        sp = self._bundle.get("supply_point") or {}
        prices = {PUNTA: sp.get("price_punta") or 0, LLANO: sp.get("price_llano") or 0, VALLE: sp.get("price_valle") or 0}
        breakdown = cost_breakdown(
            self._hourly_source,
            prices,
            sp.get("holiday_region"),
            iee_percent=sp.get("iee_percent") or 0,
            iva_percent=sp.get("iva_percent") or 0,
            zone=sp.get("pvpc_zone") or DEFAULT_PVPC_ZONE,
        )
        if not breakdown:
            return None
        breakdown_key = f"kwh_{self._tramo}" if self._kind == "kwh" else f"coste_{self._tramo}"
        return breakdown.get(breakdown_key)

    @property
    def extra_state_attributes(self) -> dict:
        if self._period_key == "month":
            return _month_range_attributes(self._bundle.get("month"))
        return _today_date_attributes(self._bundle.get("consumption"))


class _EdistribucionExportTramoSensor(_DayDataLastResetMixin, _EdistribucionBaseSensor):
    """kWh exportados o compensación de UN tramo (punta/llano/valle) — mismo bucketing horario/
    festivo que `_EdistribucionTramoSensor`, pero sobre `exportedKwh` en vez de `importedKwh`. El
    precio de compensación es PLANO (mismo €/kWh todo el día, sin franjas horarias) — el € por
    tramo es solo proporcional al kWh exportado en ESE tramo, no hay un precio distinto que aplicar
    (a diferencia del consumo importado). Solo se crea con compensación de excedentes activada y
    precio configurado — independiente de la tarifa de importación activa, ya que el bucketing
    horario punta/llano/valle no depende de qué tarifa factura el consumo."""

    _attr_suggested_display_precision = 2

    def __init__(self, coordinator, cont_id, supply_point, period_key: str, tramo: str, kind: str) -> None:
        super().__init__(coordinator, cont_id, supply_point)
        self._period_key = period_key  # "today" | "month"
        self._tramo = tramo  # "punta" | "llano" | "valle"
        self._kind = kind  # "kwh" | "compensation"
        translation_key = f"{tramo}_exported_{kind}_{period_key}"
        self._attr_translation_key = translation_key
        self._attr_unique_id = f"{cont_id}_{translation_key}"
        if kind == "kwh":
            self._attr_device_class = SensorDeviceClass.ENERGY
            self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
            # TOTAL siempre, también en "today": la curva horaria de la que sale este tramo se
            # revisa con retraso (mismo motivo que EdistribucionImportedEnergySensor, issue #8) —
            # TOTAL_INCREASING aquí metería el mismo offset espurio en Long-Term Statistics.
            self._attr_state_class = SensorStateClass.TOTAL
        else:
            # device_class=MONETARY solo admite None o TOTAL como state_class (ver v1.21.1).
            self._attr_device_class = SensorDeviceClass.MONETARY
            self._attr_native_unit_of_measurement = "EUR"
            self._attr_state_class = SensorStateClass.TOTAL

    @property
    def _reset_date_str(self) -> str | None:
        # Solo "hoy" es un contador diario; el de "mes" es una ventana móvil, sin reset limpio.
        if self._period_key != "today":
            return None
        return super()._reset_date_str

    @property
    def _hourly_source(self) -> dict | None:
        if self._period_key == "today":
            return _latest_day_hourly(self._bundle.get("consumption"))
        return self._bundle.get("month")

    @property
    def native_value(self) -> float | None:
        sp = self._bundle.get("supply_point") or {}
        price = sp.get("surplus_price") or 0
        prices = {PUNTA: price, LLANO: price, VALLE: price}
        breakdown = cost_breakdown(
            self._hourly_source, prices, sp.get("holiday_region"), field="exportedKwh", zone=sp.get("pvpc_zone") or DEFAULT_PVPC_ZONE
        )
        if not breakdown:
            return None
        breakdown_key = f"kwh_{self._tramo}" if self._kind == "kwh" else f"coste_{self._tramo}"
        return breakdown.get(breakdown_key)

    @property
    def extra_state_attributes(self) -> dict:
        if self._period_key == "month":
            return _month_range_attributes(self._bundle.get("month"))
        return _today_date_attributes(self._bundle.get("consumption"))


class EdistribucionAveragePriceMonthSensor(_EdistribucionBaseSensor):
    """Precio medio real pagado por kWh este mes (coste total ÷ kWh importados) — para comparar
    contra otras ofertas del mercado sin tener que calcularlo a mano."""

    entity_description = SensorEntityDescription(
        key="average_price_month",
        translation_key="average_price_month",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="EUR/kWh",
        suggested_display_precision=4,
    )

    def __init__(self, coordinator, cont_id, supply_point) -> None:
        super().__init__(coordinator, cont_id, supply_point)
        self._attr_unique_id = f"{cont_id}_average_price_month"

    @property
    def native_value(self) -> float | None:
        sp = self._bundle.get("supply_point") or {}
        month = self._bundle.get("month")
        imported_kwh = month.get("totalImportedKwh") if month else None
        breakdown = estimate_energy_cost(sp, imported_kwh, month, self.coordinator.pvpc_prices)
        cost_total = breakdown.get("total") if breakdown else None
        return average_price_per_kwh(cost_total, imported_kwh)


class EdistribucionYearToDateCostSensor(_YearLastResetMixin, _EdistribucionBaseSensor):
    """Coste estimado acumulado en lo que va de año: meses ya completados (recalculados una vez al
    día, ver coordinator._async_update_year_to_date_if_needed) + el mes en curso (en vivo, con lo
    que ya se tiene en `bundle["month"]`). Para tarifa pvpc, los meses anteriores al actual pueden
    salir con coste incompleto — no se vuelve a pedir el histórico de precios PVPC día a día a
    ESIOS para no sobrecargar esa API pública, solo se usa lo que ya haya cacheado del mes en
    curso.

    OJO: "el mes en curso" asume que `bundle["month"]` (range=3) es el mes calendario a la fecha —
    sin confirmar todavía si e-distribución en realidad devuelve una ventana rolling de N días (ver
    issue #21; los sensores que dependen de `bundle["month"]` exponen `rango_real` como atributo
    para poder comprobarlo sin leer código)."""

    entity_description = SensorEntityDescription(
        key="year_to_date_cost",
        translation_key="year_to_date_cost",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="EUR",
        suggested_display_precision=2,
        state_class=SensorStateClass.TOTAL,
    )

    def __init__(self, coordinator, cont_id, supply_point) -> None:
        super().__init__(coordinator, cont_id, supply_point)
        self._attr_unique_id = f"{cont_id}_year_to_date_cost"

    @property
    def _current_month_breakdown(self) -> dict | None:
        sp = self._bundle.get("supply_point") or {}
        month = self._bundle.get("month")
        imported_kwh = month.get("totalImportedKwh") if month else None
        return estimate_energy_cost(sp, imported_kwh, month, self.coordinator.pvpc_prices)

    @property
    def native_value(self) -> float:
        completed = self.coordinator.year_to_date_completed_months(self._cont_id)
        current_month_cost = (self._current_month_breakdown or {}).get("total") or 0.0
        return round((completed.get("cost") or 0.0) + current_month_cost, 2)

    @property
    def extra_state_attributes(self) -> dict:
        completed = self.coordinator.year_to_date_completed_months(self._cont_id)
        month = self._bundle.get("month") or {}
        details = self.coordinator.year_to_date_month_details(self._cont_id)
        return {
            "kwh_importados_año": round((completed.get("imported_kwh") or 0.0) + (month.get("totalImportedKwh") or 0.0), 2),
            "kwh_exportados_año": round((completed.get("exported_kwh") or 0.0) + (month.get("totalExportedKwh") or 0.0), 2),
            # Diagnóstico issue #25 (issue #27 cambió la fuente a estadísticas del recorder, no ya
            # a e-distribución): SIEMPRE aparecen todos los meses ya completados de este año, con
            # "kwh_importados" en 0.0 si la estadística externa correspondiente todavía no tenía
            # ningún punto ese mes (CUPS instalado a mitad de año, o la propia estadística siendo
            # más nueva que ese mes) — ya no indica un fallo silencioso de la API.
            "meses_completados_detalle": {
                str(m): {"kwh_importados": v["imported_kwh"], "kwh_exportados": v["exported_kwh"]}
                for m, v in sorted(details.items())
            },
        }


class EdistribucionSimulatedCostMonthSensor(_EdistribucionEstimatedCostSensor):
    """Cuánto habría costado ESTE MES con una tarifa DISTINTA a la configurada, sobre el mismo
    consumo real — para comparar sin cambiar de tarifa de verdad. Ver
    `costs.estimate_cost_as_tariff`. Solo se crea si hay datos suficientes para simular esa tarifa
    (precio fijo puesto para simular "fija", algún precio de tramos puesto para simular "tramos" —
    "pvpc" siempre se puede simular, no necesita nada que rellenar)."""

    _attr_state_class = SensorStateClass.TOTAL

    def __init__(self, coordinator, cont_id, supply_point, simulated_tariff: str) -> None:
        super().__init__(coordinator, cont_id, supply_point, "simulated_cost_month")
        self._attr_unique_id = f"{cont_id}_simulated_cost_{simulated_tariff}_month"
        self._attr_translation_placeholders = {"tarifa": _TARIFF_LABELS.get(simulated_tariff, simulated_tariff)}
        self._simulated_tariff = simulated_tariff

    @property
    def _imported_kwh(self) -> float | None:
        month = self._bundle.get("month")
        return month.get("totalImportedKwh") if month else None

    @property
    def _hourly_source(self) -> dict | None:
        return self._bundle.get("month")

    @property
    def _breakdown(self) -> dict | None:
        sp = self._bundle.get("supply_point") or {}
        return estimate_cost_as_tariff(sp, self._simulated_tariff, self._imported_kwh, self._hourly_source, self.coordinator.pvpc_prices)


class EdistribucionCurrentPvpcPriceSensor(_ClockRefreshMixin, _EdistribucionBaseSensor):
    """Precio PVPC de la hora en curso, CON el IEE y el IVA de este CUPS aplicados EN ESE ORDEN —
    UN solo sensor (no 24 por hora): el resto de precios del día (y de mañana, si ya están
    publicados) van como atributo, no como entidades separadas. El precio sin impuestos (el que
    publica ESIOS/REE tal cual) va como atributo `precio_sin_impuestos`, por si se necesita para
    comparar contra otras fuentes."""

    entity_description = SensorEntityDescription(
        key="current_pvpc_price",
        translation_key="current_pvpc_price",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="EUR/kWh",
        suggested_display_precision=5,
        # Sin state_class: device_class=MONETARY solo admite None o TOTAL (ver v1.21.1/issue #6), y
        # TOTAL tampoco sería correcto aquí — no es un acumulado, es un valor instantáneo que sube y
        # baja, igual que el sensor de precio del propio `pvpc_hourly_pricing` core de HA (que
        # tampoco le pone state_class).
    )

    def __init__(self, coordinator, cont_id, supply_point) -> None:
        super().__init__(coordinator, cont_id, supply_point)
        self._attr_unique_id = f"{cont_id}_current_pvpc_price"

    @property
    def _zone(self) -> str:
        sp = self._bundle.get("supply_point") or {}
        return sp.get("pvpc_zone") or DEFAULT_PVPC_ZONE

    @property
    def _iee_percent(self) -> float:
        sp = self._bundle.get("supply_point") or {}
        return sp.get("iee_percent") or 0

    @property
    def _iva_percent(self) -> float:
        sp = self._bundle.get("supply_point") or {}
        return sp.get("iva_percent") or 0

    @property
    def _zone_prices(self) -> dict[str, float]:
        return self.coordinator.pvpc_prices.get(self._zone, {})

    def _with_taxes(self, price: float) -> float:
        return round(price * (1 + self._iee_percent / 100) * (1 + self._iva_percent / 100), 5)

    @property
    def native_value(self) -> float | None:
        now = dt_util.now()
        price = self._zone_prices.get(f"{now.strftime('%d/%m/%Y')} {now.hour}")
        if price is None:
            return None
        return self._with_taxes(price)

    @property
    def extra_state_attributes(self) -> dict:
        prices = self._zone_prices
        now = dt_util.now()
        tomorrow = now + timedelta(days=1)

        def _day_prices(day) -> dict[str, float]:
            date_str = day.strftime("%d/%m/%Y")
            return {
                f"{h:02d}h": self._with_taxes(prices[f"{date_str} {h}"])
                for h in range(24)
                if f"{date_str} {h}" in prices
            }

        return {
            "zona": self._zone,
            "iee_percent": self._iee_percent,
            "iva_percent": self._iva_percent,
            "precio_sin_impuestos": prices.get(f"{now.strftime('%d/%m/%Y')} {now.hour}"),
            "precios_hoy": _day_prices(now),
            "precios_manana": _day_prices(tomorrow),
        }

    @property
    def available(self) -> bool:
        return super().available and bool(self._zone_prices)


class EdistribucionCurrentTramoPriceSensor(_ClockRefreshMixin, _EdistribucionBaseSensor):
    """Precio de energía CON impuestos vigente AHORA MISMO para tarifa 'tramos' — equivalente a
    EdistribucionCurrentPvpcPriceSensor pero para tramos (ver issue #4): un único sensor con el
    periodo actual (punta/llano/valle) y estadísticas del día como atributos, para no tener que
    reimplementar en una plantilla Jinja aparte la lógica horaria que ya vive en costs.py — ese es
    justo el problema de un sensor casero desconectado de las Opciones reales del CUPS (holiday_
    region, pvpc_zone, iee_percent, iva_percent...), que se puede quedar desactualizado si cambias
    la tarifa. Solo se crea con tarifa 'tramos' activa y algún precio de tramo configurado."""

    entity_description = SensorEntityDescription(
        key="current_tramo_price",
        translation_key="current_tramo_price",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="EUR/kWh",
        suggested_display_precision=5,
        # Sin state_class — ver el mismo comentario en EdistribucionCurrentPvpcPriceSensor (issue #6).
    )

    def __init__(self, coordinator, cont_id, supply_point) -> None:
        super().__init__(coordinator, cont_id, supply_point)
        self._attr_unique_id = f"{cont_id}_current_tramo_price"

    @property
    def _sp(self) -> dict:
        return self._bundle.get("supply_point") or {}

    @property
    def available(self) -> bool:
        # Precios y horario salen de las Opciones del CUPS, no de lo descargado: un sondeo fallido
        # (add-on reiniciando, e-distribución caída) no debe dejar sin precio a plantillas,
        # energy_prices o automatizaciones de carga. Basta con tener el suministro en memoria.
        return self.coordinator.data is not None and bool(self._sp)

    def _current_period(self, now: datetime) -> str:
        sp = self._sp
        return current_period(now, None, sp.get("pvpc_zone") or DEFAULT_PVPC_ZONE)

    @property
    def native_value(self) -> float | None:
        sp = self._sp
        period = self._current_period(_tariff_now())
        prices = {PUNTA: sp.get("price_punta") or 0, LLANO: sp.get("price_llano") or 0, VALLE: sp.get("price_valle") or 0}
        return apply_iva(apply_iee(prices.get(period, 0), sp.get("iee_percent") or 0), sp.get("iva_percent") or 0)

    @property
    def extra_state_attributes(self) -> dict:
        sp = self._sp
        now = _tariff_now()
        period = self._current_period(now)
        today_prices = list(tramo_prices_today(now, _sp_without_holidays(sp)).values())
        iee = sp.get("iee_percent") or 0
        iva = sp.get("iva_percent") or 0
        # precio_punta/llano/valle (issue #31): los 3 precios CON IEE+IVA, no solo el vigente — para
        # gráficas/dashboards que reparten kWh por tramo sin tener que deducir llano.
        return {
            "periodo_actual": period,
            "precio_minimo_hoy": round(min(today_prices), 5),
            "precio_medio_hoy": round(sum(today_prices) / len(today_prices), 5),
            "precio_maximo_hoy": round(max(today_prices), 5),
            "precio_punta": round(apply_iva(apply_iee(sp.get("price_punta") or 0, iee), iva), 5),
            "precio_llano": round(apply_iva(apply_iee(sp.get("price_llano") or 0, iee), iva), 5),
            "precio_valle": round(apply_iva(apply_iee(sp.get("price_valle") or 0, iee), iva), 5),
        }


class EdistribucionNextTramoPeriodChangeSensor(_ClockRefreshMixin, _EdistribucionBaseSensor):
    """Cuándo cambia el periodo tarifario (punta/llano/valle) respecto al vigente ahora mismo — para
    disparar automatizaciones de carga/consumo EXACTAMENTE en ese instante (con un `trigger: time`
    apuntando a este sensor, ver ejemplo en el README) en vez de a una hora fija a ciegas que asume
    dónde empieza cada periodo (ver issue #4). Va como sensor propio (no atributo del sensor de
    precio) porque un `trigger: time` de Home Assistant necesita el ESTADO de una entidad con
    device_class timestamp, no puede apuntar a un atributo."""

    entity_description = SensorEntityDescription(
        key="next_tramo_period_change",
        translation_key="next_tramo_period_change",
        device_class=SensorDeviceClass.TIMESTAMP,
    )

    def __init__(self, coordinator, cont_id, supply_point) -> None:
        super().__init__(coordinator, cont_id, supply_point)
        self._attr_unique_id = f"{cont_id}_next_tramo_period_change"

    @property
    def _sp(self) -> dict:
        return self._bundle.get("supply_point") or {}

    @property
    def available(self) -> bool:
        # Igual que EdistribucionCurrentTramoPriceSensor: depende del reloj, no del sondeo.
        return self.coordinator.data is not None and bool(self._sp)

    @property
    def native_value(self):
        sp = self._sp
        return next_period_change(_tariff_now(), None, sp.get("pvpc_zone") or DEFAULT_PVPC_ZONE)

    @property
    def extra_state_attributes(self) -> dict:
        sp = self._sp
        zone = sp.get("pvpc_zone") or DEFAULT_PVPC_ZONE
        next_change = next_period_change(_tariff_now(), None, zone)
        return {"siguiente_periodo": current_period(next_change, None, zone)}


class EdistribucionSurplusPriceSensor(_EdistribucionBaseSensor):
    """Precio de venta de excedentes configurado para este CUPS (€/kWh), tal cual — SIN impuestos
    (la compensación no lleva IEE/IVA aplicado a propósito, ver costs.py). Hoy es un valor plano
    (mismo precio todo el día), pero se expone como sensor propio — no solo como opción en
    Configuración — para que plantillas/integraciones externas puedan multiplicarlo por un kWh de
    OTRA fuente (p.ej. un CT clamp en tiempo real, sin el retraso de la lectura oficial) sin tener
    que leer las Opciones a mano (ver issue #7). Si en el futuro `surplus_price` pasa a variar por
    franja/hora (excedente indexado), este sensor debería devolver el precio vigente de ESE
    instante, igual que EdistribucionCurrentTramoPriceSensor del lado de compra — mientras sea
    plano, basta con exponer el valor configurado sin más. Solo se crea si la compensación de
    excedentes está activada con un precio puesto (mismo criterio que el resto de sensores de
    compensación)."""

    entity_description = SensorEntityDescription(
        key="surplus_price",
        translation_key="surplus_price",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="EUR/kWh",
        suggested_display_precision=5,
    )

    def __init__(self, coordinator, cont_id, supply_point) -> None:
        super().__init__(coordinator, cont_id, supply_point)
        self._attr_unique_id = f"{cont_id}_surplus_price"

    @property
    def native_value(self) -> float:
        sp = self._bundle.get("supply_point") or {}
        return sp.get("surplus_price") or 0


class _EdistribucionSurplusCompensationSensor(_EdistribucionBaseSensor):
    """Compensación estimada por excedentes exportados: kWh exportados × precio configurado para
    este CUPS. Solo existe si se ha activado la compensación de excedentes en las opciones."""

    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_native_unit_of_measurement = "EUR"
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator, cont_id, supply_point, translation_key: str) -> None:
        super().__init__(coordinator, cont_id, supply_point)
        self._attr_translation_key = translation_key

    @property
    def _exported_kwh(self) -> float | None:
        raise NotImplementedError

    @property
    def native_value(self) -> float | None:
        sp = self._bundle.get("supply_point") or {}
        return surplus_compensation_value(sp, self._exported_kwh)


class EdistribucionSurplusCompensationTodaySensor(_DayDataLastResetMixin, _EdistribucionSurplusCompensationSensor):
    # Igual que en EdistribucionEstimatedCostTodaySensor: device_class=MONETARY no admite
    # TOTAL_INCREASING como state_class.
    _attr_state_class = SensorStateClass.TOTAL

    def __init__(self, coordinator, cont_id, supply_point) -> None:
        super().__init__(coordinator, cont_id, supply_point, "surplus_compensation_today")
        self._attr_unique_id = f"{cont_id}_surplus_compensation_today"

    @property
    def _exported_kwh(self) -> float | None:
        day = _latest_daily_total(self._bundle.get("consumption"))
        return day["exportedKwh"] if day else None

    @property
    def extra_state_attributes(self) -> dict:
        return {
            **_freshness_attributes(self.coordinator, self._cont_id, "exported"),
            **_today_date_attributes(self._bundle.get("consumption")),
        }


class EdistribucionSurplusCompensationWeekSensor(_EdistribucionSurplusCompensationSensor):
    _attr_state_class = SensorStateClass.TOTAL

    def __init__(self, coordinator, cont_id, supply_point) -> None:
        super().__init__(coordinator, cont_id, supply_point, "surplus_compensation_week")
        self._attr_unique_id = f"{cont_id}_surplus_compensation_week"

    @property
    def _exported_kwh(self) -> float | None:
        week = self._bundle.get("week")
        return week.get("totalExportedKwh") if week else None

    @property
    def extra_state_attributes(self) -> dict:
        return _month_range_attributes(self._bundle.get("week"))


class EdistribucionSurplusCompensationMonthSensor(_EdistribucionSurplusCompensationSensor):
    _attr_state_class = SensorStateClass.TOTAL

    def __init__(self, coordinator, cont_id, supply_point) -> None:
        super().__init__(coordinator, cont_id, supply_point, "surplus_compensation_month")
        self._attr_unique_id = f"{cont_id}_surplus_compensation_month"

    @property
    def _exported_kwh(self) -> float | None:
        month = self._bundle.get("month")
        return month.get("totalExportedKwh") if month else None

    @property
    def extra_state_attributes(self) -> dict:
        return _month_range_attributes(self._bundle.get("month"))


class EdistribucionSurplusCompensationYearSensor(_YearLastResetMixin, _EdistribucionSurplusCompensationSensor):
    """Como EdistribucionSurplusCompensationMonthSensor pero acumulado en lo que va de año: meses ya
    completados (cacheados con el precio de compensación vigente cuando se cacheó cada uno, ver
    coordinator._async_update_year_to_date_if_needed) + el mes en curso, en vivo."""

    _attr_state_class = SensorStateClass.TOTAL

    def __init__(self, coordinator, cont_id, supply_point) -> None:
        super().__init__(coordinator, cont_id, supply_point, "surplus_compensation_year")
        self._attr_unique_id = f"{cont_id}_surplus_compensation_year"

    @property
    def _exported_kwh(self) -> float | None:
        month = self._bundle.get("month")
        return month.get("totalExportedKwh") if month else None

    @property
    def native_value(self) -> float | None:
        sp = self._bundle.get("supply_point") or {}
        completed = self.coordinator.year_to_date_completed_months(self._cont_id)
        current = surplus_compensation_value(sp, self._exported_kwh) or 0.0
        return round((completed.get("surplus_compensation") or 0.0) + current, 4)


class _EdistribucionSelfConsumptionSensor(_EdistribucionBaseSensor):
    """RATIO exportación/intercambio total con la red (%), NO autosuficiencia real — issue #14:
    "autosuficiencia" prometía más de lo que este cálculo puede dar (solo ve importado/exportado
    del contador, nunca la generación real ni el autoconsumo directo que no pasa por él). Ver
    `costs.self_consumption_ratio` para la fórmula exacta y sus limitaciones (casos límite
    correctos: 0% importado = 100%, nada exportado = 0%). Deshabilitado por defecto en instalaciones
    NUEVAS (`entity_registry_enabled_default`): para quien ya tiene autosuficiencia real medida con
    datos de generación (p.ej. un inversor solar), este número es ruido que además puede
    confundirse con esa medida real si no se lee la letra pequeña — quien lo quiera puede
    habilitarlo a mano. Las instalaciones EXISTENTES que ya lo tuvieran habilitado no se ven
    afectadas (el registro de entidades ya guardado manda, este default solo aplica a altas
    nuevas)."""

    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_suggested_display_precision = 1
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator, cont_id, supply_point, translation_key: str) -> None:
        super().__init__(coordinator, cont_id, supply_point)
        self._attr_translation_key = translation_key

    @property
    def _imported_kwh(self) -> float | None:
        raise NotImplementedError

    @property
    def _exported_kwh(self) -> float | None:
        raise NotImplementedError

    @property
    def native_value(self) -> float | None:
        return self_consumption_ratio(self._imported_kwh, self._exported_kwh)


class EdistribucionSelfConsumptionTodaySensor(_EdistribucionSelfConsumptionSensor):
    def __init__(self, coordinator, cont_id, supply_point) -> None:
        super().__init__(coordinator, cont_id, supply_point, "self_consumption_today")
        self._attr_unique_id = f"{cont_id}_self_consumption_today"

    @property
    def _imported_kwh(self) -> float | None:
        day = _latest_daily_total(self._bundle.get("consumption"))
        return day["importedKwh"] if day else None

    @property
    def _exported_kwh(self) -> float | None:
        day = _latest_daily_total(self._bundle.get("consumption"))
        return day["exportedKwh"] if day else None

    @property
    def extra_state_attributes(self) -> dict:
        return _today_date_attributes(self._bundle.get("consumption"))


class EdistribucionSelfConsumptionMonthSensor(_EdistribucionSelfConsumptionSensor):
    def __init__(self, coordinator, cont_id, supply_point) -> None:
        super().__init__(coordinator, cont_id, supply_point, "self_consumption_month")
        self._attr_unique_id = f"{cont_id}_self_consumption_month"

    @property
    def _imported_kwh(self) -> float | None:
        month = self._bundle.get("month")
        return month.get("totalImportedKwh") if month else None

    @property
    def _exported_kwh(self) -> float | None:
        month = self._bundle.get("month")
        return month.get("totalExportedKwh") if month else None


class EdistribucionPowerCostTodaySensor(_CalendarDayLastResetMixin, _EdistribucionBaseSensor):
    """Término de potencia fijo del día de ESTE CUPS, CON IEE + IVA: kW contratados × precio
    €/kW/día, sumando punta y valle, con el IEE y el IVA de este CUPS aplicados encima EN ESE ORDEN
    (ver costs.power_cost) — se factura siempre, no depende del consumo ni de la franja horaria."""

    entity_description = SensorEntityDescription(
        key="power_cost_today",
        translation_key="power_cost_today",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="EUR",
        suggested_display_precision=2,
        # MEASUREMENT es inválido combinado con device_class=MONETARY (HA solo admite None o
        # TOTAL) — HA rechazaba la entidad entera al añadirla.
        state_class=SensorStateClass.TOTAL,
    )

    def __init__(self, coordinator, cont_id, supply_point) -> None:
        super().__init__(coordinator, cont_id, supply_point)
        self._attr_unique_id = f"{cont_id}_power_cost_today"

    @property
    def native_value(self) -> float:
        return power_cost(self._bundle.get("supply_point") or {})

    @property
    def extra_state_attributes(self) -> dict:
        sp = self._bundle.get("supply_point") or {}
        return {
            "potencia_contratada_punta_kw": sp.get("contracted_power_punta_kw") or 0,
            "potencia_contratada_valle_kw": sp.get("contracted_power_valle_kw") or 0,
            "precio_punta_eur_kw_dia": sp.get("price_power_punta") or 0,
            "precio_valle_eur_kw_dia": sp.get("price_power_valle") or 0,
            "iee_percent": sp.get("iee_percent") or 0,
            "iva_percent": sp.get("iva_percent") or 0,
        }


class _EdistribucionPowerCostPeriodSensor(_EdistribucionBaseSensor):
    """Término de potencia acumulado de un periodo (semana/mes): coste diario × días ya facturados
    (los mismos días que ya tienen datos de energía, para cuadrar con el resto de sensores de ese
    periodo) — mismo cálculo que `EdistribucionPowerCostTodaySensor`, pero multiplicado por los
    días ya transcurridos del periodo en vez de asumir siempre 1 día."""

    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_native_unit_of_measurement = "EUR"
    _attr_suggested_display_precision = 2
    _attr_state_class = SensorStateClass.TOTAL

    def __init__(self, coordinator, cont_id, supply_point, period_key: str, translation_key: str) -> None:
        super().__init__(coordinator, cont_id, supply_point)
        self._period_key = period_key  # "week" | "month"
        self._attr_translation_key = translation_key
        self._attr_unique_id = f"{cont_id}_{translation_key}"

    @property
    def _period(self) -> dict | None:
        return self._bundle.get(self._period_key)

    @property
    def _days_elapsed(self) -> int:
        period = self._period
        if not period:
            return 0
        # `or []`, no `.get(..., [])`: si "dailyTotals" viene como clave presente pero con valor
        # `null` (no ausente), `.get(clave, default)` NO usaría el default y `len(None)` reventaría
        # (issue #9).
        return len(period.get("dailyTotals") or [])

    @property
    def native_value(self) -> float:
        daily_cost = power_cost(self._bundle.get("supply_point") or {})
        return round(daily_cost * self._days_elapsed, 4)

    @property
    def extra_state_attributes(self) -> dict:
        sp = self._bundle.get("supply_point") or {}
        daily_cost = power_cost(sp)
        attrs = {
            "dias_facturados": self._days_elapsed,
            "coste_diario": daily_cost,
            "iee_percent": sp.get("iee_percent") or 0,
            "iva_percent": sp.get("iva_percent") or 0,
        }
        # rango_real en semana Y mes (issue #21/#28) — "semana"/"mes" pueden ser ventana rolling de
        # N días en vez de calendario a la fecha, ver _month_range_attributes.
        attrs.update(_month_range_attributes(self._period))
        return attrs


class EdistribucionPowerCostWeekSensor(_EdistribucionPowerCostPeriodSensor):
    def __init__(self, coordinator, cont_id, supply_point) -> None:
        super().__init__(coordinator, cont_id, supply_point, "week", "power_cost_week")


class EdistribucionPowerCostMonthSensor(_EdistribucionPowerCostPeriodSensor):
    def __init__(self, coordinator, cont_id, supply_point) -> None:
        super().__init__(coordinator, cont_id, supply_point, "month", "power_cost_month")


class EdistribucionPowerCostYearSensor(_YearLastResetMixin, _EdistribucionBaseSensor):
    """Término de potencia acumulado en lo que va de año: meses ya completados (issue #27, sumados
    de las estadísticas del recorder que esta integración mantiene con arrastre propio, ver
    coordinator._async_update_year_to_date_if_needed) + el mes en curso, en vivo (mismo cálculo que
    EdistribucionPowerCostMonthSensor)."""

    entity_description = SensorEntityDescription(
        key="power_cost_year",
        translation_key="power_cost_year",
        device_class=SensorDeviceClass.MONETARY,
        native_unit_of_measurement="EUR",
        suggested_display_precision=2,
        state_class=SensorStateClass.TOTAL,
    )

    def __init__(self, coordinator, cont_id, supply_point) -> None:
        super().__init__(coordinator, cont_id, supply_point)
        self._attr_unique_id = f"{cont_id}_power_cost_year"

    @property
    def _current_month_power_cost(self) -> float:
        month = self._bundle.get("month")
        # `or []`: mismo motivo que en EdistribucionPowerCostMonthSensor._days_elapsed (issue #9).
        days_elapsed = len(month.get("dailyTotals") or []) if month else 0
        return power_cost(self._bundle.get("supply_point") or {}) * days_elapsed

    @property
    def native_value(self) -> float:
        completed = self.coordinator.year_to_date_completed_months(self._cont_id)
        return round((completed.get("power_cost") or 0.0) + self._current_month_power_cost, 4)


class EdistribucionEstimatedCostTodayWithPowerSensor(_DayDataLastResetMixin, _EdistribucionBaseSensor):
    """Coste total estimado de HOY: coste de energía (igual que EdistribucionEstimatedCostTodaySensor,
    con IEE + IVA si están configurados) + término de potencia del día (igual que
    EdistribucionPowerCostTodaySensor, también con IEE + IVA) — una única cifra de "cuánto llevo
    hoy" sin tener que sumar dos sensores a mano. Solo se crea si hay término de potencia configurado
    (potencia contratada + precio) además del coste de energía — sigue faltando el alquiler de
    equipos de medida (ver costs.py)."""

    # device_class=MONETARY solo admite None o TOTAL como state_class (ver v1.21.1).
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_native_unit_of_measurement = "EUR"
    _attr_suggested_display_precision = 2
    _attr_state_class = SensorStateClass.TOTAL

    def __init__(self, coordinator, cont_id, supply_point) -> None:
        super().__init__(coordinator, cont_id, supply_point)
        self._attr_translation_key = "estimated_cost_today_with_power"
        self._attr_unique_id = f"{cont_id}_estimated_cost_today_with_power"

    @property
    def _energy_cost(self) -> float | None:
        sp = self._bundle.get("supply_point") or {}
        day = _latest_daily_total(self._bundle.get("consumption"))
        imported_kwh = day["importedKwh"] if day else None
        hourly_source = _latest_day_hourly(self._bundle.get("consumption"))
        breakdown = estimate_energy_cost(sp, imported_kwh, hourly_source, self.coordinator.pvpc_prices)
        return breakdown["total"] if breakdown else None

    @property
    def _power_cost(self) -> float:
        return power_cost(self._bundle.get("supply_point") or {})

    @property
    def native_value(self) -> float | None:
        energy_cost = self._energy_cost
        if energy_cost is None:
            return None
        return round(energy_cost + self._power_cost, 4)

    @property
    def extra_state_attributes(self) -> dict:
        return {
            **_freshness_attributes(self.coordinator, self._cont_id, "imported"),
            **_today_date_attributes(self._bundle.get("consumption")),
            "coste_energia": self._energy_cost,
            "termino_potencia": self._power_cost,
        }


class _EdistribucionEstimatedCostWithPowerPeriodSensor(_EdistribucionBaseSensor):
    """Como EdistribucionEstimatedCostTodayWithPowerSensor pero para un periodo (semana/mes): coste
    de energía del periodo + término de potencia acumulado (igual que
    _EdistribucionPowerCostPeriodSensor, que solo cuenta los días ya facturados, no el periodo
    completo por adelantado)."""

    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_native_unit_of_measurement = "EUR"
    _attr_suggested_display_precision = 2
    _attr_state_class = SensorStateClass.TOTAL

    def __init__(self, coordinator, cont_id, supply_point, period_key: str, translation_key: str) -> None:
        super().__init__(coordinator, cont_id, supply_point)
        self._period_key = period_key  # "week" | "month"
        self._attr_translation_key = translation_key
        self._attr_unique_id = f"{cont_id}_{translation_key}"

    @property
    def _period(self) -> dict | None:
        return self._bundle.get(self._period_key)

    @property
    def _energy_cost(self) -> float | None:
        sp = self._bundle.get("supply_point") or {}
        period = self._period
        imported_kwh = period.get("totalImportedKwh") if period else None
        breakdown = estimate_energy_cost(sp, imported_kwh, period, self.coordinator.pvpc_prices)
        return breakdown["total"] if breakdown else None

    @property
    def _power_cost(self) -> float:
        period = self._period
        # `or []`: mismo motivo que en EdistribucionPowerCostMonthSensor._days_elapsed (issue #9).
        days_elapsed = len(period.get("dailyTotals") or []) if period else 0
        return round(power_cost(self._bundle.get("supply_point") or {}) * days_elapsed, 4)

    @property
    def native_value(self) -> float | None:
        energy_cost = self._energy_cost
        if energy_cost is None:
            return None
        return round(energy_cost + self._power_cost, 4)

    @property
    def extra_state_attributes(self) -> dict:
        attrs = {"coste_energia": self._energy_cost, "termino_potencia": self._power_cost}
        attrs.update(_month_range_attributes(self._period))
        return attrs


class EdistribucionEstimatedCostWeekWithPowerSensor(_EdistribucionEstimatedCostWithPowerPeriodSensor):
    def __init__(self, coordinator, cont_id, supply_point) -> None:
        super().__init__(coordinator, cont_id, supply_point, "week", "estimated_cost_week_with_power")


class EdistribucionEstimatedCostMonthWithPowerSensor(_EdistribucionEstimatedCostWithPowerPeriodSensor):
    def __init__(self, coordinator, cont_id, supply_point) -> None:
        super().__init__(coordinator, cont_id, supply_point, "month", "estimated_cost_month_with_power")


class EdistribucionEstimatedCostYearWithPowerSensor(_YearLastResetMixin, _EdistribucionBaseSensor):
    """Como EdistribucionEstimatedCostMonthWithPowerSensor pero acumulado en lo que va de año:
    coste de energía año (mismo cálculo que EdistribucionYearToDateCostSensor) + término de
    potencia año (mismo cálculo que EdistribucionPowerCostYearSensor)."""

    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_native_unit_of_measurement = "EUR"
    _attr_suggested_display_precision = 2
    _attr_state_class = SensorStateClass.TOTAL

    def __init__(self, coordinator, cont_id, supply_point) -> None:
        super().__init__(coordinator, cont_id, supply_point)
        self._attr_translation_key = "estimated_cost_year_with_power"
        self._attr_unique_id = f"{cont_id}_estimated_cost_year_with_power"

    @property
    def _energy_cost(self) -> float:
        completed = self.coordinator.year_to_date_completed_months(self._cont_id)
        sp = self._bundle.get("supply_point") or {}
        month = self._bundle.get("month")
        imported_kwh = month.get("totalImportedKwh") if month else None
        breakdown = estimate_energy_cost(sp, imported_kwh, month, self.coordinator.pvpc_prices)
        current_month_cost = (breakdown or {}).get("total") or 0.0
        return round((completed.get("cost") or 0.0) + current_month_cost, 2)

    @property
    def _power_cost(self) -> float:
        completed = self.coordinator.year_to_date_completed_months(self._cont_id)
        month = self._bundle.get("month")
        days_elapsed = len(month.get("dailyTotals") or []) if month else 0
        current_month_power_cost = power_cost(self._bundle.get("supply_point") or {}) * days_elapsed
        return round((completed.get("power_cost") or 0.0) + current_month_power_cost, 4)

    @property
    def native_value(self) -> float:
        return round(self._energy_cost + self._power_cost, 4)

    @property
    def extra_state_attributes(self) -> dict:
        return {"coste_energia": self._energy_cost, "termino_potencia": self._power_cost}


class EdistribucionNetBalanceTodaySensor(_DayDataLastResetMixin, _EdistribucionBaseSensor):
    """Balance neto de HOY: compensación por excedentes − coste total (energía + potencia).
    Positivo = el periodo "regaló" dinero (compensación > coste), negativo = se pagó neto — la
    pregunta que en la práctica más importa, sin tener que restar dos sensores a mano (issue #23).
    Solo se crea si hay coste de energía Y potencia configurados Y compensación de excedentes
    activada — sin alguno de los tres no hay suficiente información para la resta."""

    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_native_unit_of_measurement = "EUR"
    _attr_suggested_display_precision = 2
    _attr_state_class = SensorStateClass.TOTAL

    def __init__(self, coordinator, cont_id, supply_point) -> None:
        super().__init__(coordinator, cont_id, supply_point)
        self._attr_translation_key = "net_balance_today"
        self._attr_unique_id = f"{cont_id}_net_balance_today"

    @property
    def _cost_with_power(self) -> float | None:
        sp = self._bundle.get("supply_point") or {}
        day = _latest_daily_total(self._bundle.get("consumption"))
        imported_kwh = day["importedKwh"] if day else None
        hourly_source = _latest_day_hourly(self._bundle.get("consumption"))
        breakdown = estimate_energy_cost(sp, imported_kwh, hourly_source, self.coordinator.pvpc_prices)
        energy_cost = breakdown["total"] if breakdown else None
        if energy_cost is None:
            return None
        return round(energy_cost + power_cost(sp), 4)

    @property
    def _compensation(self) -> float | None:
        sp = self._bundle.get("supply_point") or {}
        day = _latest_daily_total(self._bundle.get("consumption"))
        exported_kwh = day["exportedKwh"] if day else None
        return surplus_compensation_value(sp, exported_kwh)

    @property
    def native_value(self) -> float | None:
        cost = self._cost_with_power
        if cost is None:
            return None
        return round((self._compensation or 0.0) - cost, 4)

    @property
    def extra_state_attributes(self) -> dict:
        return {
            "compensacion": self._compensation,
            "coste_con_potencia": self._cost_with_power,
            **_today_date_attributes(self._bundle.get("consumption")),
        }


class EdistribucionNetBalanceYesterdaySensor(_DayDataLastResetMixin, _EdistribucionBaseSensor):
    """Como EdistribucionNetBalanceTodaySensor pero para AYER de verdad, no lo que devuelva
    `consumption` (que puede ser el último día cerrado disfrazado de "hoy", issue #26) — se calcula
    a partir del día inmediatamente anterior al más reciente de `bundle["month"]`, que sí incluye
    la fecha de hoy con ceros cuando e-distribución aún no la procesó. Con esto, "ayer" aterriza de
    forma fiable en un día ya cerrado independientemente de si "hoy" tiene datos reales todavía.
    Mismo gate que EdistribucionNetBalanceTodaySensor (coste de energía + potencia + compensación
    de excedentes configurados)."""

    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_native_unit_of_measurement = "EUR"
    _attr_suggested_display_precision = 2
    _attr_state_class = SensorStateClass.TOTAL

    def __init__(self, coordinator, cont_id, supply_point) -> None:
        super().__init__(coordinator, cont_id, supply_point)
        self._attr_translation_key = "net_balance_yesterday"
        self._attr_unique_id = f"{cont_id}_net_balance_yesterday"

    @property
    def _reset_date_str(self) -> str | None:
        day = _second_latest_daily_total(self._bundle.get("month"))
        return day["date"] if day else None

    @property
    def _cost_with_power(self) -> float | None:
        sp = self._bundle.get("supply_point") or {}
        month = self._bundle.get("month")
        day = _second_latest_daily_total(month)
        imported_kwh = day["importedKwh"] if day else None
        hourly_source = _second_latest_day_hourly(month)
        breakdown = estimate_energy_cost(sp, imported_kwh, hourly_source, self.coordinator.pvpc_prices)
        energy_cost = breakdown["total"] if breakdown else None
        if energy_cost is None:
            return None
        return round(energy_cost + power_cost(sp), 4)

    @property
    def _compensation(self) -> float | None:
        sp = self._bundle.get("supply_point") or {}
        day = _second_latest_daily_total(self._bundle.get("month"))
        exported_kwh = day["exportedKwh"] if day else None
        return surplus_compensation_value(sp, exported_kwh)

    @property
    def native_value(self) -> float | None:
        cost = self._cost_with_power
        if cost is None:
            return None
        return round((self._compensation or 0.0) - cost, 4)

    @property
    def extra_state_attributes(self) -> dict:
        attrs = {"compensacion": self._compensation, "coste_con_potencia": self._cost_with_power}
        day = _second_latest_daily_total(self._bundle.get("month"))
        if day:
            attrs["fecha_real"] = day["date"]
        return attrs


class _EdistribucionNetBalancePeriodSensor(_EdistribucionBaseSensor):
    """Como EdistribucionNetBalanceTodaySensor pero para un periodo (semana/mes)."""

    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_native_unit_of_measurement = "EUR"
    _attr_suggested_display_precision = 2
    _attr_state_class = SensorStateClass.TOTAL

    def __init__(self, coordinator, cont_id, supply_point, period_key: str, translation_key: str) -> None:
        super().__init__(coordinator, cont_id, supply_point)
        self._period_key = period_key  # "week" | "month"
        self._attr_translation_key = translation_key
        self._attr_unique_id = f"{cont_id}_{translation_key}"

    @property
    def _period(self) -> dict | None:
        return self._bundle.get(self._period_key)

    @property
    def _cost_with_power(self) -> float | None:
        sp = self._bundle.get("supply_point") or {}
        period = self._period
        imported_kwh = period.get("totalImportedKwh") if period else None
        breakdown = estimate_energy_cost(sp, imported_kwh, period, self.coordinator.pvpc_prices)
        energy_cost = breakdown["total"] if breakdown else None
        if energy_cost is None:
            return None
        days_elapsed = len(period.get("dailyTotals") or []) if period else 0
        return round(energy_cost + power_cost(sp) * days_elapsed, 4)

    @property
    def _compensation(self) -> float | None:
        sp = self._bundle.get("supply_point") or {}
        period = self._period
        exported_kwh = period.get("totalExportedKwh") if period else None
        return surplus_compensation_value(sp, exported_kwh)

    @property
    def native_value(self) -> float | None:
        cost = self._cost_with_power
        if cost is None:
            return None
        return round((self._compensation or 0.0) - cost, 4)

    @property
    def extra_state_attributes(self) -> dict:
        attrs = {"compensacion": self._compensation, "coste_con_potencia": self._cost_with_power}
        attrs.update(_month_range_attributes(self._period))
        return attrs


class EdistribucionNetBalanceWeekSensor(_EdistribucionNetBalancePeriodSensor):
    def __init__(self, coordinator, cont_id, supply_point) -> None:
        super().__init__(coordinator, cont_id, supply_point, "week", "net_balance_week")


class EdistribucionNetBalanceMonthSensor(_EdistribucionNetBalancePeriodSensor):
    def __init__(self, coordinator, cont_id, supply_point) -> None:
        super().__init__(coordinator, cont_id, supply_point, "month", "net_balance_month")


class EdistribucionNetBalanceYearSensor(_YearLastResetMixin, _EdistribucionBaseSensor):
    """Como EdistribucionNetBalanceMonthSensor pero acumulado en lo que va de año: mismo cálculo
    que EdistribucionEstimatedCostYearWithPowerSensor (coste) y
    EdistribucionSurplusCompensationYearSensor (compensación) — meses completados (cacheados) + el
    mes en curso, en vivo."""

    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_native_unit_of_measurement = "EUR"
    _attr_suggested_display_precision = 2
    _attr_state_class = SensorStateClass.TOTAL

    def __init__(self, coordinator, cont_id, supply_point) -> None:
        super().__init__(coordinator, cont_id, supply_point)
        self._attr_translation_key = "net_balance_year"
        self._attr_unique_id = f"{cont_id}_net_balance_year"

    @property
    def _cost_with_power(self) -> float:
        completed = self.coordinator.year_to_date_completed_months(self._cont_id)
        sp = self._bundle.get("supply_point") or {}
        month = self._bundle.get("month")
        imported_kwh = month.get("totalImportedKwh") if month else None
        breakdown = estimate_energy_cost(sp, imported_kwh, month, self.coordinator.pvpc_prices)
        current_month_cost = (breakdown or {}).get("total") or 0.0
        energy_cost_year = (completed.get("cost") or 0.0) + current_month_cost
        days_elapsed = len(month.get("dailyTotals") or []) if month else 0
        current_month_power_cost = power_cost(sp) * days_elapsed
        power_cost_year = (completed.get("power_cost") or 0.0) + current_month_power_cost
        return round(energy_cost_year + power_cost_year, 4)

    @property
    def _compensation(self) -> float:
        sp = self._bundle.get("supply_point") or {}
        completed = self.coordinator.year_to_date_completed_months(self._cont_id)
        month = self._bundle.get("month") or {}
        current = surplus_compensation_value(sp, month.get("totalExportedKwh")) or 0.0
        return round((completed.get("surplus_compensation") or 0.0) + current, 4)

    @property
    def native_value(self) -> float:
        return round(self._compensation - self._cost_with_power, 4)

    @property
    def extra_state_attributes(self) -> dict:
        return {"compensacion": self._compensation, "coste_con_potencia": self._cost_with_power}


class EdistribucionMonthVsLastYearSensor(_EdistribucionBaseSensor):
    """% de cambio del consumo importado de este mes frente al mismo mes del año anterior. Sin
    valor si el contrato es más nuevo que un año (no hay nada que comparar todavía)."""

    entity_description = SensorEntityDescription(
        key="month_vs_last_year",
        translation_key="month_vs_last_year",
        native_unit_of_measurement="%",
        suggested_display_precision=1,
    )

    def __init__(self, coordinator, cont_id, supply_point) -> None:
        super().__init__(coordinator, cont_id, supply_point)
        self._attr_unique_id = f"{cont_id}_month_vs_last_year"

    @property
    def native_value(self) -> float | None:
        this_year = self._bundle.get("month")
        last_year = self._bundle.get("month_last_year")
        if not this_year or not last_year:
            return None
        previous = last_year.get("totalImportedKwh")
        current = this_year.get("totalImportedKwh")
        # `current` también puede venir `None` (campo presente pero sin valor) — sin protegerlo,
        # `current - previous` lanza TypeError en vez de devolver "sin dato todavía" (issue #9).
        if not previous or current is None:
            return None
        return round((current - previous) / previous * 100, 2)

    @property
    def extra_state_attributes(self) -> dict:
        this_year = self._bundle.get("month")
        last_year = self._bundle.get("month_last_year")
        return {
            "importado_este_mes_kwh": this_year.get("totalImportedKwh") if this_year else None,
            "importado_mismo_mes_año_anterior_kwh": last_year.get("totalImportedKwh") if last_year else None,
        }

    @property
    def available(self) -> bool:
        return super().available and self._bundle.get("month") is not None and self._bundle.get("month_last_year") is not None
