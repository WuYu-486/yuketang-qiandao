# -*- coding: utf-8 -*-
"""离线验证作业解析、状态合并与提醒阶段调度，不访问雨课堂或邮箱。"""
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "yuketang"))

import homework  # noqa: E402

HOUR = 3600 * 1000


def courseware(activity_id=1, end=10 * HOUR, depth=8, count=8):
    return {
        "type": 2,
        "id": activity_id,
        "title": "预习20",
        "create_time": 1 * HOUR,
        "end": end,
        "count": count,
        "view": {"depth": depth, "done": depth >= count},
    }


def paper(activity_id=2, deadline=10 * HOUR, status=0):
    return {
        "type": 4,
        "id": activity_id,
        "title": "课后作业9",
        "create_time": 1 * HOUR,
        "deadline": deadline,
        "status": status,
        "total_score": 42.5,
        "problem_count": 14,
    }


def exam(activity_id=3, deadline=10 * HOUR, status=0):
    return {
        "type": 5,
        "id": activity_id,
        "title": "第十六章第一次作业",
        "create_time": 1 * HOUR,
        "deadline": deadline,
        "status": status,
        "progress": 0,
        "unfinished": 1,
        "problem_count": 1,
    }


class ParseActivityTest(unittest.TestCase):
    def test_courseware_uses_end_and_view_done(self):
        task = homework.parse_activity("模拟电子技术", 101, courseware(depth=8, count=8))
        self.assertIsNotNone(task)
        self.assertEqual(task["kind"], "courseware")
        self.assertEqual(task["deadline"], 10 * HOUR)
        self.assertTrue(task["completed"])
        self.assertEqual(task["key"], "101:2:1")

    def test_courseware_not_finished(self):
        task = homework.parse_activity("模拟电子技术", 101, courseware(depth=3, count=8))
        self.assertFalse(task["completed"])
        self.assertIn("3/8", task["status_text"])

    def test_paper_submitted_counts_as_completed(self):
        task = homework.parse_activity("模拟电子技术", 101, paper(status=2))
        self.assertTrue(task["completed"])
        self.assertIn("待批改", task["status_text"])

    def test_paper_in_progress_not_completed(self):
        task = homework.parse_activity("模拟电子技术", 101, paper(status=1))
        self.assertFalse(task["completed"])

    def test_exam_unstarted_not_completed(self):
        task = homework.parse_activity("大学物理", 102, exam(status=0))
        self.assertEqual(task["kind"], "exam")
        self.assertFalse(task["completed"])

    def test_unrelated_type_skipped(self):
        activity = {"type": 14, "id": 9, "title": "课堂课件", "is_finished": True}
        self.assertIsNone(homework.parse_activity("课", 1, activity))

    def test_missing_deadline_skipped(self):
        activity = paper()
        activity.pop("deadline")
        self.assertIsNone(homework.parse_activity("课", 1, activity))


class MergeTasksTest(unittest.TestCase):
    def setUp(self):
        self.state = {"version": 1, "tasks": {}}

    def test_new_task_recorded(self):
        info = homework.merge_tasks(
            self.state,
            [homework.parse_activity("模电", 101, paper())],
            now_ms_value=1000)
        self.assertEqual(len(info["new"]), 1)
        record = self.state["tasks"]["101:4:2"]
        self.assertEqual(record["first_seen"], 1000)
        self.assertFalse(record["reminded"]["h24"])

    def test_deadline_change_resets_reminders(self):
        homework.merge_tasks(self.state, [homework.parse_activity("模电", 101, paper(deadline=10 * HOUR))], 1000)
        record = self.state["tasks"]["101:4:2"]
        record["reminded"] = {"h48": True, "h24": True}
        record["last_urgent_at"] = 500
        info = homework.merge_tasks(
            self.state,
            [homework.parse_activity("模电", 101, paper(deadline=20 * HOUR))],
            2000)
        self.assertEqual(len(info["changed"]), 1)
        self.assertEqual(record["deadline"], 20 * HOUR)
        self.assertEqual(record["reminded"], {"h48": False, "h24": False})
        self.assertEqual(record["last_urgent_at"], 0)

    def test_completion_updates(self):
        homework.merge_tasks(self.state, [homework.parse_activity("模电", 101, paper(status=0))], 1000)
        homework.merge_tasks(self.state, [homework.parse_activity("模电", 101, paper(status=3))], 2000)
        self.assertTrue(self.state["tasks"]["101:4:2"]["completed"])

    def test_expired_task_not_reported_as_new(self):
        now = 20 * HOUR
        info = homework.merge_tasks(
            self.state,
            [homework.parse_activity("模电", 101, paper(deadline=10 * HOUR))],
            now)
        self.assertEqual(info["new"], [])
        record = self.state["tasks"]["101:4:2"]
        self.assertTrue(record["reminded"]["h24"])
        self.assertEqual(record["last_urgent_at"], now)

    def test_ancient_expired_task_not_stored(self):
        info = homework.merge_tasks(
            self.state,
            [homework.parse_activity("模电", 101, paper(deadline=HOUR))],
            20 * 24 * HOUR)
        self.assertEqual(info["new"], [])
        self.assertEqual(self.state["tasks"], {})

    def test_expired_deadline_change_not_logged(self):
        homework.merge_tasks(
            self.state,
            [homework.parse_activity("模电", 101, paper(deadline=50 * HOUR))], 0)
        info = homework.merge_tasks(
            self.state,
            [homework.parse_activity("模电", 101, paper(deadline=10 * HOUR))],
            20 * HOUR)
        self.assertEqual(info["changed"], [])

    def test_expired_tasks_pruned(self):
        homework.merge_tasks(self.state, [homework.parse_activity("模电", 101, paper(deadline=HOUR))], 0)
        homework.merge_tasks(self.state, [], 40 * 24 * HOUR)
        self.assertEqual(self.state["tasks"], {})


