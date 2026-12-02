import unittest

from gamification import build_daily_tasks, level_for_xp, longest_streak


class GamificationHelpersTests(unittest.TestCase):
    def test_daily_tasks_reflect_real_progress(self):
        tasks = build_daily_tasks(2, 3, 2000, 2000, 110, 100)
        self.assertEqual(len(tasks), 4)
        self.assertTrue(all(task["done"] for task in tasks))
        self.assertEqual(tasks[1]["progress"], 3)

    def test_water_and_protein_tasks_are_not_awarded_early(self):
        tasks = build_daily_tasks(1, 1, 500, 2000, 40, 100)
        self.assertEqual([task["done"] for task in tasks], [True, False, False, False])

    def test_protein_task_is_omitted_without_a_personal_target(self):
        tasks = build_daily_tasks(0, 0, 0, 2000, 0, 0)
        self.assertNotIn("protein", [task["id"] for task in tasks])

    def test_level_progress_uses_fixed_100_xp_steps(self):
        self.assertEqual(level_for_xp(245)["level"], 3)
        self.assertEqual(level_for_xp(245)["current_xp"], 45)
        self.assertEqual(level_for_xp(-10)["xp"], 0)

    def test_longest_streak_ignores_gaps_and_duplicates(self):
        self.assertEqual(longest_streak(["2026-01-01", "2026-01-02", "2026-01-02", "2026-01-04"]), 2)


if __name__ == "__main__":
    unittest.main()
