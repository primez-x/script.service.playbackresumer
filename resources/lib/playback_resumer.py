# noinspection PyPackages
from .monitor import KodiEventMonitor
# noinspection PyPackages
from .player import KodiPlayer
# noinspection PyPackages
from .store import Store

from bossanova808.logger import Logger


def run():
    """
    Start the addon: initialize logging and global state, configure Kodi monitor and player, attempt to resume or start playback, then run the main event loop until an abort is requested.
    
    This function:
    - Starts the logger and creates the global Store.
    - Instantiates and stores Kodi event monitor and player objects.
    - Attempts to resume previous playback; if nothing resumed and no video is playing, triggers autoplay when enabled.
    - Runs the player's scheduled work (periodic resume point saves, deferred end handling) until an abort is requested.
    - Releases the monitor and player and stops the logger before returning.
    """
    Logger.start()
    # load settings and create the store for our globals
    Store()
    Store.kodi_event_monitor = KodiEventMonitor()
    Store.kodi_player = KodiPlayer()

    try:
        resumed_playback = Store.kodi_player.resume_if_was_playing()
        if not resumed_playback and not Store.kodi_player.isPlayingVideo():
            Store.kodi_player.autoplay_random_if_enabled()

        while not Store.kodi_event_monitor.abortRequested():
            try:
                timeout = Store.kodi_player.run_scheduled_work()
            except Exception as e:
                # One failed save must not stop resume points being saved for the rest of the session
                Logger.error(f'Error in scheduled playback work: {e}')
                timeout = 1
            # Player callbacks run during this wait
            if Store.kodi_event_monitor.waitForAbort(timeout):
                Logger.debug('onAbortRequested')
                break
    finally:
        Store.kodi_player = None
        Store.kodi_event_monitor = None
        Logger.stop()
