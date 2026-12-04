import os
import time
import xml.etree.ElementTree as ElementTree

import xbmcvfs

from bossanova808.constants import PROFILE
from bossanova808.logger import Logger
from bossanova808.utilities import get_setting, get_setting_as_bool


class Store:
    """
    Helper class to read in and store the addon settings, and to provide a centralised store
    """

    # Static class variables, referred to by Store.whatever
    # https://docs.python.org/3/faq/programming.html#how-do-i-create-static-class-data-and-static-class-methods
    save_interval_seconds = 20
    ignore_seconds_at_start = 180
    ignore_percent_at_end = 8
    resume_on_startup = False
    autoplay_random = False
    kodi_event_monitor = None
    kodi_player = None

    # Exclusion settings, cached when the settings are loaded
    exclude_live_tv = False
    exclude_http = False
    exclude_paths = ()

    # Raised by every player callback, so scheduled work can tell that the playback state changed meanwhile
    playback_generation = 0

    # The currently playing (tracked) item, as detected by bossanova808.playback.Playback
    current_playback = None
    # Per-playback session state - see reset_session()
    is_paused = False
    last_saved_seconds = None
    db_sync_disabled = False
    # Main loop schedule (time.monotonic() deadlines, None = nothing scheduled)
    next_save_at = None
    seek_deadline = None
    # A playback that ended normally, waiting for the main loop to clear the playback's resume point
    pending_end = None

    # Is this type of video in the library?  These start as true and are set to false if later not found.
    video_types_in_library = {'episodes': True, 'movies': True, 'musicvideos': True}

    # Persistently store the current playback (as Playback JSON), for resuming after a re-start
    file_to_store_playback = ''

    def __init__(self):
        """
        Load in the addon settings and do some basic initialisation stuff
        """
        Store.load_config_from_settings()

        # Create the addon_settings dir if it doesn't already exist
        if not os.path.exists(PROFILE):
            os.makedirs(PROFILE)

        # One file to persistently track the current playback (path, metadata, resume point)
        Store.file_to_store_playback = os.path.join(PROFILE, "playback.json")
        Store.file_to_store_playback_tmp = os.path.join(PROFILE, "playback.json.tmp")

        # Have to read this in ourselves as there appears to be no plugin function to access it...
        advancedsettings_file = xbmcvfs.translatePath("special://profile/advancedsettings.xml")

        root = None
        try:
            root = ElementTree.parse(advancedsettings_file).getroot()
            Logger.info("Found and parsed advancedsettings.xml")
        except (ElementTree.ParseError, IOError):
            Logger.info("Could not find/parse advancedsettings.xml, will use defaults")

        if root is not None:
            element = root.find('./video/ignoresecondsatstart')
            if element is not None:
                Logger.info("Found advanced setting ignoresecondsatstart")
                Store.ignore_seconds_at_start = int(element.text)
            element = root.find('./video/ignorepercentatend')
            if element is not None:
                Logger.info("Found advanced setting ignorepercentatend")
                Store.ignore_percent_at_end = int(element.text)

        Logger.info(f"Using ignoresecondsatstart: {Store.ignore_seconds_at_start}, ignorepercentatend: {Store.ignore_percent_at_end}")

    @staticmethod
    def reset_session():
        """
        Forget the current playback session and everything scheduled for the session.
        A pending end (see Store.pending_end) belongs to a finished session and is kept.
        """
        Store.current_playback = None
        Store.is_paused = False
        Store.last_saved_seconds = None
        Store.db_sync_disabled = False
        Store.next_save_at = None
        Store.seek_deadline = None

    @staticmethod
    def request_save_now():
        """
        Make the main loop save the current playback on the next main loop tick, even if the position is unchanged
        """
        if Store.current_playback:
            Store.last_saved_seconds = None
            Store.next_save_at = time.monotonic()

    @staticmethod
    def clear_old_play_details():
        """
        Remove the stored playback (used to resume on startup), e.g. when a new video is tracked
        """
        Logger.debug("Removing stored playback details")
        try:
            os.remove(Store.file_to_store_playback)
        except FileNotFoundError:
            pass

    @staticmethod
    def save_playback(playback):
        """
        Atomically replace the stored playback, so a crash mid-write never leaves a truncated playback.json

        :param playback: the Playback to store
        """
        try:
            with open(Store.file_to_store_playback_tmp, 'w', encoding='utf-8') as f:
                f.write(playback.toJson())
            os.replace(Store.file_to_store_playback_tmp, Store.file_to_store_playback)
        except OSError as e:
            Logger.error(f"Could not store playback details in {Store.file_to_store_playback}: {e}")

    @staticmethod
    def load_config_from_settings():
        """
        Load in the addon settings, at start or reload them if they have been changed
        :return:
        """
        Logger.info("Loading configuration")

        Store.save_interval_seconds = int(float(get_setting("saveintervalsecs") or 20))
        Store.resume_on_startup = bool(get_setting_as_bool("resumeonstartup"))
        Store.autoplay_random = bool(get_setting_as_bool("autoplayrandom"))
        Store.exclude_live_tv = bool(get_setting_as_bool('ExcludeLiveTV'))
        Store.exclude_http = bool(get_setting_as_bool('ExcludeHTTP'))
        exclude_paths = []
        for option_id, path_id in (('ExcludePathOption', 'ExcludePath'),
                                   ('ExcludePathOption2', 'ExcludePath2'),
                                   ('ExcludePathOption3', 'ExcludePath3')):
            exclude_path = get_setting(path_id)
            if exclude_path and get_setting_as_bool(option_id):
                exclude_paths.append(exclude_path)
        Store.exclude_paths = tuple(exclude_paths)
        Store.log_configuration()

    @staticmethod
    def log_configuration():
        Logger.info(f'Will save a resume point every {Store.save_interval_seconds} seconds')
        Logger.info(f'Resume on startup: {Store.resume_on_startup}')
        Logger.info(f'Autoplay random video: {Store.autoplay_random}')
        Logger.info(f'Exclude live TV: {Store.exclude_live_tv}, exclude HTTP/S: {Store.exclude_http}, excluded paths: {list(Store.exclude_paths)}')

    @staticmethod
    def is_excluded(full_path):
        """
        Check exclusion settings for a given file
        :param full_path: the full path of the file to check if is excluded
        :return:
        """

        # Short circuit if called without something to check
        if not full_path:
            return True

        Logger.debug(f'Store.isExcluded(): Checking exclusion settings for [{full_path}]')

        scheme = full_path[:8].lower()
        if Store.exclude_live_tv and scheme.startswith('pvr://'):
            Logger.info('Store.isExcluded(): Video is PVR (Live TV), which is currently set as an excluded source.')
            return True

        if Store.exclude_http and scheme.startswith(('http://', 'https://')):
            Logger.info("Store.isExcluded(): Video is from an HTTP/S source, which is currently set as an excluded source.")
            return True

        for exclude_path in Store.exclude_paths:
            if exclude_path in full_path:
                Logger.info(f'Store.isExcluded(): Video is playing from [{exclude_path}], which is set as an excluded path.')
                return True

        return False
