# -*- coding: utf-8 -*-
from qgis.core import (
    QgsProcessing,
    QgsProcessingException,
    QgsProcessingParameterField,
    QgsProcessingParameterFileDestination,
    QgsProcessingParameterNumber,
    QgsProcessingParameterVectorLayer,
)

from ..base import OsrmAlgorithmBase
from ..osrm_client import table, table_steps
from ..writers import write_csv, write_xlsx

HEADER = ['id_origen', 'id_destino', 'minutos', 'km']


class MatrixMXN(OsrmAlgorithmBase):

    def name(self):
        return 'matrix_mxn'

    def displayName(self):  # noqa: N802
        return ('Matriz de tiempos/distancias MxN')

    def group(self):  # noqa: N802
        return ('Matrices y asignacion')

    def groupId(self):  # noqa: N802
        return 'assignment'

    def shortHelpString(self):  # noqa: N802
        return (
            'Calcula la matriz completa tiempos/distancias de red (OSRM table) entre '
            'dos capas: fuentes (origenes) y destinos. Las peticiones se trocean '
            'respetando el limite real de celdas del servidor (--max-table-size = '
            'fuentes x destinos). Salida: tabla larga CSV/XLSX con una fila por par '
            'origen-destino.')

    def createInstance(self):  # noqa: N802
        return MatrixMXN()

    def initAlgorithm(self, config=None):  # noqa: N802
        self.addParameter(QgsProcessingParameterVectorLayer(
            'SOURCES', ('Capa de origenes (fuentes)'),
            types=[QgsProcessing.TypeVectorPoint, QgsProcessing.TypeVectorPolygon]))
        self.addParameter(QgsProcessingParameterField(
            'SOURCE_ID', ('Campo ID en origenes'),
            parentLayerParameterName='SOURCES'))
        self.addParameter(QgsProcessingParameterVectorLayer(
            'DESTS', ('Capa de destinos'),
            types=[QgsProcessing.TypeVectorPoint, QgsProcessing.TypeVectorPolygon]))
        self.addParameter(QgsProcessingParameterField(
            'DEST_ID', ('Campo ID en destinos'),
            parentLayerParameterName='DESTS'))
        self.addParameter(QgsProcessingParameterNumber(
            'MAX_CELLS', ('Max. celdas por llamada (fuentes x destinos)'),
            type=QgsProcessingParameterNumber.Integer, defaultValue=9000,
            minValue=1))
        self.addParameter(QgsProcessingParameterFileDestination(
            'OUTPUT_CSV', ('Matriz (CSV)'), fileFilter='CSV (*.csv)'))
        self.addParameter(QgsProcessingParameterFileDestination(
            'OUTPUT_XLSX', ('Matriz (XLSX, opcional)'),
            optional=True, fileFilter='XLSX (*.xlsx)'))
        # El servicio table no utiliza SNAP_RADIUS; no mostrarlo aqui.
        self.add_server_parameters(with_snap=False)

    def processAlgorithm(self, parameters, context, feedback):  # noqa: N802
        src_layer = self.parameterAsVectorLayer(parameters, 'SOURCES', context)
        dst_layer = self.parameterAsVectorLayer(parameters, 'DESTS', context)
        sid = self.parameterAsString(parameters, 'SOURCE_ID', context)
        did = self.parameterAsString(parameters, 'DEST_ID', context)
        max_cells = self.parameterAsInt(parameters, 'MAX_CELLS', context)
        out_csv = self.parameterAsFileOutput(parameters, 'OUTPUT_CSV', context)
        out_xlsx = self.parameterAsFileOutput(parameters, 'OUTPUT_XLSX', context)
        url, profile = self.resolve_server(parameters, context)

        sources = []
        empty_sources = 0
        for f in src_layer.getFeatures():
            p = self.point_in_wgs84(f.geometry(), src_layer.crs(), context)
            if p is None:
                empty_sources += 1
            else:
                sources.append((str(f[sid]), p.x(), p.y()))

        dests = []
        empty_dests = 0
        for f in dst_layer.getFeatures():
            p = self.point_in_wgs84(f.geometry(), dst_layer.crs(), context)
            if p is None:
                empty_dests += 1
            else:
                dests.append((str(f[did]), p.x(), p.y()))

        if empty_sources:
            feedback.pushWarning(('Origenes omitidos por geometría vacía: {0}').format(empty_sources))
        if empty_dests:
            feedback.pushWarning(('Destinos omitidos por geometría vacía: {0}').format(empty_dests))
        if not sources or not dests:
            raise ValueError(('Origenes y destinos deben tener elementos válidos'))
        feedback.pushInfo(('Origenes: {0} | Destinos: {1}').format(len(sources), len(dests)))

        # Fallar de inmediato si la URL/perfil son incorrectos.
        feedback.setProgressText(('Verificando servidor OSRM...'))
        self.check_server(url, profile, [(sources[0][1], sources[0][2]),
                                         (dests[0][1], dests[0][2])])

        s_step, d_step = table_steps(len(sources), len(dests), max_cells)
        feedback.pushInfo(('Bloque máximo: {0} orígenes x {1} destinos').format(s_step, d_step))

        rows = []
        n_calls = 0
        for s0 in range(0, len(sources), s_step):
            for d0 in range(0, len(dests), d_step):
                if feedback.isCanceled():
                    raise QgsProcessingException('Operación cancelada por el usuario')
                s_chunk = sources[s0:s0 + s_step]
                d_chunk = dests[d0:d0 + d_step]
                feedback.pushInfo((
                    'Bloque origenes {0}-{1} x destinos {2}-{3}').format(
                    s0, s0 + len(s_chunk) - 1, d0, d0 + len(d_chunk) - 1))
                matrix = table(
                    url, profile,
                    [(x, y) for _, x, y in s_chunk],
                    [(x, y) for _, x, y in d_chunk])
                n_calls += 1
                for i, (sid_v, _, _) in enumerate(s_chunk):
                    for k, (did_v, _, _) in enumerate(d_chunk):
                        dur, dist = matrix[i][k]
                        if dur is None:
                            continue
                        rows.append((sid_v, did_v, round(dur / 60.0, 2),
                                     round(dist / 1000.0, 3)))
                feedback.setProgress(len(rows) / (len(sources) * len(dests)) * 100.0)
        feedback.setProgress(100)

        write_csv(out_csv, HEADER, rows)
        if out_xlsx and not write_xlsx(out_xlsx, 'matriz', HEADER, out_csv):
            raise QgsProcessingException(
                'No se pudo crear el XLSX. Instala openpyxl o elimina la salida XLSX.')
        feedback.pushInfo(('Llamadas a OSRM: {0} | Pares: {1}').format(n_calls, len(rows)))
        return {'OUTPUT_CSV': out_csv, 'OUTPUT_XLSX': out_xlsx}
