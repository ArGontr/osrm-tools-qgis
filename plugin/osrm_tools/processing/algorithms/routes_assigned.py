# -*- coding: utf-8 -*-

from qgis.PyQt.QtCore import QVariant
from qgis.core import (
    QgsFeature,
    QgsField,
    QgsFields,
    QgsProcessing,
    QgsProcessingException,
    QgsProcessingParameterBoolean,
    QgsProcessingParameterEnum,
    QgsProcessingParameterFeatureSink,
    QgsProcessingParameterField,
    QgsProcessingParameterFileDestination,
    QgsProcessingParameterNumber,
    QgsProcessingParameterVectorLayer,
    QgsWkbTypes,
)

from ..base import OsrmAlgorithmBase, EPSG_4326
from ..osrm_client import route, OsrmError
from ..writers import write_csv, write_xlsx

HEADER = ['id_demanda', 'id_centro', 'minutos', 'km', 'estado']


class RoutesAssigned(OsrmAlgorithmBase):
    DIRECTIONS = ('Demanda → centro', 'Centro → demanda')

    def name(self):
        return 'routes_assigned'

    def displayName(self):  # noqa: N802
        return ('Rutas para asignaciones existentes')

    def group(self):  # noqa: N802
        return ('Enrutamiento')

    def groupId(self):  # noqa: N802
        return 'routing'

    def shortHelpString(self):  # noqa: N802
        return (
            'Recibe una capa de demanda que YA tiene asignado un centro de '
            'servicio y calcula, por red vial (OSRM route), la ruta real de '
            'cada elemento hacia su centro (predeterminado) o desde el centro '
            'hacia la demanda. Elige el mismo sentido que en la asignación. '
            'Los identificadores mantienen su significado. Las capas se reproyectan '
            'internamente a EPSG:4326. Devuelve tabla CSV/XLSX con tiempo y '
            'distancia de red, y opcionalmente una capa de lineas con las '
            'geometrías en EPSG:4326.')

    def createInstance(self):  # noqa: N802
        return RoutesAssigned()

    def initAlgorithm(self, config=None):  # noqa: N802
        self.addParameter(QgsProcessingParameterVectorLayer(
            'ASSIGNED', ('Capa de demanda con asignación (puntos o polígonos)'),
            types=[QgsProcessing.TypeVectorPoint, QgsProcessing.TypeVectorPolygon]))
        self.addParameter(QgsProcessingParameterField(
            'DEMAND_ID', ('Campo ID en demanda'),
            parentLayerParameterName='ASSIGNED', optional=True))
        self.addParameter(QgsProcessingParameterField(
            'CENTER_ID_FIELD', ('Campo con el ID del centro asignado'),
            parentLayerParameterName='ASSIGNED'))
        self.addParameter(QgsProcessingParameterVectorLayer(
            'CENTERS', ('Capa de centros de servicio (puntos)'),
            types=[QgsProcessing.TypeVectorPoint]))
        self.addParameter(QgsProcessingParameterField(
            'CENTER_ID', ('Campo ID en centros'),
            parentLayerParameterName='CENTERS'))
        self.addParameter(QgsProcessingParameterEnum(
            'DIRECTION', 'Sentido del desplazamiento',
            options=list(self.DIRECTIONS), defaultValue=0))
        self.addParameter(QgsProcessingParameterBoolean(
            'WITH_GEOM', ('Crear capa de líneas de ruta'), defaultValue=True))
        self.addParameter(QgsProcessingParameterNumber(
            'THREADS', ('Hilos paralelos'),
            type=QgsProcessingParameterNumber.Integer, defaultValue=4,
            minValue=1, maxValue=16))
        self.addParameter(QgsProcessingParameterFileDestination(
            'OUTPUT_CSV', ('Tabla de resultados (CSV)'),
            fileFilter='CSV (*.csv)'))
        self.addParameter(QgsProcessingParameterFileDestination(
            'OUTPUT_XLSX', ('Tabla de resultados (XLSX, opcional)'),
            optional=True, fileFilter='XLSX (*.xlsx)'))
        self.addParameter(QgsProcessingParameterFeatureSink(
            'ROUTES', ('Rutas (líneas)'), optional=True))
        self.add_server_parameters()

    def processAlgorithm(self, parameters, context, feedback):  # noqa: N802
        assigned_layer = self.parameterAsVectorLayer(parameters, 'ASSIGNED', context)
        centers_layer = self.parameterAsVectorLayer(parameters, 'CENTERS', context)
        dem_id_f = self.parameterAsString(parameters, 'DEMAND_ID', context)
        center_ref_f = self.parameterAsString(parameters, 'CENTER_ID_FIELD', context)
        cid = self.parameterAsString(parameters, 'CENTER_ID', context)
        with_geom = self.parameterAsBoolean(parameters, 'WITH_GEOM', context)
        threads = self.parameterAsInt(parameters, 'THREADS', context)
        out_csv = self.parameterAsFileOutput(parameters, 'OUTPUT_CSV', context)
        out_xlsx = self.parameterAsFileOutput(parameters, 'OUTPUT_XLSX', context)
        url, profile = self.resolve_server(parameters, context)
        snap = self.resolve_snap_radius(parameters, context)
        direction = self.parameterAsEnum(parameters, 'DIRECTION', context)
        feedback.pushInfo('Sentido del desplazamiento: ' + self.DIRECTIONS[direction])

        centers = {}
        seen_center_ids = set()
        empty_centers = 0

        for f in centers_layer.getFeatures():
            center_key = str(f[cid])
            if center_key in seen_center_ids:
                raise ValueError(
                    'La capa de centros tiene IDs duplicados: {0}'.format(center_key))
            seen_center_ids.add(center_key)

            p = self.point_in_wgs84(
                f.geometry(), centers_layer.crs(), context)
            if p is None:
                empty_centers += 1
            else:
                centers[center_key] = (p.x(), p.y())

        if empty_centers:
            feedback.pushWarning(
                'Centros omitidos por geometría vacía: {0}'.format(empty_centers))
        if not centers:
            raise ValueError('La capa de centros no tiene elementos válidos')

        feedback.pushInfo(('Centros válidos: {0}').format(len(centers)))

        pairs = []
        empty_assigned = 0

        for f in assigned_layer.getFeatures():
            dem_id = str(f[dem_id_f]) if dem_id_f else str(f.id())
            ref = f[center_ref_f]

            if ref is None or str(ref) not in centers:
                pairs.append((
                    dem_id,
                    str(ref) if ref is not None else '',
                    None, None, None, None
                ))
                continue

            p = self.point_in_wgs84(
                f.geometry(), assigned_layer.crs(), context)
            if p is None:
                empty_assigned += 1
                continue

            demand = (p.x(), p.y())
            center = centers[str(ref)]
            origin, destination = (demand, center) if direction == 0 else (center, demand)
            pairs.append((dem_id, str(ref), *origin, *destination))

        if empty_assigned:
            feedback.pushWarning(
                'Demandas omitidas por geometría vacía: {0}'.format(empty_assigned))
        if not pairs:
            raise ValueError(
                'No hay pares demanda-centro válidos para enrutar')

        feedback.pushInfo(('Pares a enrutar: {0}').format(len(pairs)))

        probe = next((p for p in pairs if p[4] is not None), None)
        if probe is None:
            raise ValueError(
                'Ningún elemento tiene un centro asignado existente; '
                'no es posible verificar OSRM')

        feedback.setProgressText(('Verificando servidor OSRM...'))
        self.check_server(
            url,
            profile,
            [(probe[2], probe[3]), (probe[4], probe[5])]
        )

        sink = None
        dest_id = None
        fields = None

        if with_geom:
            fields = QgsFields()
            fields.append(QgsField('id_demanda', QVariant.String))
            fields.append(QgsField('id_centro', QVariant.String))
            fields.append(QgsField('km', QVariant.Double))
            fields.append(QgsField('minutos', QVariant.Double))
            sink, dest_id = self.parameterAsSink(
                parameters,
                'ROUTES',
                context,
                fields,
                QgsWkbTypes.LineString,
                EPSG_4326
            )

        def worker(item):
            dem_id, center_id, from_x, from_y, to_x, to_y = item

            if from_x is None:
                return (
                    dem_id,
                    center_id,
                    None,
                    None,
                    'centro no encontrado',
                    None
                )

            try:
                result = route(
                    url,
                    profile,
                    (from_x, from_y),
                    (to_x, to_y),
                    snap_radius=snap,
                    with_geometry=with_geom
                )
                return (
                    dem_id,
                    center_id,
                    result['duration_s'],
                    result['distance_m'],
                    'OK',
                    result.get('geometry')
                )
            except OsrmError as e:
                return (
                    dem_id,
                    center_id,
                    None,
                    None,
                    str(e),
                    None
                )
            except Exception as e:  # noqa: BLE001
                return (
                    dem_id,
                    center_id,
                    None,
                    None,
                    'error interno: {0}'.format(e),
                    None
                )

        feedback.setProgressText(('Consultando OSRM (route)...'))
        results = self.run_threaded(pairs, worker, threads, feedback)

        rows = []
        generated = 0
        for item, result in zip(pairs, results):
            if result is None:
                rows.append((item[0], item[1], '', '', 'error interno'))
                continue

            dem_id, center_id, duration, distance, estado, geometry = result

            if estado != 'OK':
                rows.append((dem_id, center_id, '', '', estado))
                continue

            minutes = round(duration / 60.0, 2)
            kilometers = round(distance / 1000.0, 3)
            if with_geom:
                estado = self.store_route_line(
                    sink, fields, {'id_demanda': dem_id, 'id_centro': center_id},
                    minutes, kilometers, geometry, item[2:4] == item[4:6], feedback)
                generated += int(estado == 'OK')
            rows.append((dem_id, center_id, minutes, kilometers, estado))

        write_csv(out_csv, HEADER, rows)

        if out_xlsx and not write_xlsx(
                out_xlsx, 'rutas', HEADER, out_csv):
            raise QgsProcessingException(
                'No se pudo crear el XLSX. Instala openpyxl o elimina '
                'la salida XLSX.'
            )

        self.report_routes(feedback, len(pairs), rows, with_geom, generated)
        return {
            'OUTPUT_CSV': out_csv,
            'OUTPUT_XLSX': out_xlsx,
            'ROUTES': dest_id
        }
