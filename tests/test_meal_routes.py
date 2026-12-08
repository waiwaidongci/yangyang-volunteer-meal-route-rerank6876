"""Tests for directed walking routes and delayed pickup under heat and delivery windows."""
from service.domain import meal_routes
from tests.test_domain_workflow import Workbench


class MealRouteTests(Workbench):
    def setUp(self):
        super().setUp()
        self.crew = meal_routes.normalize(self.feed["rows"][0])
        self.query = meal_routes.query({key: self.plan[key] for key in meal_routes.REQUIRED})
        self.departure = self.plan["start_at"]
        self.end = self.plan["end_at"]

    def test_directed_shortest_paths_use_network_connections(self):
        matrix = meal_routes.distances(self.crew["edges"], {"depot", "tower"})
        self.assertEqual(matrix["depot"]["tower"], 120)
        self.assertNotIn("depot", matrix["tower"])

    def test_deliveries_are_scheduled_after_their_pickup(self):
        _, times, served = meal_routes.find_route(self.crew, self.query, self.departure, self.end)
        self.assertEqual([row["code"] for row in times], ["tray-01", "hall-3f", "tower-6a"])
        self.assertEqual(served, {"hall-3f", "tower-6a"})
        self.assertLess(times[0]["at"], times[-1]["at"])

    def test_pickup_can_be_delayed_to_meet_thermal_deadline(self):
        _, baseline, _ = meal_routes.find_route(self.crew, self.query, self.departure, self.end)
        request = self.query | {"thermal_seconds": 120}
        _, changed, _ = meal_routes.find_route(self.crew, request, self.departure, self.end)
        self.assertGreater(changed[0]["at"], baseline[0]["at"])
        self.assertEqual(changed[-1]["at"] - changed[0]["at"], 120)

    def test_pickup_capacity_is_not_independent_per_delivery(self):
        self.assertIsNone(meal_routes.find_route(self.crew | {"capacity": 1}, self.query, self.departure, self.end))

    def test_thermal_positive_cycle_rejects_route_even_if_windows_are_wide(self):
        request = self.query | {"thermal_seconds": 89}
        self.assertIsNone(meal_routes.find_route(self.crew, request, self.departure, self.end))

    def test_missing_pickup_reference_is_rejected(self):
        invalid = dict(self.plan["deliveries"][0], pickup="not-listed")
        with self.assertRaisesRegex(ValueError, "declared pickup"):
            meal_routes.query({name: self.plan[name] for name in meal_routes.REQUIRED} | {"deliveries": [invalid], "minimum_served": 1})
