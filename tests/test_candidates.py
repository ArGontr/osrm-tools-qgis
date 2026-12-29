import unittest
from unittest import mock

from plugin.osrm_tools.processing import candidates


class FakeIndex:
    def __init__(self):
        self.requested = None

    def nearestNeighbor(self, point, limit):  # noqa: N802
        self.requested = limit
        return list(range(limit))


class CandidateTests(unittest.TestCase):
    def setUp(self):
        self.centers = {i: (str(i), -99 + i * 0.001, 19) for i in range(1000)}
        self.ids = list(self.centers)

    def test_k_uses_only_spatial_index_seed(self):
        index = FakeIndex()
        with mock.patch.object(candidates, 'haversine_km', wraps=candidates.haversine_km) as distance:
            selected, flag = candidates.initial_candidates(
                index, (0, 0), self.centers, self.ids, -99, 19, 0, 10, 100, 0)
        self.assertEqual(index.requested, 10)
        self.assertEqual(distance.call_count, 10)
        self.assertEqual(len(selected), 10)
        self.assertEqual(flag, 'NO')

    def test_all_without_radius_defers_ordering(self):
        selected, flag = candidates.initial_candidates(
            FakeIndex(), (0, 0), self.centers, self.ids, -99, 19, 2, 10, 100, 0)
        self.assertIsNone(selected)
        self.assertEqual(flag, 'NO')

    def test_radius_filters_full_universe(self):
        with mock.patch.object(candidates, 'haversine_km', side_effect=lambda *args: args[2] + 99):
            selected, flag = candidates.initial_candidates(
                FakeIndex(), (0, 0), self.centers, self.ids, -99, 19, 0, 10, 100, 0.05)
        self.assertEqual(selected, list(range(51)))
        self.assertEqual(flag, 'NO')

    def test_radius_without_interior_uses_nearest_fallback(self):
        with mock.patch.object(candidates, 'haversine_km', return_value=10):
            selected, flag = candidates.initial_candidates(
                FakeIndex(), (0, 0), self.centers, self.ids, -99, 19, 0, 10, 100, 1)
        self.assertEqual(selected, [0])
        self.assertEqual(flag, 'SI')


if __name__ == '__main__':
    unittest.main()