class DueStageTest(unittest.TestCase):
    def task(self, deadline, completed=False, h48=False, h24=False, urgent_at=0):
        return {
            "deadline": deadline,
            "completed": completed,
            "reminded": {"h48": h48, "h24": h24},
            "last_urgent_at": urgent_at,
        }

    def test_not_due_before_48h(self):
        self.assertIsNone(homework.due_stage(self.task(50 * HOUR), 0))

    def test_48h_reminder_once(self):
        self.assertEqual(homework.due_stage(self.task(47 * HOUR), 0), "48h")
        self.assertIsNone(homework.due_stage(self.task(47 * HOUR, h48=True), 0))

    def test_catch_up_prefers_24h(self):
        # 监听关闭错过了 48h，恢复检查时直接发更紧急的 24h
        self.assertEqual(homework.due_stage(self.task(20 * HOUR), 0), "24h")

    def test_urgent_every_hour(self):
        self.assertEqual(homework.due_stage(self.task(3 * HOUR), 0), "urgent")
        self.assertIsNone(homework.due_stage(self.task(3 * HOUR, urgent_at=30 * 60 * 1000), 10 * 60 * 1000))
        self.assertEqual(
            homework.due_stage(self.task(2 * HOUR, urgent_at=0), 65 * 60 * 1000), "urgent")

    def test_completed_or_expired_never_remind(self):
        self.assertIsNone(homework.due_stage(self.task(2 * HOUR, completed=True), 0))
        self.assertIsNone(homework.due_stage(self.task(-HOUR), 0))

    def test_mark_reminded_marks_lower_stages(self):
        task = self.task(3 * HOUR)
        homework.mark_reminded(task, "urgent", 1000)
        self.assertTrue(task["reminded"]["h48"])
        self.assertTrue(task["reminded"]["h24"])
        self.assertEqual(task["last_urgent_at"], 1000)


class EmailAndStateTest(unittest.TestCase):
    def test_format_email(self):
        state = {"version": 1, "tasks": {}}
        now = 0
        homework.merge_tasks(state, [
            homework.parse_activity("模拟电子技术", 101, paper(deadline=3 * HOUR)),
            homework.parse_activity("大学物理", 102, exam(deadline=20 * HOUR)),
        ], now_ms_value=now)
        items = homework.reminder_items(state, now)
        subject, body = homework.format_email("whx", items, now)
        self.assertIn("紧急 1", subject)
        self.assertIn("24小时 1", subject)
        self.assertIn("模拟电子技术", body)
        self.assertIn("课后作业9", body)
        self.assertIn("studentLog/101", body)
        self.assertIn("剩余", body)

    def test_locked_state_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "homework_state_test.json")
            with homework.locked_state(path, account="whx") as state:
                homework.merge_tasks(state, [homework.parse_activity("模电", 101, paper())], 1000)
            loaded = homework.load_state(path, "whx")
            self.assertEqual(loaded["account"], "whx")
            self.assertIn("101:4:2", loaded["tasks"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
