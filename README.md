# Autocarga de modelos Strata para OpenCode

Inicia un coordinador local que carga modelos Strata bajo demanda, serializa las generaciones y libera el motor tras un periodo de inactividad.

## Características

- Arranque del coordinador al cargar el plugin, sin cargar un modelo hasta la primera petición.
- Un único preset activo y exclusión durante toda la generación en streaming.
- Cambio coordinado entre variantes Compact y UD-Q4, con contextos de 64K, 96K y 128K.
- Liberación del motor después de 600 segundos sin peticiones, contados desde el final de la respuesta.
- Coordinador compartido entre proyectos para conservar las peticiones activas al cerrar una sesión.

## Requisitos

- OpenCode **2.6.4**.
- Node.js 24 o posterior para las pruebas de lógica; Node.js 26.4 o posterior para el runtime Node de OpenTUI.

## Instalación

Desde la raíz del repositorio:

```sh
npm ci
```

Añade la ruta absoluta del repositorio a la lista `plugins` de `opencode.json` en el directorio de configuración de OpenCode, sin sustituir las entradas existentes:

```json
{
  "plugins": [
    "C:/plugins/strata-autoload"
  ]
}
```

Sustituye la ruta del ejemplo por la ubicación real y reinicia OpenCode. La entrada de servidor se carga desde este paquete.

## Funcionamiento

Requiere Strata para Windows instalado en `%LOCALAPPDATA%/Strata/terminal/current`, incluido su Python privado. Deben existir los presets `Qwen4 Compact 64K`, `96K` y `128K`, y sus equivalentes `Qwen4 UD-Q4_K_XL`. Los modelos y presets se administran en Strata.

El gateway escucha en `http://127.0.0.1:8765`; el motor interno utiliza `127.0.0.1:9090`. Las rutas de proveedor son `/compact/{64|96|128}/v1` y `/ud-q4/{64|96|128}/v1`. Configura el proveedor compatible con OpenAI de OpenCode para usar la ruta correspondiente. Los identificadores son `qwen4-35b-a3b-compact` y `qwen4-35b-a3b-ud-q4_k_xl`.

`GET /status` informa de fase, variante, contexto e inactividad. Los registros se guardan en `%LOCALAPPDATA%/Strata/opencode-router/`. El lanzador opcional `scripts/local.ps1` permite solicitar una carga o liberar el motor con `-Detener`.

## Compatibilidad y límites

Solo administra motores iniciados a través del coordinador, no Ollama ni otras instancias independientes. La primera petición y los cambios de preset requieren tiempo de carga. Liberar el motor elimina su caché de cálculo, no las conversaciones. Un fallo de limpieza bloquea nuevas cargas hasta confirmar la liberación. La integración de modelos reales requiere hardware, archivos y presets compatibles.

## Desarrollo

```sh
python -B -m unittest discover -s scripts -p test_router.py -v
```

Las pruebas de lógica no sustituyen la comprobación interactiva en OpenCode. Cualquier cambio en adaptadores internos requiere verificar la versión del host y el ciclo de activación y descarga.
