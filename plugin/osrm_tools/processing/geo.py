# -*- coding: utf-8 -*-
"""Utilidades geográficas puras, independientes de QGIS."""
import math


def haversine_km(x1, y1, x2, y2):
    """Distancia esférica en kilómetros entre coordenadas lon/lat."""
    radius = 6371.0088
    p1, p2 = math.radians(y1), math.radians(y2)
    dp = p2 - p1
    dl = math.radians(x2 - x1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * radius * math.asin(math.sqrt(a))
