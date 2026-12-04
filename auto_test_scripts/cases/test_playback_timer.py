"""Desktop timer lifecycle regressions, without media or timing tolerances."""
import os
import queue
import unittest
from unittest.mock import Mock, patch

import wx

from mulimgviewer.desktop.ui.playback_timer import playback_timer


class PlaybackTimerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = wx.GetApp() or wx.App(False)

    @unittest.skipUnless(os.name == 'nt', 'Windows desktop timers')
    def test_queued_wake_cannot_advance_after_rearm_stop_or_window_destruction(self):
        owner = wx.Frame(None)
        callback = Mock()
        clock = playback_timer(owner, callback)
        if not hasattr(clock, 'native'):
            owner.Destroy()
            self.skipTest('High-resolution waitable timers unavailable')
        submitted = queue.Queue()
        with patch.object(wx, 'CallAfter', side_effect=lambda fn, *args: submitted.put((fn, args))):
            try:
                clock.Start(5, oneShot=True)
                function, args = submitted.get(timeout=2)
                clock.Start(60000, oneShot=True)
                function(*args)
                callback.assert_not_called()
                clock.Stop()
                self.assertFalse(clock.IsRunning())

                clock.Start(5, oneShot=True)
                function, args = submitted.get(timeout=2)
                function(*args)
                callback.assert_called_once_with(None)

                clock.Start(5, oneShot=True)
                function, args = submitted.get(timeout=2)
            finally:
                owner.Destroy()
                self.app.Yield()
            function(*args)
            self.assertEqual(callback.call_count, 1)
            clock.worker.join(2)
            self.assertFalse(clock.worker.is_alive())

    def test_unsupported_system_retains_wx_timer(self):
        owner = wx.Frame(None)
        try:
            with patch('mulimgviewer.desktop.ui.playback_timer._WaitableTimer', side_effect=OSError):
                timer = playback_timer(owner, lambda event: None)
                self.assertIsInstance(timer, wx.Timer)
                timer.Start(60000, oneShot=True)
                self.assertTrue(timer.IsRunning())
                timer.Stop()
        finally:
            owner.Destroy()
            self.app.Yield()
