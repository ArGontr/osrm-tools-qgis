import unittest
from unittest import mock

from plugin.osrm_tools.processing import osrm_client as client


class OsrmClientTests(unittest.TestCase):

    def test_table_steps_never_exceeds_cell_limit(self):
        for cells in (1, 9, 100, 9000, 10000):
            for ns, nd in ((1, 100000), (17, 4815), (1000, 1000)):
                sources, destinations = client.table_steps(ns, nd, cells)
                self.assertLessEqual(sources * destinations, cells)
                self.assertLessEqual(sources, ns)
                self.assertLessEqual(destinations, nd)

    def test_coordinate_validation(self):
        self.assertEqual(client.validate_lonlat(-99.13, 19.43), (-99.13, 19.43))
        for point in ((19.43, -99.13), (-181, 0), (0, 91), (float('nan'), 0)):
            with self.subTest(point=point), self.assertRaises(ValueError):
                client.validate_lonlat(*point)

    def test_table_response_validates_shape_and_preserves_no_route(self):
        payload = {'durations': [[10, None]], 'distances': [[100, None]]}
        with mock.patch.object(client, '_request_json', return_value=payload):
            matrix, version = client._table_response(
                'http://localhost:5000', 'driving', [(-99, 19)], [(-98, 19), (-97, 19)],
                180, 3, 1.5)
        self.assertIsNone(version)
        self.assertEqual(matrix[0][0], (10, 100))
        self.assertEqual(matrix[0][1], (None, None))

    def test_table_response_rejects_incomplete_matrix(self):
        with mock.patch.object(client, '_request_json', return_value={
                'durations': [[10]], 'distances': [[100, 200]]}):
            with self.assertRaises(client.OsrmError):
                client._table_response('http://localhost:5000', 'driving',
                                       [(-99, 19)], [(-98, 19), (-97, 19)], 180, 3, 1.5)


if __name__ == '__main__':
    unittest.main()
