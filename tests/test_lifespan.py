"""隔离验证启动与关闭顺序，不启动真实调度器。"""
import unittest
from unittest.mock import Mock, patch

from app.main import lifespan


class LifespanTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.steps = Mock()
        for target, mock in (
            ('app.instance_lock.acquire', Mock(return_value=self.steps.lock)),
            ('app.main.init_db', self.steps.init),
            ('app.main.start_scheduler', self.steps.start),
            ('app.main.stop_scheduler', self.steps.stop),
        ):
            patcher = patch(target, mock)
            patcher.start()
            self.addCleanup(patcher.stop)
        # 不依赖任何真实配置，也不展示测试值。
        config = patch('app.main.settings', Mock())
        config.start()
        self.addCleanup(config.stop)

    async def test_normal_shutdown_releases_lock_after_stopping(self):
        async with lifespan(None):
            self.steps.lock.close.assert_not_called()
        self.assertEqual([call[0] for call in self.steps.mock_calls], ['init', 'start', 'stop', 'lock.close'])

    async def test_database_error_releases_lock_without_invoking_scheduler(self):
        self.steps.init.side_effect = RuntimeError('fixture init error')
        with self.assertRaisesRegex(RuntimeError, 'fixture init error'):
            async with lifespan(None):
                self.fail('启动失败时不能开始提供服务')
        self.assertEqual([call[0] for call in self.steps.mock_calls], ['init', 'lock.close'])

    async def test_scheduler_start_error_attempts_cleanup_and_preserves_original_error(self):
        self.steps.start.side_effect = RuntimeError('fixture start error')
        self.steps.stop.side_effect = RuntimeError('fixture cleanup error')
        with self.assertLogs('app.main', level='ERROR'), self.assertRaisesRegex(RuntimeError, 'fixture start error'):
            async with lifespan(None):
                self.fail('启动失败时不能开始提供服务')
        self.assertEqual([call[0] for call in self.steps.mock_calls], ['init', 'start', 'stop', 'lock.close'])

    async def test_scheduler_stop_error_still_releases_lock(self):
        self.steps.stop.side_effect = RuntimeError('fixture stop error')
        with self.assertRaisesRegex(RuntimeError, 'fixture stop error'):
            async with lifespan(None):
                pass
        self.assertEqual([call[0] for call in self.steps.mock_calls], ['init', 'start', 'stop', 'lock.close'])
