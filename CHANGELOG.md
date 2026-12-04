# Changelog de la integración (custom_components/edistribucion)

El del add-on está en `edistribucion/CHANGELOG.md`.

## 1.32.4

- Estadísticas externas del panel de Energía (energía importada/exportada, coste, compensación, término de potencia): se pasa `unit_class` ("energy" en kWh, ninguno en EUR), que Home Assistant 2026.12 exige. Sin él no se escribían desde el 29-nov ("Statistics metadata must specify unit_class"); al actualizar se rellena el hueco.

## 1.32.3

- Se pueden borrar desde HA (Dispositivo → Eliminar) los dispositivos de contratos que no se siguen (`track: false`) o que el add-on ya no devuelve. El del contrato seguido con datos y el del propio add-on no se pueden borrar.
- Contratos nuevos que llegan del add-on: solo se siguen por defecto los activos (`active`); los inactivos quedan sin seguir (también en el formulario de opciones). Las opciones de seguimiento ya guardadas no cambian.
