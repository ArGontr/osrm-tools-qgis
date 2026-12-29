# OSRM Tools — Plugin de QGIS

Plugin de Processing para analisis de accesibilidad y asignacion masiva usando
servidores **OSRM locales**. Reemplaza los scripts sueltos de enrutamiento con
algoritmos integrados en la caja de herramientas de Procesamiento de QGIS
(batch, Modelador, ejecucion en segundo plano, progreso y cancelacion).

## Algoritmos

| Algoritmo | Que hace | Servicio OSRM |
|---|---|---|
| Enrutar 1 origen a N destinos | Un origen, N destinos; tabla + capa de lineas opcional | `route` |
| Matriz de tiempos/distancias MxN | Tabla larga origen-destino con tiempos y distancias de red | `table` |
| Asignar demanda a centros de servicio (masivo) | Cada demanda (punto, AGEB, manzana) al centro mas cercano **por red**, con filtro euclidiano previo, bloques y reanudacion | `table` |
| Rutas para asignaciones existentes | Enruta pares ya asignados (geometrias + tiempos) | `route` |

## Requisitos

- QGIS >= 3.28 (compatible con QGIS 4 y desarrollado originalmente en 3.44).
- Uno o dos servidores OSRM propios (externos o administrados por el plugin).
  El servidor administrado usa `--max-table-size 10000`; el parametro
  *Max. celdas por llamada* debe ser menor (default del plugin: 9000).
  OSRM calcula ese limite como fuentes x destinos, no como coordenadas.
- El plugin usa solo la stdlib de Python para HTTP (`urllib`); el XLSX opcional
  requiere `openpyxl` (incluido en QGIS para Windows).

## Mejoras de 0.3.0

- Reproyeccion interna de capas a EPSG:4326 y validacion de coordenadas.
- Sentido de desplazamiento demanda-centro o centro-demanda.
- Candidatos K, K adaptativo o todos los centros; K vuelve a usar el indice
  espacial sin recorrer todos los centros cuando no hay radio.
- Bloques `table` limitados por celdas y coordenadas, con subdivision ante
  errores recuperables y validacion opcional contra `route`.
- Checkpoints con manifiesto, huellas de insumos, SHA-256, bloqueo de salidas,
  respaldo de conflictos y publicacion atomica de CSV/XLSX.
- Manejo explicito de geometrias vacias, rutas ausentes y errores de escritura.
- Se conserva intacta la administracion del servidor local con Docker/binarios.

## Instalacion desde GitHub

