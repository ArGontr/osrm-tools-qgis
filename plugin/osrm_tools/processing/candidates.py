# -*- coding: utf-8 -*-
"""Selección de candidatos sin dependencias de QGIS."""
import heapq

from .geo import haversine_km


def initial_candidates(spatial_index, metric_point, center_points, all_center_ids,
                       demand_lon, demand_lat, candidate_mode, k, adaptive_max_k,
                       radius_km, mode_all=2, mode_adaptive=1):
    """Devuelve IDs ordenados por distancia esférica y bandera de respaldo.

    Sin radio, K y K adaptativo consultan únicamente la semilla del índice
    espacial. Con radio se ordena el universo para aplicar correctamente el
    corte esférico y garantizar el respaldo cuando no hay centros interiores.
    """
    total = len(center_points)
    if candidate_mode == mode_all and radius_km <= 0:
        return None, 'NO'

    def rank(fid):
        key, lon, lat = center_points[fid]
        return haversine_km(demand_lon, demand_lat, lon, lat), str(key), fid

    if candidate_mode == mode_all or radius_km > 0:
        ranked = sorted(map(rank, all_center_ids))
    else:
        limit = min(total, adaptive_max_k if candidate_mode == mode_adaptive else k)
        seed = set(spatial_index.nearestNeighbor(metric_point, limit))
        seed.intersection_update(center_points)
        ranked = heapq.nsmallest(limit, (rank(fid) for fid in seed))

    if not ranked:
        raise ValueError('No fue posible construir candidatos para una demanda')
    candidates = [fid for distance, _, fid in ranked
                  if radius_km <= 0 or distance <= radius_km]
    if candidates:
        return candidates, 'NO'
    return [ranked[0][2]], 'SI'
