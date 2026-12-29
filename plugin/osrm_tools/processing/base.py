# -*- coding: utf-8 -*-
"""Clase base con parametros y utilidades comunes de los algoritmos OSRM."""
import math
import re
from concurrent.futures import ThreadPoolExecutor, as_completed

from qgis.core import (
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsFeature,
    QgsGeometry,
    QgsPointXY,
    QgsProcessingAlgorithm,
    QgsProcessingException,
    QgsProcessingParameterEnum,
    QgsProcessingParameterNumber,
    QgsProcessingParameterString,
    QgsWkbTypes,
)

from .osrm_client import table, validate_lonlat
from .geo import haversine_km

# (etiqueta, url por defecto, perfil OSRM)
PROFILES = [
    ('Auto (localhost:5000)', 'http://localhost:5000', 'driving'),
    ('A pie (localhost:5001)', 'http://localhost:5001', 'foot'),
]
PERFIL_PERSONALIZADO = 'Personalizada'

EPSG_4326 = QgsCoordinateReferenceSystem.fromEpsgId(4326)

# Enums con ámbito en Qt6 y fallback para Qt5/QGIS 3.
PARAMETER_INTEGER = getattr(QgsProcessingParameterNumber, 'Type',
                            QgsProcessingParameterNumber).Integer
PARAMETER_DOUBLE = getattr(QgsProcessingParameterNumber, 'Type',
                           QgsProcessingParameterNumber).Double
VECTOR_POINT = getattr(QgsProcessing, 'SourceType', QgsProcessing).TypeVectorPoint
VECTOR_POLYGON = getattr(QgsProcessing, 'SourceType', QgsProcessing).TypeVectorPolygon
GEOMETRY_POINT = getattr(QgsWkbTypes, 'GeometryType', QgsWkbTypes).PointGeometry
WKB_LINE_STRING = getattr(QgsWkbTypes, 'Type', QgsWkbTypes).LineString


