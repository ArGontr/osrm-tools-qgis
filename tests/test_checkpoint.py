import csv
import sys
import tempfile
import types
import unittest
from pathlib import Path


class FakeLock:
    instances = []

    def __init__(self, path):
        self.path = path
        self.instances.append(self)

    def setStaleLockTime(self, milliseconds):
        self.stale = milliseconds

    def tryLock(self, timeout):
        return True

    def unlock(self):
        pass


qgis = types.ModuleType('qgis')
pyqt = types.ModuleType('qgis.PyQt')
qtcore = types.ModuleType('qgis.PyQt.QtCore')
qtcore.QLockFile = FakeLock
core = types.ModuleType('qgis.core')
core.QgsProcessingException = RuntimeError
sys.modules.setdefault('qgis', qgis)
sys.modules.setdefault('qgis.PyQt', pyqt)
sys.modules.setdefault('qgis.PyQt.QtCore', qtcore)
sys.modules.setdefault('qgis.core', core)

from plugin.osrm_tools.processing import checkpoint


HEADER = ['id_demanda', 'id_centro', 'minutos', 'km', 'km_euclid', 'n_candidatos',
          'radio_superado', 'garantia', 'minutos_route', 'km_route', 'diferencia_pct', 'estado']


class Feedback:
    def pushWarning(self, message):
        pass


class CheckpointTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.output = str(Path(self.temp.name) / 'asignaciones.csv')
        self.item = ('d1', -99.0, 19.0, [1], 'NO')
        self.row = ('d1', 'C1', '10', '1', '0.1', '1', 'NO', 'OPTIMO_TABLE', '', '', '', 'OK')
        self.manifest = {
            'output_header': HEADER,
            'parameters': {'validate_with_route': False},
            'network': {'operator_id': 'red-prueba'},
            'operational': {},
            'demand': {'feature_count': 1},
        }
        self.run = {'run_id': 'corrida', 'status': 'running', 'output': self.output, 'previous': 0}
        self.progress = checkpoint.Progress(self.output, self.manifest, self.run, ('OK', 'sin_ruta'))
        self.demands = {'d1': self.item}
        self.centers = {'C1': 1}
        self.scope = lambda item: ('OPTIMO_TABLE', 'SIN_RUTA_TOTAL')

    def tearDown(self):
        self.temp.cleanup()

    def prepare(self):
        return self.progress.prepare(self.demands, self.centers, self.scope,
                                     True, False, Feedback())

    def test_checkpoint_append_validate_and_publish(self):
        self.assertEqual(self.prepare(), set())
        self.progress.append([self.row])
        retained = checkpoint.inspect_partial(
            self.progress.path, self.manifest, self.demands, self.centers,
            self.scope, ('OK', 'sin_ruta'))
        self.assertEqual(retained, {'d1'})
        self.progress.publish(None)
        self.assertTrue(Path(self.output).is_file())
        self.assertTrue(Path(self.output + '.manifest.json').is_file())

    def test_modified_partial_is_rejected(self):
        self.prepare()
        self.progress.append([self.row])
        with open(self.progress.path, 'a', newline='', encoding='utf-8') as stream:
            csv.writer(stream).writerow(self.row)
        with self.assertRaises(ValueError):
            checkpoint.inspect_partial(
                self.progress.path, self.manifest, self.demands, self.centers,
                self.scope, ('OK', 'sin_ruta'))

    def test_locks_allow_stale_recovery_after_crash(self):
        FakeLock.instances.clear()
        with checkpoint.locked([self.output]):
            self.assertEqual(FakeLock.instances[-1].stale, 30000)


if __name__ == '__main__':
    unittest.main()
