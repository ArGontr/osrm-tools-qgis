"""Asignación de demanda a centros usando OSRM.

Incluye:
- reproyección a EPSG:4326 para OSRM;
- índice espacial métrico local;
- sentido explícito demanda->centro / centro->demanda;
- candidatos K, K adaptativo o todos los centros;
- checkpoint con manifiesto de compatibilidad;
- reducción recursiva de bloques con errores;
- validación opcional table vs route.
"""
import hashlib
import json
import math
import os
from time import monotonic
from uuid import uuid4
from queue import SimpleQueue
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from qgis.core import QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsFeature, QgsGeometry, QgsPointXY, QgsProcessing, QgsProcessingException, QgsProcessingParameterBoolean, QgsProcessingParameterEnum, QgsProcessingParameterString, QgsProcessingParameterField, QgsProcessingParameterFileDestination, QgsProcessingParameterNumber, QgsProcessingParameterVectorLayer, QgsSpatialIndex
from ..base import OsrmAlgorithmBase, EPSG_4326, haversine_km
from ..candidates import initial_candidates
from ..osrm_client import OsrmError, table, route, probe_data_version
from ..checkpoint import Progress, locked, now, _write_json_atomic
PLUGIN_VERSION = '0.3.1'
HEADER = ['id_demanda', 'id_centro', 'minutos', 'km', 'km_euclid', 'n_candidatos', 'radio_superado', 'garantia', 'minutos_route', 'km_route', 'diferencia_pct', 'estado']
STATUS_COL = len(HEADER) - 1
TERMINAL_STATES = ('OK', 'sin_ruta', 'divergencia_table_route')
CANDIDATE_MODE_K = 0
CANDIDATE_MODE_ADAPTIVE = 1
CANDIDATE_MODE_ALL = 2
DIRECTION_DEMAND_TO_CENTER = 0
DIRECTION_CENTER_TO_DEMAND = 1

