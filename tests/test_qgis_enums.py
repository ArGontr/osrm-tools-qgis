import unittest
from pathlib import Path


class Qt6EnumTests(unittest.TestCase):
    def test_no_unscoped_qgis_enums_remain(self):
        root = Path(__file__).parents[1] / 'plugin' / 'osrm_tools'
        forbidden = (
            'QgsProcessingParameterNumber.Integer',
            'QgsProcessingParameterNumber.Double',
            'QgsProcessing.TypeVectorPoint',
            'QgsProcessing.TypeVectorPolygon',
            'QgsWkbTypes.PointGeometry',
            'QgsWkbTypes.LineString',
        )
        for path in root.rglob('*.py'):
            text = path.read_text(encoding='utf-8-sig')
            for token in forbidden:
                with self.subTest(path=path.name, token=token):
                    self.assertNotIn(token, text)


if __name__ == '__main__':
    unittest.main()