1. Abre el [repositorio](https://github.com/ArGontr/osrm-tools-qgis), pulsa
   **Code > Download ZIP** y descomprime el archivo.
2. Dentro del ZIP localiza la carpeta `plugin/osrm_tools`.
3. En QGIS abre **Configuracion > Perfiles de usuario > Abrir carpeta del
   perfil activo**.
4. Copia la carpeta completa `osrm_tools` dentro de `python/plugins`. Si la
   carpeta `plugins` no existe, creala. La ruta final debe ser:
   ```text
   python/plugins/osrm_tools/metadata.txt
   ```
5. Reinicia QGIS y abre **Complementos > Administrar e instalar complementos >
   Instalados**. Marca la casilla de **OSRM Tools**.
6. Los algoritmos aparecen en la caja de herramientas de Procesamiento bajo
   **OSRM Tools**. Al activarlo, el plugin te ayudara a configurar el servidor
   local; selecciona **Docker (recomendado)** y pulsa **Preparar e iniciar**.

**Importante:** no instales directamente el ZIP completo descargado desde
**Code > Download ZIP** mediante **Instalar desde ZIP**, porque contiene la
carpeta intermedia `plugin`. Para ese metodo, comprime unicamente la carpeta
`osrm_tools`, de modo que `metadata.txt` quede en `osrm_tools/metadata.txt`
dentro del nuevo ZIP.

En Windows, la carpeta del perfil suele encontrarse en:
```text
%APPDATA%\QGIS\QGIS3\profiles\default\python\plugins
```
Se recomienda abrirla desde el menu de QGIS para asegurar que se utiliza el
perfil activo, especialmente si tienes varios perfiles.

## Servidor OSRM local administrado

Al activar el plugin se comprueba `http://127.0.0.1:5000`. Si ya hay un OSRM,
no se modifica. Si no, el plugin pregunta si deseas configurar uno. Tambien
puedes abrir **OSRM Tools > Servidor OSRM local…** o usar su boton de barra.

1. Elige **Docker** (recomendado y predeterminado) o **Binarios OSRM** como
   alternativa. Al actualizar, si Docker esta instalado se selecciona una vez;
   despues el plugin recuerda el motor que elijas.
2. Selecciona un `.osm.pbf` local o pega una URL HTTPS de Geofabrik, por ejemplo
   `https://download.geofabrik.de/north-america/mexico-latest.osm.pbf`.
3. Elige una carpeta con espacio suficiente. Los grafos pueden ocupar varias
   veces el tamaño del PBF y la extraccion puede requerir bastante RAM.
4. Pulsa **Preparar e iniciar**. El plugin ejecuta `osrm-extract`,
   `osrm-partition` y `osrm-customize`, y arranca MLD en el puerto 5000.
5. Selecciona **Auto (localhost:5000)** en los algoritmos, como antes.

El grafo se guarda con la huella SHA-256 del PBF y no se vuelve a procesar si
sigue siendo valido. **Cancelar operacion** interrumpe descargas y comandos.
Al cerrar QGIS o descargar el plugin se detiene unicamente el servidor creado
por el plugin; un servidor externo nunca se toca.

Docker se instala desde su pagina oficial (el boton del dialogo la abre) y debe
estar arrancado. Para binarios se descarga la version actual publicada por
[e-kotov/osrm-binaries](https://github.com/e-kotov/osrm-binaries), un proveedor
independiente de OSRM, y se valida SHA-256 antes de extraer. Estan disponibles
Windows x64, Linux x64/arm64 y macOS Intel/Apple Silicon. En Linux reciente se
requiere glibc compatible con el paquete; Docker es la alternativa si falla.

## Instalacion en desarrollo

1. Ejecuta `install_dev.ps1` (copia `plugin\osrm_tools` al perfil de QGIS).
2. Reinicia QGIS (o instala *Plugin Reloader* y recarga).
3. Activa **OSRM Tools** en Complementos > Administrar e instalar complementos.
4. Los algoritmos aparecen en el caja de herramientas de Procesamiento bajo
   **OSRM Tools**.

## Uso tipico (asignacion masiva)

1. Capa de centros de servicio (puntos) con campo ID.
2. Capa de demanda (puntos, o poligonos AGEB/manzana) con campo ID.
3. Algoritmo *Asignar demanda a centros de servicio*: K=10 candidatos
   euclidianos, radio opcional, bloques de 750, 4 hilos.
4. Salida CSV/XLSX: `id_demanda, id_centro, minutos, km, km_euclid,
   n_candidatos, radio_superado, garantia, minutos_route, km_route,
   diferencia_pct, estado`.
5. Si se cancela o quedan errores reintentables, `.parcial.csv` y su manifiesto
   permiten reanudar. Declara `NETWORK_ID` para reutilizar filas terminales;
   si cambian insumos o parametros, el avance incompatible no se mezcla.

## Estructura

```
plugin/osrm_tools/
  metadata.txt
  __init__.py
  osrm_tools_plugin.py
  icon.svg
  server/
    controller.py      # menu, arranque al activar y cierre con QGIS
    dialog.py          # configuracion, progreso y cancelacion
    manager.py         # Docker/binarios, PBF, grafo y subproceso
  processing/
    provider.py
    base.py            # parametros y utilidades comunes QGIS
    candidates.py      # seleccion K/radio mediante indice espacial
    checkpoint.py      # integridad, reanudacion y publicacion atomica
    geo.py             # distancia Haversine sin dependencias Qt
    osrm_client.py     # cliente HTTP (table/route por GET, reintentos)
    writers.py         # CSV/XLSX y utilidades de escritura
    algorithms/
      route_one_to_n.py
      matrix_mxn.py
      assign_centers.py
      routes_assigned.py
```

## Pruebas

```bash
python -m unittest discover -s tests -v
```

Las pruebas del nucleo no necesitan QGIS ni Docker. La prueba final de interfaz
y del arranque con un PBF real debe hacerse dentro de QGIS en el equipo destino.

## Empaquetado para distribucion

Comprimir la carpeta `plugin\osrm_tools` como `osrm_tools.zip` (la carpeta debe
estar en la raiz del zip). Instalar en otro equipo: Complementos > Instalar
desde ZIP.

## Licencia y contacto

Copyright (C) 2026 **ArGontr**.

OSRM Tools se distribuye bajo la **GNU General Public License, version 3 o
(at your option) any later version** (`GPL-3.0-or-later`). Esto permite usar,
estudiar, modificar y redistribuir el complemento, conservando su codigo abierto,
la atribucion y los terminos de la licencia. Consulta el texto completo en
[LICENSE](LICENSE).

Autor y contacto: [github.com/ArGontr](https://github.com/ArGontr).