class AssignCenters(OsrmAlgorithmBase):

    def name(self):
        return 'assign_centers'

    def displayName(self):
        return 'Asignar demanda a centros de servicio (masivo)'

    def group(self):
        return 'Matrices y asignación'

    def groupId(self):
        return 'assignment'

    def shortHelpString(self):
        return 'Asigna cada demanda al centro de menor tiempo de red mediante OSRM table. Las capas se reproyectan a EPSG:4326 y el índice de candidatos se calcula en una proyección métrica local.\n\nK fijo limita los vecinos por distancia esférica. K adaptativo duplica el conjunto hasta el máximo configurado sin poda por velocidad. Ambos pueden omitir el centro más rápido. Todos los centros compara los tiempos table del universo elegible. Si el radio deja el conjunto vacío se usa el más cercano (radio_superado=SI).\n\nLa garantía describe la cobertura de table. SIN_RUTA_PARCIAL no descarta rutas fuera de los candidatos. El respaldo fuera del radio y las divergencias no certifican mínimos interiores.\n\nEl sentido puede ser demanda→centro o centro→demanda. Este parámetro es importante en redes con vías de un solo sentido.\n\nPara reanudar filas terminales indica NETWORK_ID de la red utilizada. El avance usa .parcial.csv y un manifiesto propio. Con errores pendientes solo se devuelve el parcial. El checkpoint guarda un manifiesto con los parámetros e insumos. Si cambia cualquiera de ellos, el archivo parcial no se reutiliza silenciosamente.\n\nOpcionalmente puede validarse el par seleccionado con el servicio OSRM route. Table y route pueden diferir ligeramente; por eso la salida incluye la diferencia porcentual.'

    def createInstance(self):
        return AssignCenters()

    def initAlgorithm(self, config=None):
        self.addParameter(QgsProcessingParameterVectorLayer('DEMAND', 'Capa de demanda (puntos o polígonos)', types=[QgsProcessing.TypeVectorPoint, QgsProcessing.TypeVectorPolygon]))
        self.addParameter(QgsProcessingParameterField('DEMAND_ID', 'Campo ID en demanda', parentLayerParameterName='DEMAND'))
        self.addParameter(QgsProcessingParameterVectorLayer('CENTERS', 'Capa de centros de servicio (puntos)', types=[QgsProcessing.TypeVectorPoint]))
        self.addParameter(QgsProcessingParameterField('CENTER_ID', 'Campo ID en centros', parentLayerParameterName='CENTERS'))
        self.addParameter(QgsProcessingParameterEnum('DIRECTION', 'Sentido del desplazamiento', options=['Demanda → centro', 'Centro → demanda'], defaultValue=DIRECTION_DEMAND_TO_CENTER))
        self.addParameter(QgsProcessingParameterEnum('CANDIDATE_MODE', 'Candidatos a evaluar', options=['K vecinos por distancia esférica — heurístico', 'K adaptativo hasta el máximo configurado', 'Todos los centros elegibles — exhaustivo table'], defaultValue=CANDIDATE_MODE_K))
        self.addParameter(QgsProcessingParameterNumber('K', 'K inicial de centros vecinos', type=QgsProcessingParameterNumber.Integer, defaultValue=10, minValue=1, maxValue=999))
        self.addParameter(QgsProcessingParameterNumber('ADAPTIVE_MAX_K', 'Máximo K en modo adaptativo', type=QgsProcessingParameterNumber.Integer, defaultValue=100, minValue=1, maxValue=100000))
        self.addParameter(QgsProcessingParameterNumber('MAX_RADIUS_KM', 'Radio esférico máximo (km; 0 = sin límite)', type=QgsProcessingParameterNumber.Double, defaultValue=0.0, minValue=0.0))
        self.addParameter(QgsProcessingParameterNumber('CHUNK', 'Demandas máximas por bloque en modo K fijo', type=QgsProcessingParameterNumber.Integer, defaultValue=750, minValue=1, maxValue=5000))
        self.addParameter(QgsProcessingParameterNumber('THREADS', 'Hilos paralelos', type=QgsProcessingParameterNumber.Integer, defaultValue=4, minValue=1, maxValue=8))
        self.addParameter(QgsProcessingParameterNumber('MAX_CELLS', 'Máximo de celdas por llamada table (fuentes × destinos)', type=QgsProcessingParameterNumber.Integer, defaultValue=9000, minValue=1))
        self.addParameter(QgsProcessingParameterNumber('MAX_COORDS', 'Máximo de coordenadas únicas por llamada', type=QgsProcessingParameterNumber.Integer, defaultValue=2000, minValue=2))
        self.addParameter(QgsProcessingParameterBoolean('VALIDATE_WITH_ROUTE', 'Validar asignación con OSRM route', defaultValue=False))
        self.addParameter(QgsProcessingParameterNumber('ROUTE_TOLERANCE_PCT', 'Tolerancia table/route (%)', type=QgsProcessingParameterNumber.Double, defaultValue=2.0, minValue=0.0))
        self.addParameter(QgsProcessingParameterNumber('ROUTE_TOLERANCE_MIN', 'Tolerancia table/route adicional (minutos)', type=QgsProcessingParameterNumber.Double, defaultValue=0.5, minValue=0.0))
        self.addParameter(QgsProcessingParameterBoolean('CHECKPOINT', 'Guardar avance reanudable', defaultValue=True))
        self.addParameter(QgsProcessingParameterEnum('CHECKPOINT_CONFLICT', 'Si el checkpoint no es compatible', options=['Detener con error', 'Reiniciar con copia del parcial incompatible'], defaultValue=0))
        self.addParameter(QgsProcessingParameterString('NETWORK_ID', 'Identificador de red declarado por el operador (necesario para reutilizar filas)', optional=True, defaultValue=''))
        self.addParameter(QgsProcessingParameterFileDestination('OUTPUT_CSV', 'Asignaciones (CSV)', fileFilter='CSV (*.csv)'))
        self.addParameter(QgsProcessingParameterFileDestination('OUTPUT_XLSX', 'Asignaciones (XLSX, opcional)', optional=True, fileFilter='XLSX (*.xlsx)'))
        self.add_server_parameters(with_snap=False)

    @staticmethod
    def _retryable_error(error):
        return isinstance(error, OsrmError) and error.retryable

    @classmethod
    def _table_with_retry(cls, url, profile, sources, destinations, timeout=180, retries=3, backoff=1.5):
        return table(url, profile, sources, destinations, timeout=timeout, retries=retries, backoff=backoff)

    @classmethod
    def _route_with_retry(cls, url, profile, origin, destination, timeout=180, retries=2, backoff=1.5):
        return route(url, profile, origin, destination, timeout=timeout, retries=retries, backoff=backoff)

    @classmethod
    def _table_robust(cls, url, profile, sources, destinations, depth=0, max_depth=10):
        """Solo devuelve matrices completas. Los fallos invalidan el bloque."""
        try:
            return cls._table_with_retry(url, profile, sources, destinations)
        except OsrmError as error:
            if not error.splittable:
                raise
            if depth >= max_depth or len(sources) == len(destinations) == 1:
                raise OsrmError('SubdivisionExhausted', '{} (nivel {})'.format(error, depth)) from error
            if len(sources) >= len(destinations):
                half = max(1, len(sources) // 2)
                first = cls._table_robust(url, profile, sources[:half], destinations, depth + 1, max_depth)
                second = cls._table_robust(url, profile, sources[half:], destinations, depth + 1, max_depth)
                return first + second
            half = max(1, len(destinations) // 2)
            first = cls._table_robust(url, profile, sources, destinations[:half], depth + 1, max_depth)
            second = cls._table_robust(url, profile, sources, destinations[half:], depth + 1, max_depth)
            return [row_first + row_second for row_first, row_second in zip(first, second)]

    @staticmethod
    def _merge_matrix_rows(first, second):
        return [row_first + row_second for row_first, row_second in zip(first, second)]

    @staticmethod
    def _layer_fingerprint(layer, id_field, records, empty_ids):
        """Huella estable de una capa para validación de checkpoints."""
        digest = hashlib.sha256()
        values = [layer.source(), layer.crs().authid(), layer.crs().toProj(), id_field, len(records), len(empty_ids)]
        provider = layer.dataProvider()
        if provider is not None:
            values.append(provider.name())
        for value in values:
            digest.update(str(value).encode('utf-8'))
            digest.update(b'\x00')
        for record in sorted(records, key=lambda item: str(item[0])):
            for value in record:
                digest.update(str(value).encode('utf-8'))
                digest.update(b'\x00')
        for value in sorted((str(item) for item in empty_ids)):
            digest.update(value.encode('utf-8'))
            digest.update(b'\x00')
        return digest.hexdigest()

    def processAlgorithm(self, parameters, context, feedback):
        output = self.parameterAsFileOutput(parameters, 'OUTPUT_CSV', context)
        xlsx = self.parameterAsFileOutput(parameters, 'OUTPUT_XLSX', context)
        run = dict(run_id=uuid4().hex, started_utc=now(), status='running', output=output, previous=0, current=0, pending=None)
        summary = output + '.run-' + run['run_id'] + '.json'
        try:
            with locked([output, xlsx, output + '.parcial.csv', output + '.manifest.json', output + '.parcial.csv.manifest.json']):
                _write_json_atomic(summary, run)
                return self._execute(parameters, context, feedback, run, output, xlsx)
        except Exception as error:
            run.update(status='failed', error=str(error))
            raise
        finally:
            run['ended_utc'] = now()
            _write_json_atomic(summary, run)
            feedback.pushInfo('Ejecución {}. Resumen: {}'.format(run['status'], summary))

    def _execute(self, parameters, context, feedback, run, out_csv, out_xlsx):
        demand_layer = self.parameterAsVectorLayer(parameters, 'DEMAND', context)
        centers_layer = self.parameterAsVectorLayer(parameters, 'CENTERS', context)
        demand_id_field = self.parameterAsString(parameters, 'DEMAND_ID', context)
        center_id_field = self.parameterAsString(parameters, 'CENTER_ID', context)
        direction = self.parameterAsEnum(parameters, 'DIRECTION', context)
        demand_to_center = direction == DIRECTION_DEMAND_TO_CENTER
        candidate_mode = self.parameterAsEnum(parameters, 'CANDIDATE_MODE', context)
        k = self.parameterAsInt(parameters, 'K', context)
        adaptive_max_k = self.parameterAsInt(parameters, 'ADAPTIVE_MAX_K', context)
        radius_km = self.parameterAsDouble(parameters, 'MAX_RADIUS_KM', context)
        chunk_size = self.parameterAsInt(parameters, 'CHUNK', context)
        threads = self.parameterAsInt(parameters, 'THREADS', context)
        max_cells = self.parameterAsInt(parameters, 'MAX_CELLS', context)
        max_coords = self.parameterAsInt(parameters, 'MAX_COORDS', context)
        validate_with_route = self.parameterAsBoolean(parameters, 'VALIDATE_WITH_ROUTE', context)
        route_tolerance_pct = self.parameterAsDouble(parameters, 'ROUTE_TOLERANCE_PCT', context)
        route_tolerance_min = self.parameterAsDouble(parameters, 'ROUTE_TOLERANCE_MIN', context)
        checkpoint = self.parameterAsBoolean(parameters, 'CHECKPOINT', context)
        checkpoint_conflict = self.parameterAsEnum(parameters, 'CHECKPOINT_CONFLICT', context)
        network_id = self.parameterAsString(parameters, 'NETWORK_ID', context).strip() if 'NETWORK_ID' in parameters else ''
        if network_id:
            feedback.pushInfo('Red declarada por operador, sin verificación independiente: ' + network_id)
        else:
            feedback.pushWarning('Red sin identificar. No se reutilizarán filas terminales.')
        url, profile = self.resolve_server(parameters, context)
        if candidate_mode == CANDIDATE_MODE_ADAPTIVE:
            if min(k, adaptive_max_k) < 1:
                raise ValueError('K y ADAPTIVE_MAX_K deben ser positivos')
            if k > adaptive_max_k:
                feedback.pushWarning('K inicial limitado por ADAPTIVE_MAX_K')
        center_points = {}
        center_records = []
        empty_center_ids = []
        invalid_center_ids = []
        if not centers_layer.crs().isValid():
            raise ValueError('La capa de centros no tiene un CRS válido')
        seen_center_ids = set()
        for feature in centers_layer.getFeatures():
            center_key = str(feature[center_id_field])
            if feature[center_id_field] is None or not center_key.strip():
                raise ValueError('Identificador vacío: center')
            if center_key in seen_center_ids:
                raise ValueError('La capa de centros tiene IDs duplicados: {0}'.format(center_key))
            seen_center_ids.add(center_key)
            geometry = feature.geometry()
            if geometry.isEmpty():
                empty_center_ids.append(center_key)
                continue
            try:
                if not geometry.isGeosValid():
                    raise ValueError('geometría inválida')
                point = self.point_in_wgs84(geometry, centers_layer.crs(), context)
                if point is None:
                    raise ValueError('sin punto representativo')
            except ValueError as error:
                invalid_center_ids.append(center_key)
                feedback.pushWarning('Centro excluido {}: {}'.format(center_key, error))
                continue
            center_points[feature.id()] = (center_key, point.x(), point.y())
            center_records.append((center_key, point.x(), point.y()))
        if not center_points:
            run['centers'] = dict(original_count=len(seen_center_ids), feature_count=0, empty_ids=empty_center_ids, invalid_ids=invalid_center_ids)
            raise ValueError('Sin centros válidos. IDs excluidos: {}'.format(', '.join(empty_center_ids + invalid_center_ids)))
        if empty_center_ids:
            feedback.pushWarning('Centros omitidos por geometría vacía ({}): {}'.format(len(empty_center_ids), ', '.join(empty_center_ids)))
        feedback.pushInfo('Centros válidos: {0}'.format(len(center_points)))
        all_center_ids = list(center_points.keys())
        metric_crs = QgsCoordinateReferenceSystem()
        lon0 = sum((center_points[fid][1] for fid in all_center_ids)) / len(all_center_ids)
        lat0 = sum((center_points[fid][2] for fid in all_center_ids)) / len(all_center_ids)
        proj = '+proj=aeqd +lat_0={0} +lon_0={1} +datum=WGS84 +units=m +no_defs'.format(lat0, lon0)
        metric_crs.createFromProj(proj)
        if not metric_crs.isValid():
            raise ValueError('No se pudo crear el CRS métrico local para el índice espacial')
        metric_transform = QgsCoordinateTransform(EPSG_4326, metric_crs, context.transformContext())
        spatial_index = QgsSpatialIndex()
        metric_points = {}
        for fid in all_center_ids:
            _, lon, lat = center_points[fid]
            metric_point = metric_transform.transform(QgsPointXY(lon, lat))
            metric_points[fid] = (metric_point.x(), metric_point.y())
            index_feature = QgsFeature()
            index_feature.setId(fid)
            index_feature.setGeometry(QgsGeometry.fromPointXY(metric_point))
            spatial_index.insertFeature(index_feature)
        feedback.setProgressText('Construyendo candidatos...')
        demand = []
        demand_records = []
        empty_demand_ids = []
        seen_demand_ids = set()
        for feature in demand_layer.getFeatures():
            demand_key = str(feature[demand_id_field])
            if feature[demand_id_field] is None or not demand_key.strip():
                raise ValueError('Identificador vacío: demand')
            if demand_key in seen_demand_ids:
                raise ValueError('La capa de demanda tiene IDs duplicados: {0}. Los IDs deben ser únicos para reanudar correctamente.'.format(demand_key))
            seen_demand_ids.add(demand_key)
            wgs_point = self.point_in_wgs84(feature.geometry(), demand_layer.crs(), context)
            if wgs_point is None:
                empty_demand_ids.append(demand_key)
                continue
            metric_point = metric_transform.transform(wgs_point)
            metric_x = metric_point.x()
            metric_y = metric_point.y()
            candidates, radius_flag = self._initial_candidates(spatial_index=spatial_index, center_points=center_points, all_center_ids=all_center_ids, demand_lon=wgs_point.x(), demand_lat=wgs_point.y(), demand_metric_x=metric_x, demand_metric_y=metric_y, candidate_mode=candidate_mode, k=k, adaptive_max_k=adaptive_max_k, radius_km=radius_km)
            demand.append((demand_key, wgs_point.x(), wgs_point.y(), candidates, radius_flag, metric_x, metric_y))
            demand_records.append((demand_key, wgs_point.x(), wgs_point.y()))
        if empty_demand_ids:
            feedback.pushWarning('Demandas omitidas por geometría vacía: {0}'.format(len(empty_demand_ids)))
        feedback.pushInfo('Demanda válida total: {0}'.format(len(demand)))
        partial = out_csv + '.parcial.csv'
        operational = dict(threads=threads, chunk=chunk_size, max_cells=max_cells, max_coords=max_coords, checkpoint=checkpoint, checkpoint_conflict=checkpoint_conflict)
        parameter_state = {'direction': int(direction), 'demand_to_center': bool(demand_to_center), 'candidate_mode': int(candidate_mode), 'guarantee_policy': 'scope_05', 'candidate_policy': 'haversine_no_pruning_03', 'k': int(k), 'adaptive_max_k': int(adaptive_max_k), 'max_radius_km': float(radius_km), 'validate_with_route': bool(validate_with_route), 'route_tolerance_pct': float(route_tolerance_pct), 'route_tolerance_min': float(route_tolerance_min), 'demand_id_field': demand_id_field, 'center_id_field': center_id_field}
        manifest = {'manifest_version': 3, 'network': {'operator_id': network_id or None, 'verified': False}, 'operational': operational, 'checkpoint_policy': 'validated_06', 'terminal_states': list(TERMINAL_STATES), 'plugin_version': PLUGIN_VERSION, 'algorithm': 'assign_centers', 'output_header': HEADER, 'server_url': url, 'profile': profile, 'parameters': parameter_state, 'demand': {'name': demand_layer.name(), 'crs': demand_layer.crs().authid(), 'crs_wkt': demand_layer.crs().toWkt(), 'original_count': len(seen_demand_ids), 'fingerprint': self._layer_fingerprint(demand_layer, demand_id_field, demand_records, empty_demand_ids), 'feature_count': len(demand_records), 'empty_count': len(empty_demand_ids), 'empty_ids': sorted(empty_demand_ids)}, 'centers': {'name': centers_layer.name(), 'crs': centers_layer.crs().authid(), 'crs_wkt': centers_layer.crs().toWkt(), 'original_count': len(seen_center_ids), 'fingerprint': self._layer_fingerprint(centers_layer, center_id_field, center_records, empty_center_ids), 'feature_count': len(center_records), 'empty_count': len(empty_center_ids), 'empty_ids': sorted(empty_center_ids), 'invalid_ids': sorted(invalid_center_ids)}}
        center_points_worker = center_points
        run.update(demand=manifest['demand'], centers=manifest['centers'], parameters=parameter_state, operational=operational, network=manifest['network'], server_url=url, profile=profile, pending=len(demand), plugin_version=PLUGIN_VERSION, checkpoint_policy=manifest['checkpoint_policy'], recorded=0, unprocessed=len(demand), retryable=0, states={}, guarantees={}, technical=0, exhaustive=0, heuristic=0, fallback=0)
        for section in ('demand', 'centers'):
            counts = manifest[section]
            if counts['original_count'] != counts['feature_count'] + counts['empty_count'] + len(counts.get('invalid_ids', [])):
                raise QgsProcessingException('Recuento incoherente: ' + section)
        if not demand:
            raise QgsProcessingException('No hay demandas válidas para publicar')
        if feedback.isCanceled():
            run['status'] = 'cancelled'
            return {}
        feedback.setProgressText('Verificando servidor OSRM...')
        try:
            manifest['network']['data_version'] = probe_data_version(url, profile, [(x, y) for _, x, y in center_points.values()])
        except Exception as error:
            raise ValueError('No se pudo usar el servidor OSRM en {0} con perfil {1}: {2}'.format(url, profile, error))

        def result_scope(item):
            evaluated = set(item[3]) if item[3] is not None else center_points_worker
            if item[4] == 'SI':
                return ('RESPALDO_FUERA_RADIO', 'SIN_RUTA_RESPALDO')
            complete = len(evaluated) == len(center_points_worker)
            if radius_km > 0:
                if not complete and candidate_mode != CANDIDATE_MODE_ALL:
                    complete = not any((fid not in evaluated and haversine_km(item[1], item[2], lon, lat) <= radius_km for fid, (_, lon, lat) in center_points_worker.items()))
                if complete or candidate_mode == CANDIDATE_MODE_ALL:
                    return ('OPTIMO_TABLE_FILTRADO', 'SIN_RUTA_RADIO')
            elif complete:
                return ('OPTIMO_TABLE', 'SIN_RUTA_TOTAL')
            partial = 'HEURISTICO_K' if candidate_mode == CANDIDATE_MODE_K else 'HEURISTICO_K_ADAPTATIVO'
            return (partial, 'SIN_RUTA_PARCIAL')
        progress = Progress(out_csv, manifest, run, TERMINAL_STATES)
        done_ids = progress.prepare({item[0]: item for item in demand}, {v[0]: fid for fid, v in center_points.items()}, result_scope, checkpoint, checkpoint_conflict == 1, feedback)
        feedback.pushInfo('Demandas terminales reutilizadas: {}'.format(len(done_ids)))
        pending = [item for item in demand if item[0] not in done_ids]
        chunks = []
        if candidate_mode == CANDIDATE_MODE_K:
            current = []
            union = set()
            for item in pending:
                item_candidates = set(item[3])
                if len(item_candidates) + 1 > max_coords:
                    raise ValueError('Una demanda tiene {0} candidatos y supera el máximo de coordenadas por llamada ({1}).'.format(len(item_candidates), max_coords))
                if len(item_candidates) > max_cells:
                    raise ValueError('Una demanda tiene {0} candidatos y supera el máximo de celdas por llamada ({1}).'.format(len(item_candidates), max_cells))
                new_union = union | item_candidates
                new_coords = len(new_union) + len(current) + 1
                new_cells = len(new_union) * (len(current) + 1)
                if current and (new_coords > max_coords or new_cells > max_cells or len(current) >= chunk_size):
                    chunks.append(current)
                    current = []
                    union = set()
                    new_union = item_candidates
                current.append(item)
                union = new_union
            if current:
                chunks.append(current)
        else:
            chunks = [[item] for item in pending]
        feedback.pushInfo('Bloques a procesar: {0}'.format(len(chunks)))
        all_center_ids_worker = all_center_ids

        def candidates_for_item(item):
            candidates = item[3]
            if candidates is not None:
                return list(candidates)
            return sorted(all_center_ids_worker, key=lambda fid: (haversine_km(item[1], item[2], *center_points_worker[fid][1:]), str(center_points_worker[fid][0])))

        def evaluate_pairs(center_ids, demand_items):
            if demand_to_center:
                sources = [(item[1], item[2]) for item in demand_items]
                destinations = [(center_points_worker[fid][1], center_points_worker[fid][2]) for fid in center_ids]
            else:
                sources = [(center_points_worker[fid][1], center_points_worker[fid][2]) for fid in center_ids]
                destinations = [(item[1], item[2]) for item in demand_items]
            matrix = AssignCenters._table_robust(url, profile, sources, destinations)
            results = {}
            if demand_to_center:
                for demand_index, item in enumerate(demand_items):
                    for center_index, fid in enumerate(center_ids):
                        results[item[0], fid] = matrix[demand_index][center_index]
            else:
                for center_index, fid in enumerate(center_ids):
                    for demand_index, item in enumerate(demand_items):
                        results[item[0], fid] = matrix[center_index][demand_index]
            return results

        def evaluate_candidate_slice(item, ordered_candidates, start, end):
            candidate_slice = ordered_candidates[start:end]
            results = {}
            group_limit = max(1, min(max_cells, max_coords - 1))
            for group_start in range(0, len(candidate_slice), group_limit):
                group = candidate_slice[group_start:group_start + group_limit]
                pairs = evaluate_pairs(group, [item])
                for fid in group:
                    results[fid] = pairs[item[0], fid]
            return results
        route_errors = SimpleQueue()

        def validate_best_center(item, best_center_id, best_duration):
            if not validate_with_route:
                return ('', '', '', 'OK')
            demand_id = item[0]
            demand_lon = item[1]
            demand_lat = item[2]
            center_id, center_lon, center_lat = center_points_worker[best_center_id]
            if demand_to_center:
                origin = (demand_lon, demand_lat)
                destination = (center_lon, center_lat)
            else:
                origin = (center_lon, center_lat)
                destination = (demand_lon, demand_lat)
            try:
                route_result = AssignCenters._route_with_retry(url, profile, origin, destination)
            except Exception as error:
                route_errors.put('Validación route, demanda {}: {}'.format(demand_id, error))
                return ('', '', '', 'error_validacion_route')
            route_duration = route_result.get('duration_s')
            route_distance = route_result.get('distance_m')
            if route_duration is None:
                return ('', '', '', 'error_validacion_route')
            table_minutes = best_duration / 60.0
            route_minutes = route_duration / 60.0
            if best_duration > 0:
                difference_pct = abs(route_duration - best_duration) / best_duration * 100.0
            else:
                difference_pct = float('inf')
            difference_min = abs(route_minutes - table_minutes)
            if difference_pct <= route_tolerance_pct or difference_min <= route_tolerance_min:
                state = 'OK'
            else:
                state = 'divergencia_table_route'
            return (round(route_minutes, 2), round(route_distance / 1000.0, 3) if route_distance is not None else '', round(difference_pct, 3) if math.isfinite(difference_pct) else '', state)

        def build_result_row(item, evaluated):
            demand_id = item[0]
            demand_lon = item[1]
            demand_lat = item[2]
            radius_flag = item[4]
            requested = item[3] if item[3] is not None else all_center_ids_worker
            if not evaluated or len(evaluated) != len(requested) or any((fid not in evaluated for fid in requested)):
                raise OsrmError('IncompleteCandidates')
            guarantee, no_route_scope = result_scope(item)
            best = None
            for center_id, values in evaluated.items():
                duration, distance = values
                if duration is None:
                    continue
                if best is None or duration < best[0]:
                    best = (duration, distance, center_id)
            if best is None:
                return (demand_id, '', '', '', '', len(evaluated), radius_flag, no_route_scope, '', '', '', 'sin_ruta')
            best_duration, best_distance, best_center_id = best
            _, best_center_lon, best_center_lat = center_points_worker[best_center_id]
            euclidean_km = haversine_km(demand_lon, demand_lat, best_center_lon, best_center_lat)
            route_minutes, route_km, difference_pct, state = validate_best_center(item, best_center_id, best_duration)
            return (demand_id, center_points_worker[best_center_id][0], round(best_duration / 60.0, 2), round(best_distance / 1000.0, 3) if best_distance is not None else '', round(euclidean_km, 3), len(evaluated), radius_flag, guarantee if state == 'OK' else 'NO_APLICA', route_minutes, route_km, difference_pct, state)

        def worker(chunk):
            if candidate_mode == CANDIDATE_MODE_K:
                union_ids = []
                positions = {}
                for item in chunk:
                    for center_id in item[3]:
                        if center_id not in positions:
                            positions[center_id] = len(union_ids)
                            union_ids.append(center_id)
                evaluated = evaluate_pairs(union_ids, chunk)
                return [build_result_row(item, {center_id: evaluated[item[0], center_id] for center_id in item[3]}) for item in chunk]
            item = chunk[0]
            ordered_candidates = candidates_for_item(item)
            evaluated = {}
            if candidate_mode == CANDIDATE_MODE_ALL:
                evaluated.update(evaluate_candidate_slice(item, ordered_candidates, 0, len(ordered_candidates)))
                return [build_result_row(item, evaluated)]
            current_k = min(k, len(ordered_candidates))
            evaluated.update(evaluate_candidate_slice(item, ordered_candidates, 0, current_k))
            while current_k < len(ordered_candidates):
                next_k = min(len(ordered_candidates), max(current_k + 1, current_k * 2))
                evaluated.update(evaluate_candidate_slice(item, ordered_candidates, current_k, next_k))
                current_k = next_k
            return [build_result_row(item, evaluated)]
        buffered = []
        saved = monotonic()
        workers = max(1, min(threads, 8))
        remaining = iter(chunks)
        futures = {}
        with ThreadPoolExecutor(max_workers=workers) as executor:
            while True:
                if feedback.isCanceled():
                    for future in futures:
                        future.cancel()
                    break
                while len(futures) < workers:
                    chunk = next(remaining, None)
                    if chunk is None:
                        break
                    futures[executor.submit(worker, chunk)] = chunk
                if not futures:
                    break
                ready, _ = wait(futures, timeout=0.2, return_when=FIRST_COMPLETED)
                if not ready:
                    if buffered and monotonic() - saved >= 2:
                        progress.append(buffered)
                        buffered.clear()
                        saved = monotonic()
                    continue
                future = next(iter(ready))
                chunk = futures.pop(future)
                try:
                    rows = future.result()
                except Exception as error:
                    feedback.reportError('Demanda {} (bloque de {}): {}'.format(chunk[0][0], len(chunk), error))
                    rows = []
                    for item in chunk:
                        if AssignCenters._retryable_error(error):
                            state = 'error_transitorio'
                        else:
                            state = 'error_datos'
                        rows.append((item[0], '', '', '', '', 0, item[4], 'NO_APLICA', '', '', '', state))
                while not route_errors.empty():
                    feedback.reportError(route_errors.get())
                if len(rows) != len(chunk) or any((row[0] != item[0] for row, item in zip(rows, chunk))):
                    raise QgsProcessingException('Bloque de resultados inconsistente')
                buffered.extend(rows)
                if len(buffered) >= 256 or monotonic() - saved >= 2:
                    progress.append(buffered)
                    buffered.clear()
                    saved = monotonic()
                feedback.setProgress((run['current'] + len(buffered)) / max(1, len(pending)) * 100.0)
        if buffered:
            progress.append(buffered)
        canceled = feedback.isCanceled()
        if canceled or run['pending']:
            run['status'] = 'cancelled' if canceled else 'incomplete'
            _write_json_atomic(progress.meta, progress.snapshot())
            feedback.pushWarning('Ejecución incompleta. Pendientes: {}. Avance: {}'.format(run['pending'], partial))
            if canceled:
                return {}
            return {'OUTPUT_CSV': partial, 'OUTPUT_XLSX': ''}
        if progress.rows != len(demand):
            raise QgsProcessingException('Recuento de salida incoherente')
        progress.publish(out_xlsx)
        run['status'] = 'complete'
        for path in (partial, progress.meta):
            try:
                os.remove(path)
            except OSError as exc:
                feedback.pushWarning('Avance residual: {}'.format(exc))
        feedback.pushInfo('Completada. Anteriores: {}. Actuales: {}. Pendientes: 0'.format(run['previous'], run['current']))
        return {'OUTPUT_CSV': out_csv, 'OUTPUT_XLSX': out_xlsx}

    @staticmethod
    def _initial_candidates(spatial_index, center_points, all_center_ids, demand_lon, demand_lat, demand_metric_x, demand_metric_y, candidate_mode, k, adaptive_max_k, radius_km):
        """Usa el índice para K; ordena el universo sólo con radio o modo ALL."""
        return initial_candidates(spatial_index=spatial_index, metric_point=QgsPointXY(demand_metric_x, demand_metric_y), center_points=center_points, all_center_ids=all_center_ids, demand_lon=demand_lon, demand_lat=demand_lat, candidate_mode=candidate_mode, k=k, adaptive_max_k=adaptive_max_k, radius_km=radius_km, mode_all=CANDIDATE_MODE_ALL, mode_adaptive=CANDIDATE_MODE_ADAPTIVE)
