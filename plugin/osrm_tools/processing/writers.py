# -*- coding: utf-8 -*-
"""Escritores CSV/XLSX compartidos."""
import csv
import io
import os


def write_csv(path, header, rows):
    with open(path, 'w', newline='', encoding='utf-8-sig') as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


def append_csv(path, header, rows, checksum=None):
    """Serializa un lote una vez y actualiza la huella de los bytes escritos."""
    new = not os.path.exists(path) or os.path.getsize(path) == 0
    buffer = io.StringIO(newline='')
    writer = csv.writer(buffer)
    if new:
        writer.writerow(header)
    writer.writerows(rows)
    data = buffer.getvalue().encode('utf-8-sig' if new else 'utf-8')
    with open(path, 'ab') as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    if checksum is not None:
        checksum.update(data)


def prune_csv(path, header, status_col, keep_values):
    """Reescribe el CSV dejando solo filas cuyo estado este en keep_values.

    Asi, al reanudar, las filas con error se reintentan sin dejar el renglon
    viejo (evita duplicados de ID en el archivo final). Devuelve cuantas
    filas se quitaron.
    """
    if not os.path.exists(path):
        return 0
    tmp = path + '.tmp'
    removed = 0
    with open(path, 'r', encoding='utf-8-sig') as fin, \
            open(tmp, 'w', newline='', encoding='utf-8-sig') as fout:
        reader = csv.reader(fin)
        writer = csv.writer(fout)
        writer.writerow(next(reader, header))
        for row in reader:
            estado = row[status_col] if len(row) > status_col else ''
            if estado in keep_values:
                writer.writerow(row)
            else:
                removed += 1
    os.replace(tmp, path)
    return removed


def read_ids(path, col=0):
    """Lee la columna de IDs de un CSV existente (para reanudar)."""
    ids = set()
    if not path or not os.path.exists(path):
        return ids
    with open(path, 'r', encoding='utf-8-sig') as f:
        reader = csv.reader(f)
        next(reader, None)  # encabezado
        for row in reader:
            if len(row) > col:
                ids.add(row[col])
    return ids


def write_xlsx(path, sheet_name, header, csv_path):
    """Convierte un CSV existente a XLSX (streaming). False si no hay openpyxl."""
    try:
        from openpyxl import Workbook
    except ImportError:
        return False
    wb = Workbook(write_only=True)
    ws = wb.create_sheet(title=(sheet_name or 'Resultados')[:31])
    with open(csv_path, 'r', encoding='utf-8-sig') as f:
        for row in csv.reader(f):
            ws.append(row)
    wb.save(path)
    return True
