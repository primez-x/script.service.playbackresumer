import xbmc
from bossanova808.logger import Logger
# noinspection PyPackages
from .store import Store


class KodiEventMonitor(xbmc.Monitor):

    def onSettingsChanged(self):
        """
        Handle Kodi settings changes by reloading the add-on configuration from settings.
        
        Invoked when Kodi reports settings have changed; calls the Store to reload configuration so runtime state reflects updated settings.
        Turning 'resume on startup' on stores the current playback straight away; turning the setting off removes the stored playback.
        """
        Logger.info('onSettingsChanged - reload them.')
        resume_on_startup_was = Store.resume_on_startup
        Store.load_config_from_settings()
        if Store.resume_on_startup == resume_on_startup_was:
            return
        if Store.resume_on_startup:
            Store.request_save_now()
        else:
            Store.clear_old_play_details()
