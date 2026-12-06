import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


xbmc = SimpleNamespace(Player=object, sleep=Mock())
logger = Mock()
playback = Mock()
with patch.dict(sys.modules, {
    'xbmc': xbmc,
    'xbmcvfs': Mock(),
    'bossanova808': SimpleNamespace(),
    'bossanova808.constants': SimpleNamespace(PROFILE=''),
    'bossanova808.logger': SimpleNamespace(Logger=logger),
    'bossanova808.notify': SimpleNamespace(Notify=Mock()),
    'bossanova808.playback': SimpleNamespace(Playback=playback),
    'bossanova808.utilities': SimpleNamespace(
        send_kodi_json=Mock(),
        get_setting=lambda _name: '',
        get_setting_as_bool=lambda _name: False,
    ),
}):
    from resources.lib.player import KodiPlayer, Store


class PlaybackStartTests(unittest.TestCase):
    """onAVStarted only records state: it must never block, sleep, or raise when playback stops under it."""

    def setUp(self):
        logger.reset_mock()
        playback.reset_mock(side_effect=True)
        playback.return_value.update_playback_details.side_effect = None
        xbmc.sleep.reset_mock(side_effect=True)
        state = patch.multiple(
            Store,
            current_playback=object(),
            next_save_at=None,
            resume_on_startup=False,
            playback_generation=0,
        )
        state.start()
        self.addCleanup(state.stop)
        excluded = patch.object(Store, 'is_excluded', return_value=False)
        excluded.start()
        self.addCleanup(excluded.stop)
        self.player = KodiPlayer()
        self.player.isPlayingVideo = Mock(return_value=False)
        self.player.isPlaying = Mock(return_value=True)
        self.player.getPlayingFile = Mock(return_value='audio.flac')
        self.player.getPlayingItem = Mock()

    def logged(self, text):
        return any(text in str(call.args[0]).lower() for call in logger.info.call_args_list)

    def assert_skipped(self):
        self.assertIsNone(Store.current_playback)
        self.assertIsNone(Store.next_save_at)
        self.player.getPlayingItem.assert_not_called()
        playback.assert_not_called()
        xbmc.sleep.assert_not_called()

    def test_audio_callback_logs_the_file_and_skips_tracking(self):
        self.player.onAVStarted()

        self.assert_skipped()
        self.assertTrue(self.logged('audio.flac'))

    def test_audio_stop_after_status_check_returns_without_a_traceback(self):
        self.player.getPlayingFile.side_effect = RuntimeError('nothing playing')

        self.player.onAVStarted()

        self.assert_skipped()
        self.assertTrue(self.logged('not playing a video'))

    def test_video_stop_before_the_file_is_read_returns_without_a_traceback(self):
        self.player.isPlayingVideo.return_value = True
        self.player.getPlayingFile.side_effect = RuntimeError('nothing playing')

        self.player.onAVStarted()

        self.assert_skipped()
        self.assertTrue(self.logged('stopped'))

    def test_video_stop_while_details_are_read_returns_without_a_traceback(self):
        self.player.isPlayingVideo.return_value = True
        self.player.getPlayingFile.return_value = 'video.mkv'
        playback.return_value.update_playback_details.side_effect = RuntimeError('nothing playing')

        self.player.onAVStarted()

        self.assertIsNone(Store.current_playback)
        self.assertIsNone(Store.next_save_at)
        self.assertTrue(self.logged('stopped'))
        xbmc.sleep.assert_not_called()

    def test_excluded_video_is_not_tracked(self):
        self.player.isPlayingVideo.return_value = True
        self.player.getPlayingFile.return_value = 'excluded.mkv'
        Store.is_excluded.return_value = True

        self.player.onAVStarted()

        self.assert_skipped()

    def test_video_callback_records_playback_details_and_schedules_the_first_save(self):
        self.player.isPlayingVideo.return_value = True
        self.player.getPlayingFile.return_value = 'video.mkv'

        self.player.onAVStarted()

        self.assertIs(Store.current_playback, playback.return_value)
        Store.current_playback.update_playback_details.assert_called_once_with(
            'video.mkv', self.player.getPlayingItem.return_value,
        )
        self.assertIsNotNone(Store.next_save_at)
        xbmc.sleep.assert_not_called()

    def test_unexpected_file_error_remains_visible(self):
        self.player.isPlayingVideo.return_value = True
        self.player.getPlayingFile.side_effect = ValueError('unexpected failure')

        with self.assertRaises(ValueError):
            self.player.onAVStarted()


if __name__ == '__main__':
    unittest.main()
