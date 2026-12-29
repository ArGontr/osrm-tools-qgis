# -*- coding: utf-8 -*-
"""Cliente HTTP minimo para servidores OSRM (solo stdlib, seguro en hilos)."""
import http.client
import json
import socket
import ssl
import sys
import math
import time
import urllib.error
import urllib.parse
import urllib.request

from ..network import open_http

USER_AGENT = 'osrm-tools-qgis/0.3.3'
DEFAULT_TIMEOUT = 180


class OsrmError(Exception):
    def __init__(self, kind, detail='', *, retryable=False, splittable=False):
        self.kind = kind
        self.retryable = retryable
        self.splittable = splittable
        self.exhausted = False
        super().__init__(kind + (': ' + detail if detail else ''))


def _service_error(code, status=None):
    detail = 'HTTP {}'.format(status) if status else ''
    if code == 'NoRoute':
        return OsrmError(code, detail)
    if code == 'NoSegment':
        return OsrmError(code, detail, splittable=True)
    if code == 'TooBig' or status in (413, 414):
        return OsrmError('TooBig', detail, splittable=True)
    if code in ('InvalidUrl', 'InvalidService', 'InvalidVersion', 'InvalidOptions',
                'InvalidQuery', 'InvalidValue', 'InvalidProfile', 'MissingParameter'):
        return OsrmError('InvalidQuery', '{} {}'.format(code, detail))
    if status:
        return OsrmError('HTTP {}'.format(status), str(code or ''),
                         retryable=status in (408, 429, 500, 502, 503, 504))
    return OsrmError('OSRM', str(code))


def _cost(duration, distance):
    for value in (duration, distance):
        if (type(value) not in (int, float) or value < 0 or
                value > sys.float_info.max or not math.isfinite(value)):
            raise OsrmError('InvalidCost')
    return duration, distance


def validate_lonlat(lon, lat):
    """Valida una coordenada WGS84 lon/lat y devuelve floats."""
    try:
        lon = float(lon)
        lat = float(lat)
    except (TypeError, ValueError):
        raise ValueError('Coordenada lon/lat no numérica: {0!r}, {1!r}'.format(lon, lat))
    if not (-180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0):
        raise ValueError(
            'Coordenada fuera de EPSG:4326 (lon={0}, lat={1}). '
            'Reproyecta las capas o corrige sus CRS.'.format(lon, lat))
    return lon, lat


