"""Integridad y publicación de asignaciones. Sin llamadas a la red."""
import csv
import hashlib
import json
import math
import os
import shutil
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from uuid import uuid4

from qgis.PyQt.QtCore import QLockFile
from qgis.core import QgsProcessingException

from .writers import append_csv, write_csv, write_xlsx


def now():
    return datetime.now(timezone.utc).isoformat()


def temporary(path):
    return path + '.' + uuid4().hex + '.tmp'


def _write_json_atomic(path, data):
    tmp = temporary(path)
    try:
        with open(tmp, 'x', encoding='utf-8') as stream:
            json.dump(data, stream, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _read_json(path):
    with open(path, encoding='utf-8') as stream:
        data = json.load(stream)
    if not isinstance(data, dict):
        raise ValueError('Manifiesto sin objeto JSON')
    return data


def digest(path):
    result = hashlib.sha256()
    with open(path, 'rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            result.update(block)
    return result


@contextmanager
def locked(paths):
    locks = []
    names = [os.path.normcase(os.path.realpath(p)) for p in paths if p]
    if len(set(names)) != len(names):
        raise QgsProcessingException('Destinos de salida coincidentes')
    try:
        for name in sorted(names):
            lock = QLockFile(name + '.osrm.lock')
            lock.setStaleLockTime(30000)
            if not lock.tryLock(0):
                raise QgsProcessingException('Salida bloqueada o no escribible: ' + name)
            locks.append(lock)
        yield
    finally:
        for lock in reversed(locks):
            lock.unlock()


def replace_group(staged, marker):
    """Retira el marcador anterior primero y publica el nuevo al final."""
    backups = {}
    published = []
    try:
        for path in [marker] + [p for p in staged if p != marker]:
            if os.path.exists(path):
                backup = temporary(path)
                os.replace(path, backup)
                backups[path] = backup
        for path in [p for p in staged if p != marker] + [marker]:
            os.replace(staged[path], path)
            published.append(path)
    except Exception:
        for path in reversed(published):
            os.remove(path)
        for path, backup in reversed(list(backups.items())):
            os.replace(backup, path)
        raise
    else:
        for backup in backups.values():
            try:
                os.remove(backup)
            except OSError:
                # El grupo ya está publicado. Un temporal residual no invalida el resultado.
                pass


def validate_row(row, item, centers, scope, validate_route):
    cid, state, guarantee = row[1], row[11], row[7]
    if row[6] != item[4]:
        raise ValueError('radio_superado incompatible')
    if state in ('error_datos', 'error_transitorio'):
        if row[5] != '0' or guarantee != 'NO_APLICA' or any(row[1:5]+row[8:11]):
            raise ValueError('Error técnico con asignación')
        return
    candidates = item[3]
    expected = len(centers) if candidates is None else len(candidates)
    if row[5] != str(expected) or not expected:
        raise ValueError('Cantidad de candidatos incompatible')
    assigned, absent = scope(item)
    if state == 'sin_ruta':
        if guarantee != absent or any(row[1:5]+row[8:11]):
            raise ValueError('Ausencia de ruta incoherente')
        return
    if state not in ('OK', 'divergencia_table_route', 'error_validacion_route'):
        raise ValueError('Estado desconocido o heredado')
    if cid not in centers or (candidates is not None and centers[cid] not in candidates):
        raise ValueError('Centro desconocido o no candidato')
    if guarantee != (assigned if state == 'OK' else 'NO_APLICA'):
        raise ValueError('Garantía incompatible')
    if not validate_route and state != 'OK':
        raise ValueError('Validación no solicitada')
    numbers = row[2:5]
    if validate_route and state != 'error_validacion_route':
        numbers += row[8:10]
        if row[10]:
            numbers.append(row[10])
        elif float(row[2]) != 0:
            raise ValueError('Porcentaje de validación ausente')
    elif any(row[8:11]):
        raise ValueError('Costos route inesperados')
    if any(not math.isfinite(float(v)) or float(v) < 0 for v in numbers):
        raise ValueError('Costo negativo o no finito')


def inspect_partial(path, manifest, demands, centers, scope, terminal):
    stored = _read_json(path + '.manifest.json')
    for key, value in manifest.items():
        if key != 'operational' and stored.get(key) != value:
            raise ValueError('Configuración incompatible: ' + key)
    progress = stored['progress']
    if (not isinstance(stored.get('operational'), dict) or not isinstance(progress, dict)
            or not progress.get('run_id') or not progress.get('updated_utc')
            or progress.get('status') not in ('running', 'cancelled', 'incomplete')
            or type(progress.get('rows')) is not int):
        raise ValueError('Metadatos de avance inválidos')
    retained = set()
    seen = set()
    with open(path, encoding='utf-8-sig', newline='') as stream:
        reader = csv.reader(stream, strict=True)
        if next(reader, None) != manifest['output_header']:
            raise ValueError('Encabezado incorrecto')
        for row in reader:
            try:
                if len(row) != 12 or row[0] not in demands or row[0] in seen:
                    raise ValueError('Ancho, ID duplicado o demanda desconocida')
                seen.add(row[0])
                validate_row(row, demands[row[0]], centers, scope,
                             manifest['parameters']['validate_with_route'])
                if row[-1] in terminal:
                    retained.add(row[0])
            except ValueError as exc:
                raise ValueError('Registro hasta línea {}: {}'.format(reader.line_num, exc)) from exc
    if len(seen) != progress['rows'] or digest(path).hexdigest() != progress['sha256']:
        raise ValueError('Parcial truncado o modificado, recuento o SHA-256 diferente')
    if retained and not manifest['network']['operator_id']:
        raise ValueError('Sin identidad de red declarada. No se reutilizarán filas anteriores')
    return retained


class Progress:
    def __init__(self, output, manifest, run, terminal):
        self.path = output + '.parcial.csv'
        self.meta = self.path + '.manifest.json'
        self.manifest = manifest
        self.run = run
        self.terminal = terminal
        self.states = Counter()
        self.labels = Counter()
        self.rows = 0

    def record(self, row):
        self.rows += 1
        self.states[row[-1]] += 1
        self.labels[row[7]] += 1

    def snapshot(self):
        return dict(self.manifest, progress=dict(
            run_id=self.run['run_id'], rows=self.rows, sha256=self.hash.hexdigest(),
            status=self.run['status'], updated_utc=now()))

    def prepare(self, demands, centers, scope, checkpoint, restart, feedback):
        done = set()
        if os.path.exists(self.path) or os.path.exists(self.meta):
            try:
                if not checkpoint:
                    raise ValueError('Existe avance previo y CHECKPOINT está desactivado')
                done = inspect_partial(self.path, self.manifest, demands, centers,
                                       scope, self.terminal)
                previous = _read_json(self.meta)['progress']
                self.run['resumed_from'] = previous['run_id']
                self.run['retried_rows'] = previous['rows'] - len(done)
            except (OSError, ValueError, KeyError, TypeError, csv.Error) as exc:
                reason = 'Avance no reutilizable: {}'.format(exc)
                if not restart:
                    raise QgsProcessingException(reason + '. Elija otra salida o reinicio explícito.') from exc
                archive = self.path + '.respaldo-' + self.run['run_id']
                os.mkdir(archive)
                for path in (self.path, self.meta, self.run['output'] + '.manifest.json'):
                    if os.path.isfile(path):
                        shutil.copy2(path, archive)
                self.run['archive'] = archive
                self.run['conflict'] = reason
                feedback.pushWarning(reason + '. Originales copiados a ' + archive)

        def kept():
            if done:
                with open(self.path, encoding='utf-8-sig', newline='') as stream:
                    reader = csv.reader(stream, strict=True)
                    next(reader)
                    for row in reader:
                        if row[0] in done:
                            self.record(row)
                            yield row

        staged = {p: temporary(p) for p in (self.path, self.meta)}
        try:
            write_csv(staged[self.path], self.manifest['output_header'], kept())
            self.hash = digest(staged[self.path])
            _write_json_atomic(staged[self.meta], self.snapshot())
            replace_group(staged, self.meta)
        finally:
            for tmp in staged.values():
                if os.path.exists(tmp):
                    os.remove(tmp)
        self.run['previous'] = len(done)
        self.counts()
        return done

    def counts(self):
        retries = sum(n for s, n in self.states.items() if s not in self.terminal)
        total = self.manifest['demand']['feature_count']
        if self.rows > total or sum(self.states.values()) != self.rows or sum(self.labels.values()) != self.rows:
            raise QgsProcessingException('Recuento de avance inconsistente')
        self.run.update(current=self.rows-self.run['previous'], recorded=self.rows,
                        pending=total-self.rows+retries, unprocessed=total-self.rows,
                        retryable=retries, states=dict(self.states), guarantees=dict(self.labels),
                        heuristic=self.labels['HEURISTICO_K']+self.labels['HEURISTICO_K_ADAPTATIVO'],
                        exhaustive=self.labels['OPTIMO_TABLE']+self.labels['OPTIMO_TABLE_FILTRADO'],
                        fallback=self.labels['RESPALDO_FUERA_RADIO'],
                        technical=self.states['error_datos']+self.states['error_transitorio'])

    def append(self, rows):
        size = os.path.getsize(self.path)
        old = self.hash.copy(), self.rows, self.states.copy(), self.labels.copy()
        try:
            append_csv(self.path, self.manifest['output_header'], rows, self.hash)
            for row in rows:
                self.record(row)
            _write_json_atomic(self.meta, self.snapshot())
        except Exception:
            self.hash, self.rows, self.states, self.labels = old
            with open(self.path, 'r+b') as stream:
                stream.truncate(size)
            raise
        self.counts()

    def publish(self, xlsx):
        output = self.run['output']
        marker = output + '.manifest.json'
        staged = {p: temporary(p) for p in (output, xlsx, marker) if p}
        try:
            shutil.copyfile(self.path, staged[output])
            if digest(staged[output]).digest() != self.hash.digest():
                raise QgsProcessingException('CSV alterado antes de publicar')
            hashes = {'csv': self.hash.hexdigest()}
            if xlsx:
                if not write_xlsx(staged[xlsx], 'asignaciones',
                                  self.manifest['output_header'], staged[output]):
                    raise QgsProcessingException('No se pudo generar XLSX')
                hashes['xlsx'] = digest(staged[xlsx]).hexdigest()
            final = dict(self.manifest, publication=dict(
                run_id=self.run['run_id'], published_utc=now(), rows=self.rows,
                csv=output, xlsx=xlsx or None, sha256=hashes, status='complete'))
            _write_json_atomic(staged[marker], final)
            replace_group(staged, marker)
        finally:
            for tmp in staged.values():
                if os.path.exists(tmp):
                    os.remove(tmp)