class OsrmAlgorithmBase(QgsProcessingAlgorithm):

    def add_server_parameters(self, with_snap=True):
        self.addParameter(QgsProcessingParameterEnum(
            'PERFIL', ('Servidor OSRM'),
            options=[p[0] for p in PROFILES] + [PERFIL_PERSONALIZADO],
            defaultValue=0))
        self.addParameter(QgsProcessingParameterString(
            'URL', ('URL personalizada (solo si Servidor = Personalizada)'),
            defaultValue='http://localhost:5000', optional=True))
        self.addParameter(QgsProcessingParameterString(
            'CUSTOM_PROFILE', ('Perfil personalizado (p. ej. driving, foot, bike)'),
            defaultValue='driving', optional=True))
        if with_snap:
            self.addParameter(QgsProcessingParameterNumber(
                'SNAP_RADIUS', ('Radio de snap a la vialidad en "route" (m; 0 = ilimitado)'),
                type=PARAMETER_INTEGER, defaultValue=350, minValue=0))

    def resolve_server(self, parameters, context):
        idx = self.parameterAsEnum(parameters, 'PERFIL', context)
        if idx < 0 or idx > len(PROFILES):
            raise ValueError('Servidor OSRM no válido')
        if idx == len(PROFILES):
            url = self.parameterAsString(parameters, 'URL', context).strip() \
                or 'http://localhost:5000'
            profile = self.parameterAsString(parameters, 'CUSTOM_PROFILE', context).strip() \
                or 'driving'
            # El perfil forma parte de la ruta URL; evitar inyección de path.
            if not re.match(r'^[A-Za-z0-9_.-]+$', profile):
                raise ValueError('Perfil OSRM personalizado no válido: {0}'.format(profile))
            return url.rstrip('/'), profile
        return PROFILES[idx][1], PROFILES[idx][2]

    def resolve_snap_radius(self, parameters, context):
        r = self.parameterAsInt(parameters, 'SNAP_RADIUS', context)
        return r if r > 0 else None

    @staticmethod
    def representative_point(geom):
        """QgsPointXY representativo: vertice si es punto, point-on-surface si no."""
        if geom is None or geom.isEmpty():
            return None
        if geom.type() == GEOMETRY_POINT:
            if geom.isMultipart():
                points = geom.asMultiPoint()
                return points[0] if points else None
            return geom.asPoint()
        surf = geom.pointOnSurface()
        if surf is None or surf.isEmpty():
            return None
        return surf.asPoint()

    @classmethod
    def point_in_wgs84(cls, geom, source_crs, context):
        """Punto representativo transformado y validado en EPSG:4326.

        Devuelve None si la geometría está vacía. Los algoritmos deben decidir
        si omiten el elemento o detienen la ejecución.
        """
        if source_crs is None or not source_crs.isValid():
            raise ValueError('La capa no tiene un CRS válido')
        pt = cls.representative_point(geom)
        if pt is None:
            return None
        if source_crs != EPSG_4326:
            transform = QgsCoordinateTransform(
                source_crs, EPSG_4326, context.transformContext())
            pt = transform.transform(pt)
        lon, lat = validate_lonlat(pt.x(), pt.y())
        return QgsPointXY(lon, lat)

    @staticmethod
    def line_from_geojson(geom, coincident=False):
        """Convierte la línea 2D solicitada a OSRM en el hilo de procesamiento."""
        if not isinstance(geom, dict) or geom.get('type') != 'LineString':
            raise ValueError('Se esperaba una LineString')
        coords = geom.get('coordinates')
        if not isinstance(coords, list) or len(coords) < 2:
            raise ValueError('Se requieren al menos dos vértices')
        points = []
        for i, xy in enumerate(coords):
            if (not isinstance(xy, list) or len(xy) != 2 or
                    any(type(v) not in (float, int) or not math.isfinite(v) for v in xy)):
                raise ValueError('Vértice {} sin dos coordenadas finitas'.format(i))
            points.append(QgsPointXY(*validate_lonlat(*xy)))
        line = QgsGeometry.fromPolylineXY(points)
        if (line.isNull() or line.isEmpty() or line.wkbType() != WKB_LINE_STRING
                or len(line.asPolyline()) != len(points)):
            raise ValueError('Conversión incompleta a LineString')
        if line.length() == 0 and not coincident:
            raise ValueError('Línea de longitud cero con extremos solicitados distintos')
        return line

    @classmethod
    def store_route_line(cls, sink, fields, ids, minutes, km, geom, coincident, feedback):
        """Conserva los costos aunque falle la representación cartográfica."""
        label = ', '.join('{}={}'.format(k, v) for k, v in ids.items())
        if geom is None:
            feedback.reportError(label + ' · error_geometria_ausente')
            return 'error_geometria_ausente'
        try:
            line = cls.line_from_geojson(geom, coincident)
            feature = QgsFeature(fields)
            feature.setGeometry(line)
            if not feature.hasGeometry() or feature.geometry().isEmpty():
                raise ValueError('Entidad sin línea')
        except Exception as error:
            feedback.reportError('{} · error_geometria_invalida · {}'.format(label, error))
            return 'error_geometria_invalida'
        try:
            for key, value in dict(ids, minutos=minutes, km=km).items():
                feature[key] = value
            if sink is None or not sink.addFeature(feature):
                raise ValueError('El destino no aceptó la entidad')
        except Exception as error:
            feedback.reportError('{} · error_escritura_geometria · {}'.format(label, error))
            return 'error_escritura_geometria'
        return 'OK'

    @staticmethod
    def report_routes(feedback, requested, rows, with_geom, generated):
        states = [row[-1] for row in rows]
        valid = sum(row[-3] != '' and row[-2] != '' for row in rows)
        ok = states.count('OK')
        missing = states.count('error_geometria_ausente')
        invalid = states.count('error_geometria_invalida')
        rejected = states.count('error_escritura_geometria')
        cartographic = missing + invalid + rejected
        no_route = sum(s.partition(':')[0] == 'NoRoute' for s in states)
        no_segment = sum(s.partition(':')[0] == 'NoSegment' for s in states)
        unmatched = states.count('centro no encontrado')
        technical = len(rows) - ok - cartographic - no_route - no_segment - unmatched
        expected = requested if with_geom else 0
        feedback.pushInfo(
            f'Rutas solicitadas: {requested} | Registros: {len(rows)} | '
            f'Costos válidos: {valid} | OK: {ok} | Sin ruta: {no_route} | '
            f'NoSegment: {no_segment} | Errores técnicos: {technical} | '
            f'Centro no encontrado: {unmatched}')
        feedback.pushInfo(
            f'Geometrías solicitadas: {expected} | Generadas: {generated} | '
            f'Con problemas cartográficos: {cartographic} | Ausentes: {missing} | '
            f'Inválidas: {invalid} | Fallos de escritura: {rejected} | '
            f'Sin costos para generar línea: {len(rows) - valid if with_geom else 0}')
        if (requested != len(rows) or valid != ok + cartographic or
                generated != (valid - cartographic if with_geom else 0) or
                (not with_geom and cartographic)):
            feedback.reportError('Inconsistencia entre solicitudes, tabla y geometrías')

    @staticmethod
    def check_server(url, profile, points):
        """Llamada 1x1 minima para fallar rapido con mensaje claro si el
        servidor OSRM no responde o el perfil no existe, antes de procesar
        miles de filas que terminarian como 'error:'. points: [(x, y), ...]
        en lon/lat (se usan los dos primeros, o el mismo dos veces)."""
        if not points:
            raise ValueError('No hay puntos para verificar el servidor OSRM')
        (x1, y1) = points[0]
        (x2, y2) = points[1] if len(points) > 1 else points[0]
        table(url, profile, [(x1, y1)], [(x2, y2)], timeout=15)

    def run_threaded(self, items, worker, threads, feedback):
        """Ejecuta worker(item) en hilos Python; progreso y cancelacion entre items.

        REGLA DURA: los workers corren dentro del hilo-tarea de QGIS, asi que
        NINGUN objeto sip/Qt (QgsGeometry, QgsPointXY, QgsFeature, capas,
        feedback...) puede tocarse desde ellos: solo tipos Python puros
        (floats, str, tuplas) + urllib. Un worker nunca debe lanzar: convierte
        sus fallos en valores de error. Si algo aun asi escapa, ese item
        queda en None; una excepcion cruzando hacia los hilos de QGIS podria
        tumbar la app con access violation.
        """
        results = [None] * len(items)
        total = max(1, len(items))
        done = 0
        canceled = False
        with ThreadPoolExecutor(max_workers=max(1, min(threads, 16))) as ex:
            futures = {ex.submit(worker, it): i for i, it in enumerate(items)}
            for fut in as_completed(futures):
                if feedback.isCanceled():
                    canceled = True
                    for f in futures:
                        f.cancel()
                    break
                i = futures[fut]
                try:
                    results[i] = fut.result()
                except Exception as e:  # noqa: BLE001
                    results[i] = None
                    feedback.reportError(('Fallo interno en worker: {0}').format(e))
                done += 1
                feedback.setProgress(done / total * 100.0)
        if canceled:
            # No escribir ni devolver salidas parciales como si fueran resultado.
            raise QgsProcessingException('Operación cancelada por el usuario')
        return results
