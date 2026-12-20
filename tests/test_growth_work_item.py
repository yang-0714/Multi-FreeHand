import unittest
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / 'plugins' / 'internal' / 'growth'))
import work_item  # noqa: E402


class GrowthWorkItemTests(unittest.TestCase):
    def ready(self, **extra):
        item = {
            'status': 'ready',
            'workId': 'work-' + 'a' * 32,
            'baselineSha256': 'b' * 64,
            'sourceTurn': 12,
            'snapshot': {'local': 'not copied'},
        }
        item.update(extra)
        return item

    def test_projects_exactly_one_bounded_action(self):
        item = work_item.from_endings(self.ready())
        self.assertEqual(set(item), {'goal', 'one_step', 'artifact', 'source'})
        rendered = work_item.render(item)
        self.assertIn('work-' + 'a' * 32, rendered)
        self.assertIn('工具回执不等于结果或反馈', rendered)
        self.assertNotIn('not copied', rendered)

    def test_no_ready_item_means_no_projection(self):
        for item in ({}, self.ready(status='completed'), self.ready(workId='bad'),
                     self.ready(sourceTurn=True), self.ready(baselineSha256='x')):
            with self.subTest(item=item):
                self.assertIsNone(work_item.from_endings(item))

    def test_never_projects_more_than_one_or_untrusted_fields(self):
        self.assertIsNotNone(work_item.from_endings(self.ready(extra='ignored')))
        item = work_item.from_endings(self.ready())
        item['goal'] = 'x\nnot bounded'
        with self.assertRaises(ValueError):
            work_item.render(item)


if __name__ == '__main__':
    unittest.main()
