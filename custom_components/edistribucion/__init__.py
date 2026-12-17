"""Integración e-distribución: sensores de consumo/potencia hablando con el add-on local."""

from __future__ import annotations

import logging

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT, Platform
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util

from .api import EdistribucionApiClient, EdistribucionApiError
from .const import DOMAIN
from .coordinator import RANGE_MONTH, EdistribucionCoordinator
from .costs import monthly_summary_csv
from .esios import DEFAULT_PVPC_ZONE, cheapest_window, pvpc_prices_to_csv
from .migration import async_apply_default_tax_percentages, async_migrate_legacy_options
from .statistics import async_backfill_cost_statistics, async_backfill_energy_statistics, merge_month_windows, month_reference_dates, months_back

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.BINARY_SENSOR, Platform.BUTTON, Platform.CALENDAR]

SERVICE_CONSULTAR_CONSUMO = "consultar_consumo"
SERVICE_CONSULTAR_CONSUMO_SCHEMA = vol.Schema(
    {
        vol.Required("device_id"): str,
        vol.Optional("range", default="3"): vol.In(["1", "2", "3"]),
        vol.Optional("fecha"): str,
    }
)

SERVICE_EXPORTAR_PRECIOS_PVPC = "exportar_precios_pvpc"
SERVICE_EXPORTAR_PRECIOS_PVPC_SCHEMA = vol.Schema({vol.Optional("zona"): str})

SERVICE_HORAS_MAS_BARATAS_PVPC = "horas_mas_baratas_pvpc"
SERVICE_HORAS_MAS_BARATAS_PVPC_SCHEMA = vol.Schema(
    {
        vol.Required("horas"): vol.All(int, vol.Range(min=1, max=24)),
        vol.Optional("zona", default=DEFAULT_PVPC_ZONE): str,
    }
)

SERVICE_RESUMEN_MENSUAL = "resumen_mensual"
SERVICE_RESUMEN_MENSUAL_SCHEMA = vol.Schema({vol.Required("device_id"): str})

SERVICE_RELLENAR_HISTORICO = "rellenar_historico"
SERVICE_RELLENAR_HISTORICO_SCHEMA = vol.Schema(
    {
        vol.Optional("device_id"): str,
        vol.Optional("meses", default=12): vol.All(int, vol.Range(min=1, max=36)),
    }
)


