"""第一层离线测试：取消协议。"""

import unittest

from application.ports.cancellation import (
    CancellationMode,
    CancellationToken,
    MeasurementCancelled,
)


class CancellationTokenTests(unittest.TestCase):
    def test_token_starts_active_and_raises_only_after_request(self):
        token = CancellationToken()

        self.assertFalse(token.is_cancelled)
        self.assertIsNone(token.mode)
        token.raise_if_cancelled()

        token.request_stop(reason="用户停止")
        self.assertTrue(token.is_cancelled)
        self.assertEqual(token.mode, CancellationMode.NORMAL)
        self.assertEqual(token.reason, "用户停止")
        with self.assertRaises(MeasurementCancelled) as context:
            token.raise_if_cancelled()
        self.assertIs(context.exception.mode, CancellationMode.NORMAL)
        self.assertEqual(context.exception.reason, "用户停止")


if __name__ == "__main__":
    unittest.main()
