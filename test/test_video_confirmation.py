import unittest
from unittest.mock import MagicMock, call, patch

from InstaAddict.core.views import OpenedPostView


class LikeVideoTests(unittest.TestCase):
    def setUp(self):
        block_patcher = patch("InstaAddict.core.views.UniversalActions.detect_block")
        sleep_patcher = patch("InstaAddict.core.views.sleep")
        self.detect_block = block_patcher.start()
        self.addCleanup(block_patcher.stop)
        self.sleep = sleep_patcher.start()
        self.addCleanup(sleep_patcher.stop)

        self.video = MagicMock()
        self.heart = MagicMock()
        self.post = object.__new__(OpenedPostView)
        self.post.device = MagicMock()
        self.post._is_video_in_fullscreen = MagicMock(return_value=(True, self.video))

    def set_reads(self, *reads):
        # Extra reads raise StopIteration, so the read count is bounded.
        self.post._is_video_liked = MagicMock(side_effect=reads)

    def assert_only_one_heart_tap(self):
        self.assertEqual(self.heart.mock_calls, [call.click()])
        self.assertEqual(self.video.mock_calls, [])
        self.assertEqual(self.post.device.mock_calls, [])

    def assert_no_taps(self):
        self.assertEqual(self.video.mock_calls, [])
        self.assertEqual(self.heart.mock_calls, [])
        self.assertEqual(self.post.device.mock_calls, [])

    def test_delayed_true_is_confirmed_without_second_tap(self):
        self.set_reads(
            (False, self.heart),  # initial
            (False, self.heart),
            (False, self.heart),
            (True, self.heart),
        )

        self.assertIs(self.post.like_video(), True)

        self.assert_only_one_heart_tap()
        self.assertEqual(self.sleep.call_count, 2)
        self.assertEqual(
            self.detect_block.call_args_list, [call(self.post.device)]
        )

    def test_persistent_false_is_bounded_and_fails(self):
        self.set_reads(*[(False, self.heart)] * 5)  # initial + 4 confirmations

        self.assertIs(self.post.like_video(), False)

        self.assert_only_one_heart_tap()
        self.assertEqual(self.post._is_video_liked.call_count, 5)
        self.assertEqual(self.sleep.call_count, 3)

    def test_unknown_or_missing_after_heart_tap_fails_closed(self):
        for read in ((None, None), (None, self.heart), (False, None), (True, None)):
            with self.subTest(read=read):
                self.video.reset_mock()
                self.heart.reset_mock()
                self.sleep.reset_mock()
                self.set_reads((False, self.heart), read)

                self.assertIs(self.post.like_video(), False)

                self.assert_only_one_heart_tap()
                self.sleep.assert_not_called()

    def test_initial_true_or_unknown_never_taps(self):
        for state, expected in ((True, True), (None, False)):
            with self.subTest(state=state):
                self.set_reads((state, self.heart))

                self.assertIs(self.post.like_video(), expected)

                self.assert_no_taps()
                self.post._is_video_in_fullscreen.assert_not_called()

    def test_not_fullscreen_never_taps(self):
        self.post._is_video_in_fullscreen.return_value = (False, None)
        self.set_reads((False, self.heart))

        self.assertIs(self.post.like_video(), False)

        self.assert_no_taps()
        self.detect_block.assert_not_called()

    def test_block_detection_error_propagates(self):
        self.detect_block.side_effect = RuntimeError("blocked")
        self.set_reads((False, self.heart))

        with self.assertRaisesRegex(RuntimeError, "blocked"):
            self.post.like_video()

        self.assert_only_one_heart_tap()


if __name__ == "__main__":
    unittest.main()