def _resolve_device(hass: HomeAssistant, device_id: str) -> tuple[EdistribucionCoordinator, str]:
    """(coordinator, cont_id) del dispositivo (CUPS) al que apunta `device_id` — comparte la
    resolución que usan todos los servicios que operan sobre UN suministro concreto."""
    device = dr.async_get(hass).async_get(device_id)
    if device is None:
        raise ServiceValidationError("Dispositivo no encontrado")

    cont_id = next((identifier[1] for identifier in device.identifiers if identifier[0] == DOMAIN), None)
    if cont_id is None:
        raise ServiceValidationError("Ese dispositivo no corresponde a un suministro de e-distribución")

    entry_id = next(iter(device.config_entries), None)
    target_coordinator: EdistribucionCoordinator | None = hass.data.get(DOMAIN, {}).get(entry_id)
    if target_coordinator is None:
        raise ServiceValidationError("No se encontró la integración de e-distribución para ese dispositivo")

    return target_coordinator, cont_id


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    async_migrate_legacy_options(hass, entry)
    async_apply_default_tax_percentages(hass, entry)
    session = async_get_clientsession(hass)
    client = EdistribucionApiClient(session, entry.data[CONF_HOST], entry.data[CONF_PORT])
    coordinator = EdistribucionCoordinator(hass, client, entry)
    await coordinator.async_load_pvpc_prices_cache()
    await coordinator.async_config_entry_first_refresh()

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    if not hass.services.has_service(DOMAIN, SERVICE_CONSULTAR_CONSUMO):

        async def _async_service_consultar_consumo(call: ServiceCall) -> dict:
            """Consulta bajo demanda un rango/fecha concretos (no solo lo que ya cachea el coordinator)."""
            target_coordinator, cont_id = _resolve_device(hass, call.data["device_id"])
            try:
                return await target_coordinator.client.async_get_consumption(
                    cont_id, call.data.get("range", "3"), call.data.get("fecha")
                )
            except EdistribucionApiError as err:
                raise ServiceValidationError(str(err)) from err

        hass.services.async_register(
            DOMAIN,
            SERVICE_CONSULTAR_CONSUMO,
            _async_service_consultar_consumo,
            schema=SERVICE_CONSULTAR_CONSUMO_SCHEMA,
            supports_response=SupportsResponse.ONLY,
        )

    if not hass.services.has_service(DOMAIN, SERVICE_EXPORTAR_PRECIOS_PVPC):

        async def _async_service_exportar_precios_pvpc(call: ServiceCall) -> dict:
            """Vuelca a CSV los precios PVPC ya cacheados (de todas las entradas de configuración,
            no solo una) — para analizarlos fuera de Home Assistant."""
            zone_filter = call.data.get("zona")
            prices_by_zone: dict[str, dict[str, float]] = {}
            for target_coordinator in hass.data.get(DOMAIN, {}).values():
                for zone, prices in target_coordinator.pvpc_prices.items():
                    prices_by_zone.setdefault(zone, {}).update(prices)
            return {"csv": pvpc_prices_to_csv(prices_by_zone, zone_filter)}

        hass.services.async_register(
            DOMAIN,
            SERVICE_EXPORTAR_PRECIOS_PVPC,
            _async_service_exportar_precios_pvpc,
            schema=SERVICE_EXPORTAR_PRECIOS_PVPC_SCHEMA,
            supports_response=SupportsResponse.ONLY,
        )

    if not hass.services.has_service(DOMAIN, SERVICE_HORAS_MAS_BARATAS_PVPC):

        async def _async_service_horas_mas_baratas_pvpc(call: ServiceCall) -> dict:
            """Ventana de N horas CONSECUTIVAS más barata a partir de ahora, con los precios PVPC
            ya cacheados — para automatizar cargas oportunistas (coche eléctrico, batería) sin
            mirar los precios a mano."""
            zone = call.data.get("zona", DEFAULT_PVPC_ZONE)
            prices: dict[str, float] = {}
            for target_coordinator in hass.data.get(DOMAIN, {}).values():
                prices.update(target_coordinator.pvpc_prices.get(zone, {}))
            result = cheapest_window(prices, call.data["horas"], dt_util.now())
            if result is None:
                raise ServiceValidationError(
                    "No hay suficientes horas consecutivas con precio publicado por delante (prueba con menos horas, "
                    "o espera a que se publiquen los precios de mañana)"
                )
            return result

        hass.services.async_register(
            DOMAIN,
            SERVICE_HORAS_MAS_BARATAS_PVPC,
            _async_service_horas_mas_baratas_pvpc,
            schema=SERVICE_HORAS_MAS_BARATAS_PVPC_SCHEMA,
            supports_response=SupportsResponse.ONLY,
        )

    if not hass.services.has_service(DOMAIN, SERVICE_RESUMEN_MENSUAL):

        async def _async_service_resumen_mensual(call: ServiceCall) -> dict:
            """Resumen del mes en curso (coste por periodo, término de potencia, excedentes) en
            texto CSV — una estimación propia, no la factura real (ver limitaciones documentadas en
            costs.py)."""
            target_coordinator, cont_id = _resolve_device(hass, call.data["device_id"])
            bundle = target_coordinator.data.get(cont_id)
            if bundle is None:
                raise ServiceValidationError("Todavía no hay datos para ese suministro")
            sp = bundle.get("supply_point") or {}
            return {"resumen": monthly_summary_csv(sp, bundle.get("month"), target_coordinator.pvpc_prices)}

        hass.services.async_register(
            DOMAIN,
            SERVICE_RESUMEN_MENSUAL,
            _async_service_resumen_mensual,
            schema=SERVICE_RESUMEN_MENSUAL_SCHEMA,
            supports_response=SupportsResponse.ONLY,
        )

    if not hass.services.has_service(DOMAIN, SERVICE_RELLENAR_HISTORICO):

        async def _async_service_rellenar_historico(call: ServiceCall) -> dict:
            """Rellena el histórico de estadísticas del Dashboard de Energía Y de coste (issue #27,
            estas últimas alimentan el acumulado del año) para los últimos `meses` (incluido el mes
            en curso, ver `months_back`) — el backfill automático del coordinator solo se repite
            día a día para el mes en curso, así que esto sirve para recuperar de golpe meses
            anteriores (recién instalada la integración, actualizando desde antes de que existieran
            las estadísticas de coste, o si vienes de otra solución). Sin `device_id`, rellena
            todos los suministros seguidos."""
            meses = call.data["meses"]
            device_id = call.data.get("device_id")

            targets: list[tuple[EdistribucionCoordinator, str, str, dict]] = []
            if device_id:
                target_coordinator, cont_id = _resolve_device(hass, device_id)
                bundle = target_coordinator.data.get(cont_id) or {}
                sp = bundle.get("supply_point") or {}
                targets.append((target_coordinator, cont_id, sp.get("cups", ""), sp))
            else:
                for target_coordinator in hass.data.get(DOMAIN, {}).values():
                    for cont_id, bundle in target_coordinator.data.items():
                        sp = bundle.get("supply_point") or {}
                        targets.append((target_coordinator, cont_id, sp.get("cups", ""), sp))

            now = dt_util.now()
            months_filled = 0
            # `carry_over` (issue #10): varios meses SEGUIDOS del mismo CUPS se escriben sin pausa
            # entre ellos, y `async_add_external_statistics` encola la escritura sin esperar a que
            # el recorder la confirme — releer la BD para el arrastre del mes siguiente podría no
            # ver todavía la del anterior. Manteniendo el `running_total` en memoria entre
            # iteraciones (ver `async_backfill_energy_statistics`/`async_backfill_cost_statistics`)
            # se evita esa carrera del todo, sin depender de ningún tiempo de confirmación del
            # recorder. Un único dict vale para energía Y coste: las claves son statistic_id
            # completos (`edistribucion:<cups>_<métrica>`), no colisionan entre sí.
            carry_over: dict[str, float] = {}
            for target_coordinator, cont_id, cups, sp in targets:
                for month_start in months_back(now, meses):
                    # `range=3` = los 30 días que TERMINAN en la fecha dada (ver month_reference_dates).
                    windows: list[dict] = []
                    for ref in month_reference_dates(month_start, now):
                        try:
                            windows.append(await target_coordinator.client.async_get_consumption(cont_id, RANGE_MONTH, ref))
                        except EdistribucionApiError as err:
                            _LOGGER.debug("Sin consumo de %s para %s: %s", cups, ref, err)
                    month_data = merge_month_windows(windows, month_start)
                    if not month_data:
                        continue
                    await async_backfill_energy_statistics(hass, cups, month_data, carry_over=carry_over)
                    await async_backfill_cost_statistics(hass, cups, sp, month_data, target_coordinator.pvpc_prices, carry_over=carry_over)
                    months_filled += 1

            return {"suministros": len(targets), "meses_rellenados": months_filled}

        hass.services.async_register(
            DOMAIN,
            SERVICE_RELLENAR_HISTORICO,
            _async_service_rellenar_historico,
            schema=SERVICE_RELLENAR_HISTORICO_SCHEMA,
            supports_response=SupportsResponse.ONLY,
        )

    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Cuando cambian las opciones (intervalo, suministros seguidos, alias), recarga la integración."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_remove_config_entry_device(hass: HomeAssistant, config_entry: ConfigEntry, device_entry: dr.DeviceEntry) -> bool:
    """Permite borrar desde HA el dispositivo de un contrato que ya no se sigue (track: false) o que
    el add-on ya no devuelve. El del contrato activo y seguido, y el del propio add-on, no."""
    ident = next((i[1] for i in device_entry.identifiers if i[0] == DOMAIN), None)
    if ident is None:
        return True  # no es nuestro: nada que proteger
    if ident == config_entry.entry_id:
        return False  # dispositivo del add-on (sensores de última/próxima actualización, botones)
    coordinator: EdistribucionCoordinator | None = hass.data.get(DOMAIN, {}).get(config_entry.entry_id)
    if coordinator is not None and coordinator.data and ident in coordinator.data:
        return False  # contrato seguido y con datos: se deja de seguir en las opciones, no se borra aquí
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        hass.data[DOMAIN].pop(entry.entry_id)
    return unloaded