def table_steps(source_count, destination_count, max_cells):
    """Dimensiona bloques de una llamada table sin superar max_cells.

    OSRM interpreta --max-table-size como número máximo de celdas
    (fuentes x destinos), no como número de coordenadas de la petición.
    """
    if max_cells < 1:
        raise ValueError('El máximo de celdas debe ser mayor que cero')
    source_count = max(1, int(source_count))
    destination_count = max(1, int(destination_count))
    s_step = min(source_count, max(1, int(math.sqrt(max_cells))))
    d_step = min(destination_count, max(1, max_cells // s_step))
    return s_step, d_step


def _request_json(url, timeout=DEFAULT_TIMEOUT, retries=3, backoff=1.5):
    headers = {'User-Agent': USER_AGENT}
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers)
            if req.type not in ('http', 'https') or not req.host:
                raise ValueError('URL HTTP inválida')
            with open_http(req, timeout=timeout) as resp:
                body = resp.read()
        except urllib.error.HTTPError as exc:
            try:
                payload = json.loads(exc.read())
            except (ValueError, OSError, http.client.HTTPException):
                payload = {}
            finally:
                exc.close()
            error = _service_error(payload.get('code') if isinstance(payload, dict) else None,
                                   exc.code)
        except (ValueError, http.client.InvalidURL, UnicodeError) as exc:
            raise OsrmError('InvalidQuery', str(exc)) from exc
        except (OSError, http.client.HTTPException) as exc:
            reason = getattr(exc, 'reason', exc)
            if isinstance(reason, ssl.SSLCertVerificationError):
                raise OsrmError('TLS', str(reason)) from exc
            kind = 'Timeout' if isinstance(reason, (TimeoutError, socket.timeout)) else 'Connection'
            error = OsrmError(kind, str(reason), retryable=True)
        else:
            try:
                payload = json.loads(body.decode('utf-8'), parse_constant=_invalid_constant)
            except ValueError as exc:
                raise OsrmError('InvalidJSON', str(exc)) from exc
            if not isinstance(payload, dict) or not isinstance(payload.get('code'), str):
                raise OsrmError('InvalidResponse')
            if payload['code'] != 'Ok':
                raise _service_error(payload['code'])
            return payload

        if not error.retryable:
            raise error
        if attempt == retries:
            error.exhausted = True
            error.args = ('{} ({} intentos agotados)'.format(error, attempt),)
            raise error
        time.sleep(backoff ** (attempt - 1))
    raise ValueError('Se requiere al menos un intento')


def _invalid_constant(value):
    raise ValueError(value)


def table(base_url, profile, sources, destinations, snap_radius=None, timeout=DEFAULT_TIMEOUT,
          retries=3, backoff=1.5):
    """Matriz fuentes x destinos via servicio 'table' (GET).

    Notas de robustez (verificadas contra osrm/osrm-backend:latest):
    - osrm-routed rechaza POST ("URL string malformed"); GET soporta URLs de
      decenas de KB sin problema (probado: 2,000 coords / 1000x1000 OK).
    - NO enviar 'radiuses': con valores concretos o -1 devuelve 400
      NoSegment en coords que sin radiuses hacen snap perfecto (bug de
      table+radiuses en MLD). El snap de table es ilimitado por defecto;
      el filtrado por distancia lo hace el pre-filtro euclidiano.

    sources/destinations: [(lon, lat), ...]
    Devuelve [[(duracion_s, distancia_m), ...] por fuente]; (None, None) en celdas sin ruta.
    """
    result, _ = _table_response(base_url, profile, sources, destinations, timeout, retries, backoff)
    return result


def probe_data_version(base_url, profile, points):
    # Misma sonda table 1x1 de check_server. No certifica el grafo de red.
    _, version = _table_response(base_url, profile, points[:1], points[1:2] or points[:1],
                                 15, 3, 1.5)
    return version


def _table_response(base_url, profile, sources, destinations, timeout, retries, backoff):
    sources = [validate_lonlat(x, y) for x, y in sources]
    destinations = [validate_lonlat(x, y) for x, y in destinations]
    if not sources or not destinations:
        raise ValueError('table requiere al menos una fuente y un destino')
    n_src = len(sources)
    coords = list(sources) + list(destinations)
    path = ';'.join('{0},{1}'.format(lon, lat) for lon, lat in coords)
    q = {
        'sources': ';'.join(str(i) for i in range(n_src)),
        'destinations': ';'.join(str(i) for i in range(n_src, len(coords))),
        'annotations': 'duration,distance',
        'generate_hints': 'false',
    }
    url = '{0}/table/v1/{1}/{2}?{3}'.format(
        base_url.rstrip('/'), profile, path, urllib.parse.urlencode(q))
    j = _request_json(url, timeout=timeout, retries=retries, backoff=backoff)
    durations, distances = j.get('durations'), j.get('distances')
    for matrix in (durations, distances):
        if (not isinstance(matrix, list) or len(matrix) != n_src or
                any(not isinstance(row, list) or len(row) != len(destinations)
                    for row in matrix)):
            raise OsrmError('InvalidMatrix', 'Se esperaba {}x{}'.format(
                n_src, len(destinations)))
    result = []
    for times, lengths in zip(durations, distances):
        result.append([
            (None, None) if t is None and d is None else _cost(t, d)
            for t, d in zip(times, lengths)
        ])
    version = j.get('data_version')
    return result, version if isinstance(version, str) and version.strip() else None


def route(base_url, profile, origin, destination, snap_radius=None,
          with_geometry=False, timeout=DEFAULT_TIMEOUT, retries=3, backoff=1.5):
    """Una ruta origen->destino via servicio 'route' (GET).

    Devuelve dict: duration_s, distance_m, geometry (geojson dict o None).
    """
    origin = validate_lonlat(*origin)
    destination = validate_lonlat(*destination)
    q = {'generate_hints': 'false', 'overview': 'full' if with_geometry else 'false'}
    if with_geometry:
        q['geometries'] = 'geojson'
    if snap_radius:
        q['radiuses'] = '{0};{0}'.format(snap_radius)
    coords = '{0},{1};{2},{3}'.format(origin[0], origin[1], destination[0], destination[1])
    url = '{0}/route/v1/{1}/{2}?{3}'.format(base_url.rstrip('/'), profile, coords, urllib.parse.urlencode(q))
    j = _request_json(url, timeout=timeout, retries=retries, backoff=backoff)
    routes = j.get('routes')
    if not isinstance(routes, list) or not routes or not isinstance(routes[0], dict):
        raise OsrmError('InvalidRoute')
    r = routes[0]
    _cost(r.get('duration'), r.get('distance'))
    return {
        'duration_s': r.get('duration'),
        'distance_m': r.get('distance'),
        'geometry': r.get('geometry') if with_geometry else None,
    }
